from datetime import datetime, timezone

import redis.asyncio as aioredis
from fastapi import status
from httpx import AsyncClient
from pytest_mock.plugin import MockerFixture
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models import Chat, Message, ReadStatus, User, chat_participant
from tests.conftest import set_read_status


async def add_messages(db_session: AsyncSession, chat: Chat, sender: User, count: int, same_time: bool = False):
    moment = datetime(2026, 1, 1, tzinfo=timezone.utc)
    messages = [
        Message(
            content=f"#{number}", user_id=sender.id, chat_id=chat.id, **({"created_at": moment} if same_time else {})
        )
        for number in range(count)
    ]
    db_session.add_all(messages)
    await db_session.commit()
    return messages


async def test_paging_never_skips_or_repeats_messages_with_the_same_timestamp(
    db_session: AsyncSession, authenticated_bob_client: AsyncClient, bob_user: User, bob_emily_chat: Chat
):
    messages = await add_messages(db_session, bob_emily_chat, bob_user, 25, same_time=True)
    # nothing unread, so the first page really has 10 messages and the rest must be paged
    await set_read_status(db_session, user=bob_user, last_read_message=max(messages, key=lambda message: message.id))

    response = await authenticated_bob_client.get(f"/chat/{bob_emily_chat.guid}/messages/", params={"size": 10})
    seen = [message["content"] for message in response.json()["messages"]]
    has_more = response.json()["has_more_messages"]
    while has_more:
        cursor = response.json()["messages"][-1]["message_guid"]
        response = await authenticated_bob_client.get(
            f"/chat/{bob_emily_chat.guid}/messages/old/{cursor}/", params={"limit": 10}
        )
        seen += [message["content"] for message in response.json()["messages"]]
        has_more = response.json()["has_more_messages"]

    assert len(response.json()["messages"]) <= 10
    assert sorted(seen, key=lambda content: int(content[1:])) == [f"#{number}" for number in range(25)]
    assert len(seen) == len(set(seen))


async def test_first_page_never_exceeds_the_maximum_size(
    db_session: AsyncSession, authenticated_bob_client: AsyncClient, emily_user: User, bob_emily_chat: Chat
):
    # 250 unread messages used to raise the page size to 250 (past the 200 limit of the parameter)
    await add_messages(db_session, bob_emily_chat, emily_user, 250)

    response = await authenticated_bob_client.get(f"/chat/{bob_emily_chat.guid}/messages/")

    assert len(response.json()["messages"]) == 200
    assert response.json()["has_more_messages"] is True


async def test_deleting_a_chat_removes_everything_and_its_cached_messages(
    db_session: AsyncSession, authenticated_bob_client: AsyncClient, bob_user: User, bob_emily_chat: Chat
):
    await add_messages(db_session, bob_emily_chat, bob_user, 5)
    url = f"/chat/{bob_emily_chat.guid}/messages/"
    assert len((await authenticated_bob_client.get(url)).json()["messages"]) == 5  # cached now

    response = await authenticated_bob_client.delete(f"/chats/direct/{bob_emily_chat.guid}/")

    assert response.status_code == status.HTTP_204_NO_CONTENT
    for table, column in ((Message, Message.chat_id), (ReadStatus, ReadStatus.chat_id), (Chat, Chat.id)):
        result = await db_session.execute(select(func.count()).select_from(table).where(column == bob_emily_chat.id))
        assert result.scalar_one() == 0
    result = await db_session.execute(
        select(func.count()).select_from(chat_participant).where(chat_participant.c.chat_id == bob_emily_chat.id)
    )
    assert result.scalar_one() == 0
    assert (await authenticated_bob_client.get(url)).status_code == status.HTTP_404_NOT_FOUND


async def test_new_messages_invalidate_cached_pages_without_scanning_redis(
    db_session: AsyncSession,
    authenticated_bob_client: AsyncClient,
    connect_ws,
    bob_user: User,
    bob_emily_chat: Chat,
    mocker: MockerFixture,
):
    # SCAN walks the whole keyspace; invalidation must not use it
    mocker.patch.object(aioredis.Redis, "scan_iter", side_effect=AssertionError("SCAN used for cache invalidation"))
    url = f"/chat/{bob_emily_chat.guid}/messages/"
    assert (await authenticated_bob_client.get(url)).json()["messages"] == []  # cached now

    bob_ws = await connect_ws(bob_user)
    await bob_ws.send_json({"type": "new_message", "chat_guid": str(bob_emily_chat.guid), "content": "fresh"})
    await bob_ws.receive_until(lambda message: message.get("type") == "new")

    assert [message["content"] for message in (await authenticated_bob_client.get(url)).json()["messages"]] == ["fresh"]

from datetime import datetime

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.authentication.utils import create_access_token
from src.models import Chat, Message, ReadStatus, User
from src.websocket.services import count_unread_messages, mark_last_read_message


@pytest.fixture
async def alternating_history(
    db_session: AsyncSession, bob_user: User, emily_user: User, bob_emily_chat: Chat
) -> list[Message]:
    """20 messages: #1, #3, ... sent by bob and #2, #4, ... sent by emily (so 10 are unread for bob)."""
    messages = []
    for number in range(1, 21):
        sender = bob_user if number % 2 else emily_user
        message = Message(content=f"#{number}", user_id=sender.id, chat_id=bob_emily_chat.id)
        db_session.add(message)
        await db_session.flush()
        messages.append(message)
    await db_session.commit()
    return messages


def is_message_read(message: dict) -> bool:
    return message.get("type") == "message_read"


async def get_read_pointer(db_session: AsyncSession, user: User, chat: Chat) -> int:
    result = await db_session.execute(
        select(ReadStatus.last_read_message_id).where(ReadStatus.user_id == user.id, ReadStatus.chat_id == chat.id)
    )
    return result.scalar_one()


async def test_chat_list_unread_count_is_refreshed_after_reading(
    async_client: AsyncClient,
    connect_ws,
    bob_user: User,
    bob_emily_chat: Chat,
    alternating_history: list[Message],
):
    """Regression: the cached chat list kept the old unread count after reading, so a reload showed the badge again."""
    async_client.cookies.update({"access_token": create_access_token(subject=bob_user.email)})

    # emily sent 10 messages that bob has not read; this request populates the cache
    response = await async_client.get("/chats/direct/")
    assert response.json()["total_unread_messages_count"] == 10

    bob_ws = await connect_ws(bob_user)
    last_message = alternating_history[-1]
    await bob_ws.send_json(
        {"type": "message_read", "chat_guid": str(bob_emily_chat.guid), "message_guid": str(last_message.guid)}
    )
    await bob_ws.receive_until(is_message_read)

    response = await async_client.get("/chats/direct/")
    assert response.json()["total_unread_messages_count"] == 0
    assert response.json()["chats"][0]["new_messages_count"] == 0


async def test_message_read_is_sent_to_readers_other_tabs_with_remaining_unread_count(
    connect_ws,
    bob_user: User,
    emily_user: User,
    bob_emily_chat: Chat,
    alternating_history: list[Message],
):
    bob_tab_1 = await connect_ws(bob_user)
    bob_tab_2 = await connect_ws(bob_user)
    emily_ws = await connect_ws(emily_user)

    # message #10 is emily's 5th message: 5 of her messages remain unread
    read_message = alternating_history[9]
    await bob_tab_1.send_json(
        {"type": "message_read", "chat_guid": str(bob_emily_chat.guid), "message_guid": str(read_message.guid)}
    )

    for ws in (bob_tab_1, bob_tab_2, emily_ws):
        event = await ws.receive_until(is_message_read)
        assert event["user_guid"] == str(bob_user.guid)
        assert event["last_read_message_guid"] == str(read_message.guid)
        assert event["unread_messages_count"] == 5
        # ISO 8601, parseable by every browser
        assert datetime.fromisoformat(event["last_read_message_created_at"]) == read_message.created_at


async def test_read_pointer_never_moves_backwards(
    db_session: AsyncSession, bob_user: User, bob_emily_chat: Chat, alternating_history: list[Message]
):
    later, earlier = alternating_history[14], alternating_history[9]

    assert (
        await mark_last_read_message(
            db_session, user_id=bob_user.id, chat_id=bob_emily_chat.id, last_read_message_id=later.id
        )
        == later.id
    )
    assert (
        await mark_last_read_message(
            db_session, user_id=bob_user.id, chat_id=bob_emily_chat.id, last_read_message_id=earlier.id
        )
        is None
    )
    assert await get_read_pointer(db_session, bob_user, bob_emily_chat) == later.id
    # emily's messages after #15: #16, #18, #20
    assert await count_unread_messages(db_session, user_id=bob_user.id, chat_id=bob_emily_chat.id) == 3


async def test_read_pointer_is_created_when_missing(
    db_session: AsyncSession, bob_user: User, bob_emily_chat: Chat, alternating_history: list[Message]
):
    existing = await db_session.execute(
        select(ReadStatus).where(ReadStatus.user_id == bob_user.id, ReadStatus.chat_id == bob_emily_chat.id)
    )
    await db_session.delete(existing.scalar_one())
    await db_session.commit()

    message = alternating_history[3]
    assert (
        await mark_last_read_message(
            db_session, user_id=bob_user.id, chat_id=bob_emily_chat.id, last_read_message_id=message.id
        )
        == message.id
    )
    assert await get_read_pointer(db_session, bob_user, bob_emily_chat) == message.id


async def test_duplicate_read_status_is_rejected(db_session: AsyncSession, bob_user: User, bob_emily_chat: Chat):
    db_session.add(ReadStatus(user_id=bob_user.id, chat_id=bob_emily_chat.id, last_read_message_id=0))
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()

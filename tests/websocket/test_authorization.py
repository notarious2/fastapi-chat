import asyncio

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models import Chat, Message, ReadStatus, User


def is_new_message(message: dict) -> bool:
    return message.get("type") == "new"


def is_error(message: dict) -> bool:
    return message.get("status") == "error"


async def count_messages(db_session: AsyncSession, chat: Chat) -> int:
    result = await db_session.execute(select(func.count()).where(Message.chat_id == chat.id))
    return result.scalar_one()


async def test_new_message_is_delivered_to_both_chat_members(
    connect_ws, bob_user: User, emily_user: User, bob_emily_chat: Chat
):
    bob_ws = await connect_ws(bob_user)
    emily_ws = await connect_ws(emily_user)

    await bob_ws.send_json(
        {"type": "new_message", "user_guid": str(bob_user.guid), "chat_guid": str(bob_emily_chat.guid), "content": "hi"}
    )

    for ws in (bob_ws, emily_ws):
        message = await ws.receive_until(is_new_message)
        assert message["content"] == "hi"
        assert message["user_guid"] == str(bob_user.guid)
        assert message["chat_guid"] == str(bob_emily_chat.guid)


async def test_new_message_to_chat_of_other_users_is_rejected(
    connect_ws, db_session: AsyncSession, doug_user: User, bob_emily_chat: Chat
):
    doug_ws = await connect_ws(doug_user)

    await doug_ws.send_json(
        {"type": "new_message", "user_guid": str(doug_user.guid), "chat_guid": str(bob_emily_chat.guid), "content": "x"}
    )

    error = await doug_ws.receive_until(is_error)
    assert error["message"] == "Chat has not been added"
    assert await count_messages(db_session, bob_emily_chat) == 0


async def test_add_user_to_chat_cannot_subscribe_to_chat_of_other_users(
    connect_ws, bob_user: User, doug_user: User, bob_emily_chat: Chat
):
    doug_ws = await connect_ws(doug_user)
    bob_ws = await connect_ws(bob_user)

    # doug tries to eavesdrop by subscribing to bob and emily's chat (and to poison the guid -> id mapping)
    await doug_ws.send_json({"type": "add_user_to_chat", "chat_guid": str(bob_emily_chat.guid), "chat_id": 1})
    error = await doug_ws.receive_until(is_error)
    assert "does not exist" in error["message"]

    await bob_ws.send_json(
        {"type": "new_message", "chat_guid": str(bob_emily_chat.guid), "content": "secret"}  # user_guid is optional
    )
    await bob_ws.receive_until(is_new_message)

    assert not [message for message in await doug_ws.collect(0.5) if is_new_message(message)]


async def test_message_read_rejects_message_from_another_chat(
    connect_ws,
    db_session: AsyncSession,
    bob_user: User,
    doug_user: User,
    bob_emily_chat: Chat,
    bob_doug_chat: Chat,
):
    message_in_other_chat = Message(content="from doug", user_id=doug_user.id, chat_id=bob_doug_chat.id)
    db_session.add(message_in_other_chat)
    await db_session.commit()

    bob_ws = await connect_ws(bob_user)
    await bob_ws.send_json(
        {
            "type": "message_read",
            "chat_guid": str(bob_emily_chat.guid),
            "message_guid": str(message_in_other_chat.guid),
        }
    )

    error = await bob_ws.receive_until(is_error)
    assert "does not exist" in error["message"]

    result = await db_session.execute(
        select(ReadStatus.last_read_message_id).where(
            ReadStatus.user_id == bob_user.id, ReadStatus.chat_id == bob_emily_chat.id
        )
    )
    assert result.scalars().all() == [0]


async def test_user_typing_is_attributed_to_authenticated_user(
    connect_ws, bob_user: User, emily_user: User, bob_emily_chat: Chat
):
    bob_ws = await connect_ws(bob_user)
    emily_ws = await connect_ws(emily_user)

    # bob pretends that emily is typing
    await bob_ws.send_json(
        {"type": "user_typing", "chat_guid": str(bob_emily_chat.guid), "user_guid": str(emily_user.guid)}
    )

    typing = await emily_ws.receive_until(lambda message: message.get("type") == "user_typing")
    assert typing["user_guid"] == str(bob_user.guid)


@pytest.mark.parametrize("content", ["", "x" * 5001])
async def test_new_message_with_invalid_content_is_rejected(
    connect_ws, db_session: AsyncSession, bob_user: User, bob_emily_chat: Chat, content: str
):
    bob_ws = await connect_ws(bob_user)

    await bob_ws.send_json(
        {
            "type": "new_message",
            "user_guid": str(bob_user.guid),
            "chat_guid": str(bob_emily_chat.guid),
            "content": content,
        }
    )

    error = await bob_ws.receive_until(is_error)
    assert error["message"] == "Could not validate incoming message"
    await asyncio.sleep(0)
    assert await count_messages(db_session, bob_emily_chat) == 0


async def test_new_message_echoes_client_message_id(connect_ws, bob_user: User, emily_user: User, bob_emily_chat: Chat):
    bob_ws = await connect_ws(bob_user)
    emily_ws = await connect_ws(emily_user)

    await bob_ws.send_json(
        {"type": "new_message", "chat_guid": str(bob_emily_chat.guid), "content": "hi", "client_message_id": "tmp-1"}
    )

    for ws in (bob_ws, emily_ws):
        message = await ws.receive_until(is_new_message)
        assert message["client_message_id"] == "tmp-1"

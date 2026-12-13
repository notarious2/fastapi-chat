import asyncio
import json
import time

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.managers.websocket_manager import WebSocketManager
from src.models import Chat, Message, ReadStatus, User, chat_participant
from src.websocket.handlers import socket_manager


def of_type(message_type: str):
    return lambda message: message.get("type") == message_type


def status_of(user: User, status: str):
    return lambda message: (
        message.get("type") == "status" and message.get("user_guid") == str(user.guid) and message["status"] == status
    )


class FakeSocket:
    """Stands in for a websocket held by another worker process."""

    def __init__(self, fail: bool = False):
        self.fail = fail
        self.received: list[dict] = []

    async def send_text(self, data: str) -> None:
        if self.fail:
            raise RuntimeError("Cannot call send once a close message has been sent")
        self.received.append(json.loads(data))

    async def wait_for(self, predicate, timeout: float = 3) -> dict:
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            for message in self.received:
                if predicate(message):
                    return message
            await asyncio.sleep(0.02)
        raise asyncio.TimeoutError(f"no matching message in {self.received}")


async def wait_until_subscribed(redis, channel: str, subscribers: int = 1, timeout: float = 3) -> None:
    """SUBSCRIBE is fire-and-forget: wait until Redis has processed it before publishing."""
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        [(_, count)] = await redis.pubsub_numsub(channel)
        if count >= subscribers:
            return
        await asyncio.sleep(0.02)
    raise asyncio.TimeoutError(f"channel {channel} has fewer than {subscribers} subscribers")


async def wait_until_unsubscribed(redis, channel: str, timeout: float = 3) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        [(_, count)] = await redis.pubsub_numsub(channel)
        if count == 0:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"channel {channel} still has subscribers")


@pytest.fixture
async def other_worker():
    """A second socket manager on the same Redis, like another gunicorn worker."""
    manager = WebSocketManager()
    yield manager
    await manager.shutdown()


async def send_message(ws, chat: Chat, content: str) -> None:
    await ws.send_json({"type": "new_message", "chat_guid": str(chat.guid), "content": content})


async def test_user_stays_online_while_another_tab_is_open(
    connect_ws, bob_user: User, emily_user: User, bob_emily_chat: Chat
):
    emily_ws = await connect_ws(emily_user)
    bob_tab_1 = await connect_ws(bob_user)
    bob_tab_2 = await connect_ws(bob_user)
    await emily_ws.receive_until(status_of(bob_user, "online"))

    await bob_tab_1.close()
    assert not [message for message in await emily_ws.collect(0.7) if status_of(bob_user, "offline")(message)]

    await bob_tab_2.close()
    await emily_ws.receive_until(status_of(bob_user, "offline"))


async def test_status_is_sent_to_chats_when_user_connects(
    connect_ws, bob_user: User, emily_user: User, bob_emily_chat: Chat
):
    emily_ws = await connect_ws(emily_user)
    await connect_ws(bob_user)

    await emily_ws.receive_until(status_of(bob_user, "online"))


async def test_each_message_is_delivered_once_after_reconnecting(
    connect_ws,
    bob_user: User,
    emily_user: User,
    doug_user: User,
    bob_emily_chat: Chat,
    bob_doug_chat: Chat,
):
    # bob's chat channels are unsubscribed when his only socket leaves, then subscribed again
    # (with several chats a leaked subscription used to deliver every message twice)
    bob_ws = await connect_ws(bob_user)
    await bob_ws.close()
    bob_ws = await connect_ws(bob_user)
    emily_ws = await connect_ws(emily_user)
    doug_ws = await connect_ws(doug_user)

    await send_message(emily_ws, bob_emily_chat, "from emily")
    await send_message(doug_ws, bob_doug_chat, "from doug")

    received = [message for message in await bob_ws.collect(1.0) if of_type("new")(message)]
    assert sorted(message["content"] for message in received) == ["from doug", "from emily"]


async def test_failing_socket_does_not_stop_delivery_to_others(
    other_worker: WebSocketManager, websocket_redis, bob_emily_chat: Chat
):
    chat_guid = str(bob_emily_chat.guid)
    dead_socket, live_socket = FakeSocket(fail=True), FakeSocket()
    await other_worker.register_connection(dead_socket, user_guid="dead", chats={chat_guid: bob_emily_chat.id})
    await other_worker.register_connection(live_socket, user_guid="live", chats={chat_guid: bob_emily_chat.id})
    await wait_until_subscribed(websocket_redis, chat_guid)

    for number in (1, 2):
        await other_worker.broadcast_to_chat(chat_guid, {"type": "test", "number": number})
        await live_socket.wait_for(lambda message, number=number: message.get("number") == number)

    # the socket set changing during delivery must not break the reader either
    await other_worker.unregister_connection(dead_socket, user_guid="dead")
    await other_worker.broadcast_to_chat(chat_guid, {"type": "test", "number": 3})
    await live_socket.wait_for(lambda message: message.get("number") == 3)


async def test_new_chat_reaches_all_connections_of_both_users_on_every_worker(
    connect_ws,
    other_worker: WebSocketManager,
    websocket_redis,
    db_session: AsyncSession,
    bob_user: User,
    doug_user: User,
):
    bob_tab_1 = await connect_ws(bob_user)
    bob_tab_2 = await connect_ws(bob_user)
    # doug is connected to another worker
    doug_socket = FakeSocket()
    doug_chats: dict[str, int] = {}
    await other_worker.register_connection(doug_socket, user_guid=str(doug_user.guid), chats=doug_chats)
    await wait_until_subscribed(websocket_redis, f"user:{doug_user.guid}")

    # the chat is created after everyone connected (like POST /chat/direct/)
    chat = Chat(chat_type="DIRECT")
    chat.users.extend([bob_user, doug_user])
    db_session.add(chat)
    await db_session.flush()
    db_session.add_all(
        [ReadStatus(chat_id=chat.id, user_id=user.id, last_read_message_id=0) for user in (bob_user, doug_user)]
    )
    await db_session.commit()

    await send_message(bob_tab_1, chat, "first")

    notice = await doug_socket.wait_for(of_type("new_chat_created"))
    assert notice["chat_guid"] == str(chat.guid)
    assert notice["friend"]["guid"] == str(bob_user.guid)
    assert notice["new_messages_count"] == 1
    assert doug_chats == {str(chat.guid): chat.id}

    own_notice = await bob_tab_2.receive_until(of_type("new_chat_created"))
    assert own_notice["friend"]["guid"] == str(doug_user.guid)
    assert own_notice["new_messages_count"] == 0

    # both of bob's tabs and doug's other-worker connection now receive the chat's messages
    await send_message(bob_tab_1, chat, "second")
    await doug_socket.wait_for(lambda message: message.get("content") == "second")
    await bob_tab_2.receive_until(lambda message: message.get("content") == "second")


async def test_handler_error_does_not_close_the_connection(
    connect_ws, db_session: AsyncSession, bob_user: User, bob_emily_chat: Chat
):
    bob_ws = await connect_ws(bob_user)
    # the chat disappears while bob is connected (the database rejects the message)
    await db_session.execute(delete(ReadStatus).where(ReadStatus.chat_id == bob_emily_chat.id))
    await db_session.execute(delete(chat_participant).where(chat_participant.c.chat_id == bob_emily_chat.id))
    await db_session.execute(delete(Chat).where(Chat.id == bob_emily_chat.id))
    await db_session.commit()

    await send_message(bob_ws, bob_emily_chat, "into the void")
    error = await bob_ws.receive_until(lambda message: message.get("status") == "error")
    assert error["message"] == "Could not process the message"

    await bob_ws.send_json({"type": "unknown"})
    error = await bob_ws.receive_until(lambda message: message.get("status") == "error")
    assert error["message"] == "Type: unknown was not found"
    result = await db_session.execute(select(func.count()).select_from(Message))
    assert result.scalar_one() == 0


async def test_chat_deleted_reaches_other_connections_and_unsubscribes_them(
    connect_ws,
    other_worker: WebSocketManager,
    websocket_redis,
    bob_user: User,
    emily_user: User,
    bob_emily_chat: Chat,
):
    chat_guid = str(bob_emily_chat.guid)
    bob_tab_1 = await connect_ws(bob_user)
    bob_tab_2 = await connect_ws(bob_user)
    emily_socket = FakeSocket()
    emily_chats = {chat_guid: bob_emily_chat.id}
    await other_worker.register_connection(emily_socket, user_guid=str(emily_user.guid), chats=emily_chats)
    # bob's tabs and emily's connection on the other worker
    await wait_until_subscribed(websocket_redis, chat_guid, subscribers=2)

    await bob_tab_1.send_json({"type": "chat_deleted", "chat_guid": chat_guid})

    notice = await emily_socket.wait_for(of_type("chat_deleted"))
    assert notice == {
        "type": "chat_deleted",
        "user_guid": str(bob_user.guid),
        "user_name": bob_user.first_name,
        "chat_guid": chat_guid,
    }
    await bob_tab_2.receive_until(of_type("chat_deleted"))
    assert not [message for message in await bob_tab_1.collect(0.5) if of_type("chat_deleted")(message)]
    assert emily_chats == {}
    assert chat_guid not in other_worker.chats
    assert chat_guid not in socket_manager.chats


async def test_connection_left_by_a_dead_worker_does_not_keep_user_online(
    connect_ws, websocket_redis, bob_user: User, emily_user: User, bob_emily_chat: Chat
):
    # a worker died long ago without unregistering bob's connection
    stale_heartbeat = time.time() - 10 * 60
    await websocket_redis.zadd(f"user:{bob_user.guid}:connections", {"dead-connection": stale_heartbeat})

    emily_ws = await connect_ws(emily_user)
    bob_ws = await connect_ws(bob_user)
    await bob_ws.close()

    await emily_ws.receive_until(status_of(bob_user, "offline"))


async def test_idle_websockets_do_not_hold_database_connections(
    connect_ws, bob_user: User, emily_user: User, bob_emily_chat: Chat
):
    from tests.conftest import engine_test

    checked_out_before = engine_test.pool.checkedout()
    sockets = [await connect_ws(user) for user in (bob_user, bob_user, emily_user)]
    await send_message(sockets[0], bob_emily_chat, "hello")
    await sockets[2].receive_until(of_type("new"))
    # messages of a socket are handled in order: this reply means the "hello" handler has finished
    await sockets[0].send_json({"type": "__ready__"})
    await sockets[0].receive_until(lambda message: message.get("message") == "Type: __ready__ was not found")

    assert engine_test.pool.checkedout() == checked_out_before


async def test_disconnect_leaves_no_subscriptions_or_connections_behind(
    connect_ws,
    websocket_redis,
    bob_user: User,
    emily_user: User,
    bob_emily_chat: Chat,
    bob_doug_chat: Chat,
):
    sockets = [await connect_ws(user) for user in (bob_user, bob_user, emily_user)]
    await send_message(sockets[0], bob_emily_chat, "hello")
    await sockets[2].receive_until(of_type("new"))

    for ws in sockets:
        await ws.close()

    assert socket_manager.chats == {}
    assert socket_manager.user_guid_to_websocket == {}
    assert socket_manager.connection_chats == {}
    assert socket_manager.connection_ids == {}
    for channel in (
        str(bob_emily_chat.guid),
        str(bob_doug_chat.guid),
        f"user:{bob_user.guid}",
        f"user:{emily_user.guid}",
    ):
        await wait_until_unsubscribed(websocket_redis, channel)
    for user in (bob_user, emily_user):
        assert not await websocket_redis.exists(f"user:{user.guid}:connections")


async def test_retried_send_confirms_the_same_message(
    connect_ws, db_session: AsyncSession, bob_user: User, emily_user: User, bob_emily_chat: Chat
):
    bob = await connect_ws(bob_user)
    emily = await connect_ws(emily_user)
    payload = {
        "type": "new_message",
        "chat_guid": str(bob_emily_chat.guid),
        "client_message_id": "retry-one",
        "content": "Send this once",
    }
    await bob.send_json(payload)
    original = await bob.receive_until(of_type("new"))
    assert (await emily.receive_until(of_type("new")))["message_guid"] == original["message_guid"]
    await bob.close()

    bob = await connect_ws(bob_user)
    await bob.send_json(payload)
    confirmation = await bob.receive_until(of_type("new"))
    assert confirmation == original
    assert not [message for message in await emily.collect(0.3) if of_type("new")(message)]
    saved_count = await db_session.scalar(select(func.count()).select_from(Message))
    assert saved_count == 1

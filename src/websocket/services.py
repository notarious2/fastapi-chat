import asyncio
import logging
import time
from typing import Dict
from uuid import UUID

import redis.asyncio as aioredis
from sqlalchemy import and_, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.authentication.sessions import session_exists
from src.config import settings
from src.managers.websocket_manager import WebSocketManager
from src.models import Chat, ChatType, Message, ReadStatus, User
from src.websocket.schemas import NewChatCreated

logger = logging.getLogger(__name__)


USER_CONNECTIONS_KEY_TTL_SECONDS = 60 * 60 * 24
# a connection that has not refreshed its heartbeat for this long belongs to a dead worker
STALE_CONNECTION_SECONDS = 3 * settings.SECONDS_TO_SEND_USER_STATUS


def get_user_connections_key(user: User) -> str:
    return f"user:{user.guid}:connections"


async def touch_user_connection(cache: aioredis.Redis, *, current_user: User, connection_id: str) -> None:
    """Records (or refreshes) the connection's heartbeat in the user's set of open websockets."""
    key = get_user_connections_key(current_user)
    await cache.zadd(key, {connection_id: time.time()})
    await cache.expire(key, USER_CONNECTIONS_KEY_TTL_SECONDS)


async def register_user_connection(cache: aioredis.Redis, *, current_user: User, connection_id: str) -> None:
    """Tracks the user's open websockets across all workers and marks the user as online."""
    await touch_user_connection(cache, current_user=current_user, connection_id=connection_id)
    await mark_user_as_online(cache=cache, current_user=current_user)


async def unregister_user_connection(cache: aioredis.Redis, *, current_user: User, connection_id: str) -> bool:
    """
    Returns True if the user has no open websockets left (the user went offline).
    Connections of workers that died without unregistering are ignored once their heartbeat is stale.
    """
    key = get_user_connections_key(current_user)
    await cache.zrem(key, connection_id)
    await cache.zremrangebyscore(key, "-inf", time.time() - STALE_CONNECTION_SECONDS)
    if await cache.zcard(key) == 0:
        await cache.delete(key)
        return True
    return False


async def check_user_statuses(
    cache: aioredis.Redis,
    socket_manager: WebSocketManager,
    current_user: User,
    chats: dict,
    connection_id: str | None = None,
):
    """
    Periodically tells the user's chats whether the user is "online" (active recently) or "inactive",
    and refreshes the connection's heartbeat. `chats` is the connection's live chat mapping,
    so chats added later are included as well.
    """
    while True:
        try:
            if connection_id:
                await touch_user_connection(cache, current_user=current_user, connection_id=connection_id)
            is_online = await cache.exists(f"user:{current_user.id}:status")
            status = "online" if is_online else "inactive"
            for chat_guid in list(chats):
                await socket_manager.broadcast_to_chat(
                    chat_guid,
                    {
                        "type": "status",
                        "username": current_user.username,
                        "user_guid": str(current_user.guid),
                        "status": status,
                    },
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception(f"Could not send user status, detail: {exc}")
        await asyncio.sleep(settings.SECONDS_TO_SEND_USER_STATUS)


SESSION_ENDED_CLOSE_CODE = 4401


async def close_when_session_ends(websocket, cache: aioredis.Redis, session_id: str) -> None:
    """
    A websocket is authenticated once, at the handshake. This closes it once its login session has ended
    (logout, account claimed by Google sign-in), so it does not keep receiving messages afterwards.
    """
    while True:
        await asyncio.sleep(settings.SECONDS_TO_CHECK_SESSION)
        try:
            if not await session_exists(cache, session_id):
                await websocket.close(code=SESSION_ENDED_CLOSE_CODE, reason="Session has ended")
                return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception(f"Could not check the websocket's session, detail: {exc}")


async def mark_user_as_offline(
    cache: aioredis.Redis, socket_manager: WebSocketManager, current_user: User, chat_guid: str
):
    await cache.delete(f"user:{current_user.id}:status")
    await socket_manager.broadcast_to_chat(
        chat_guid,
        {"type": "status", "username": current_user.username, "user_guid": str(current_user.guid), "status": "offline"},
    )


async def mark_user_as_online(
    cache: aioredis.Redis, current_user: User, socket_manager: WebSocketManager = None, chat_guid: str = None
):
    # set new redis key
    await cache.set(f"user:{current_user.id}:status", "online", ex=60)  # 1 hours
    if socket_manager and chat_guid:
        await socket_manager.broadcast_to_chat(
            chat_guid,
            {
                "type": "status",
                "username": current_user.username,
                "user_guid": str(current_user.guid),
                "status": "online",
            },
        )


async def get_message_by_guid(db_session: AsyncSession, *, message_guid: UUID, chat_id: int) -> Message | None:
    query = select(Message).where(
        and_(Message.guid == message_guid, Message.chat_id == chat_id, Message.is_deleted.is_(False))
    )
    result = await db_session.execute(query)
    message: Message | None = result.scalar_one_or_none()

    return message


async def mark_last_read_message(
    db_session: AsyncSession, *, user_id: int, chat_id: int, last_read_message_id: int
) -> int | None:
    """
    Atomically moves the user's read pointer forward to `last_read_message_id`.
    Returns the new pointer, or None if the pointer was already at or beyond it (it never moves backwards,
    even when several tabs report reads concurrently).
    """
    insert_statement = insert(ReadStatus).values(
        user_id=user_id, chat_id=chat_id, last_read_message_id=last_read_message_id
    )
    upsert_statement = insert_statement.on_conflict_do_update(
        constraint="uq_read_status_user_id_chat_id",
        set_={"last_read_message_id": insert_statement.excluded.last_read_message_id},
        where=func.coalesce(ReadStatus.last_read_message_id, 0) < insert_statement.excluded.last_read_message_id,
    ).returning(ReadStatus.last_read_message_id)

    result = await db_session.execute(upsert_statement)
    new_last_read_message_id: int | None = result.scalar_one_or_none()
    await db_session.commit()

    if new_last_read_message_id is None:
        logger.debug(
            f"Message has been already read, user_id: {user_id}, chat_id: {chat_id}, "
            f"last_read_message_id: {last_read_message_id}"
        )
    return new_last_read_message_id


async def count_chat_messages(db_session: AsyncSession, *, chat_id: int, limit: int | None = None) -> int:
    """Counts the chat's messages, stopping at `limit` if given."""
    query = select(Message.id).where(Message.chat_id == chat_id)
    if limit is not None:
        query = query.limit(limit)
    result = await db_session.execute(select(func.count()).select_from(query.subquery()))
    return result.scalar_one()


async def count_unread_messages(db_session: AsyncSession, *, user_id: int, chat_id: int) -> int:
    """Number of other participants' messages in the chat after the user's read pointer."""
    last_read_message_id = (
        select(func.coalesce(func.max(ReadStatus.last_read_message_id), 0))
        .where(and_(ReadStatus.user_id == user_id, ReadStatus.chat_id == chat_id))
        .scalar_subquery()
    )
    query = select(func.count()).where(
        and_(
            Message.chat_id == chat_id,
            Message.user_id != user_id,
            Message.is_deleted.is_(False),
            Message.id > last_read_message_id,
        )
    )
    result = await db_session.execute(query)
    return result.scalar_one()


async def get_read_status(db_session: AsyncSession, *, user_id: int, chat_id: int) -> ReadStatus | None:
    query = select(ReadStatus).where(and_(ReadStatus.user_id == user_id, ReadStatus.chat_id == chat_id))
    result = await db_session.execute(query)
    read_status: ReadStatus | None = result.scalar_one_or_none()

    return read_status


async def get_user_active_direct_chats(db_session: AsyncSession, *, current_user: User) -> Dict[str, int] | None:
    """
    Returns a dictionary chat_guid: chat_id key-value pair for a given user
    """
    direct_chats_dict = dict()
    query = (
        select(Chat)
        .where(and_(Chat.chat_type == ChatType.DIRECT, Chat.is_deleted.is_(False), Chat.users.contains(current_user)))
        .options(selectinload(Chat.users))
    )
    result = await db_session.execute(query)
    direct_chats: list[Chat] = result.scalars().all()

    if direct_chats:
        for direct_chat in direct_chats:
            direct_chats_dict[str(direct_chat.guid)] = direct_chat.id
        return direct_chats_dict


async def get_user_chat_id_by_guid(db_session: AsyncSession, *, chat_guid: str | UUID, user: User) -> int | None:
    """
    Returns the id of an active chat with the given guid only if `user` is one of its participants.
    This is the single place where websocket handlers resolve a client-supplied chat guid,
    so a client can never subscribe to or write into a chat it does not belong to.
    """
    try:
        chat_guid = UUID(str(chat_guid))
    except ValueError:
        return None

    query = select(Chat.id).where(
        and_(
            Chat.guid == chat_guid,
            Chat.is_deleted.is_(False),
            Chat.users.contains(user),
        )
    )
    result = await db_session.execute(query)
    chat_id: int | None = result.scalars().first()

    return chat_id


async def send_new_chat_created_ws_message(socket_manager: WebSocketManager, current_user: User, chat: Chat):
    """
    Tells both participants' websockets (all tabs, on every worker) about a new chat, so it appears without a
    page refresh. Every receiving connection is subscribed to the chat on the server side.
    `chat.users` must be loaded.
    """
    for user in chat.users:
        friend: User | None = next((other for other in chat.users if other.id != user.id), None)
        if friend is None:
            logger.error("Friend not found", extra={"type": "new_chat_created", "chat_guid": str(chat.guid)})
            continue

        is_recipient = user.id != current_user.id
        payload = NewChatCreated(
            chat_id=chat.id,
            chat_guid=chat.guid,
            created_at=chat.created_at,
            updated_at=chat.updated_at,
            friend={
                "guid": friend.guid,
                "first_name": friend.first_name,
                "last_name": friend.last_name,
                "username": friend.username,
                "user_image": friend.user_image,
            },
            # the first message is unread for the recipient only
            has_new_messages=is_recipient,
            new_messages_count=1 if is_recipient else 0,
        )
        await socket_manager.send_to_user(str(user.guid), payload.model_dump())

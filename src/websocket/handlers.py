import logging
from datetime import datetime, timezone

import redis.asyncio as aioredis
from fastapi import WebSocket, WebSocketDisconnect
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.managers.websocket_manager import WebSocketManager
from src.models import Chat, Message, User
from src.utils import clear_cache_for_get_direct_chats, clear_cache_for_get_messages
from src.websocket.schemas import (
    AddUserToChatSchema,
    MessageReadSchema,
    NotifyChatRemovedSchema,
    ReceiveMessageSchema,
    SendMessageSchema,
    UserTypingSchema,
)
from src.websocket.services import (
    count_chat_messages,
    count_unread_messages,
    get_message_by_guid,
    get_user_chat_id_by_guid,
    mark_last_read_message,
    mark_user_as_online,
    send_new_chat_created_ws_message,
)

logger = logging.getLogger(__name__)


socket_manager = WebSocketManager()


@socket_manager.handler("new_message")
async def new_message_handler(
    websocket: WebSocket,
    db_session: AsyncSession,
    cache: aioredis.Redis,
    incoming_message: dict,
    chats: dict,
    current_user: User,
    cache_enabled: bool,
    connection_id: str | None = None,
    **kwargs,
):
    """
    message is received as "new_message" type but broadcasted to all users
    as "new" type
    """
    message_schema = ReceiveMessageSchema(**incoming_message)
    chat_guid: str = str(message_schema.chat_guid)

    # newly created chat: only chats the current user participates in can be joined
    if not chats or chat_guid not in chats:
        chat_id: int | None = await get_user_chat_id_by_guid(db_session, chat_guid=chat_guid, user=current_user)
        if chat_id:
            # this action modifies chats variable in websocket view
            chats[chat_guid] = chat_id
            await socket_manager.add_user_to_chat(chat_guid, websocket)

        else:
            await socket_manager.send_error("Chat has not been added", websocket)
            return

    chat_id = chats[chat_guid]
    client_message_id = message_schema.client_message_id
    values = {
        "chat_id": chat_id,
        "user_id": current_user.id,
        "content": message_schema.content,
        "client_message_id": client_message_id,
    }
    if client_message_id is None:
        message = Message(**values)
        db_session.add(message)
        await db_session.flush()
        already_saved = False
    else:
        statement = (
            insert(Message)
            .values(**values)
            .on_conflict_do_nothing(
                index_elements=[Message.chat_id, Message.user_id, Message.client_message_id],
                index_where=Message.client_message_id.is_not(None),
            )
            .returning(Message)
        )
        message = await db_session.scalar(statement)
        already_saved = message is None
        if already_saved:
            message = (
                await db_session.execute(
                    select(Message).where(
                        Message.chat_id == chat_id,
                        Message.user_id == current_user.id,
                        Message.client_message_id == client_message_id,
                    )
                )
            ).scalar_one()

    if not already_saved:
        chat = await db_session.get(Chat, chat_id, options=[selectinload(Chat.users)])
        chat.updated_at = datetime.now(timezone.utc)
        is_first_message = await count_chat_messages(db_session, chat_id=chat_id, limit=2) == 1

    await db_session.commit()
    outgoing = SendMessageSchema(
        message_guid=message.guid,
        chat_guid=message_schema.chat_guid,
        user_guid=current_user.guid,
        content=message.content,
        created_at=message.created_at,
        is_read=False,
        client_message_id=client_message_id,
    ).model_dump(mode="json")

    # Confirm the database commit even when Redis cannot relay the event. On a retry, confirm only to the sender.
    if connection_id or already_saved:
        try:
            await websocket.send_json(outgoing)
        except (RuntimeError, OSError, WebSocketDisconnect):
            logger.info("Message committed after the sending socket disconnected")
    if already_saved:
        return

    try:
        if cache_enabled:
            for user in chat.users:
                await clear_cache_for_get_direct_chats(cache=cache, user=user)
            await clear_cache_for_get_messages(cache=cache, chat_guid=chat_guid)
    except RedisError:
        logger.exception("Could not invalidate caches for a committed message")

    try:
        if connection_id is not None:
            outgoing["sender_connection_id"] = connection_id
        await socket_manager.broadcast_to_chat(chat_guid, outgoing)
        if is_first_message:
            await send_new_chat_created_ws_message(socket_manager=socket_manager, current_user=current_user, chat=chat)
    except RedisError:
        logger.exception("Could not publish a committed message")

    try:
        await mark_user_as_online(
            cache=cache, current_user=current_user, socket_manager=socket_manager, chat_guid=chat_guid
        )
    except RedisError:
        logger.exception("Could not update presence after a committed message")


@socket_manager.handler("message_read")
async def message_read_handler(
    websocket: WebSocket,
    db_session: AsyncSession,
    incoming_message: dict,
    chats: dict,
    current_user: User,
    cache: aioredis.Redis,
    cache_enabled: bool,
    **kwargs,
):
    message_read_schema = MessageReadSchema(**incoming_message)

    chat_guid = str(message_read_schema.chat_guid)
    if chat_guid not in chats:
        await socket_manager.send_error(
            f"[read_status] Chat with provided guid [{chat_guid}] does not exist", websocket
        )
        return
    chat_id = chats.get(chat_guid)

    # the message must belong to the chat, otherwise a guid from another chat could move the read pointer
    message_guid = str(message_read_schema.message_guid)
    message: Message | None = await get_message_by_guid(db_session, message_guid=message_guid, chat_id=chat_id)
    if not message:
        await socket_manager.send_error(
            f"[read_status] Message with provided guid [{message_guid}] does not exist", websocket
        )
        return

    # Mark message read for own user, if none is returned, message is already read
    new_last_read_message_id: int | None = await mark_last_read_message(
        db_session, user_id=current_user.id, chat_id=chat_id, last_read_message_id=message.id
    )
    if new_last_read_message_id:
        # the reader's other tabs use it to update their unread badges
        unread_messages_count: int = await count_unread_messages(db_session, user_id=current_user.id, chat_id=chat_id)
        outgoing_message = {
            "type": "message_read",
            "user_guid": str(current_user.guid),
            "chat_guid": str(chat_guid),
            "last_read_message_guid": str(message.guid),
            "last_read_message_created_at": message.created_at.isoformat(),
            "unread_messages_count": unread_messages_count,
        }
        # change redis/send ws message showing status is online
        await mark_user_as_online(
            cache=cache, current_user=current_user, socket_manager=socket_manager, chat_guid=chat_guid
        )
        if cache_enabled:
            # clear cache for getting messages
            await clear_cache_for_get_messages(cache=cache, chat_guid=chat_guid)
            # the reader's chat list holds unread counts, so it is stale now
            await clear_cache_for_get_direct_chats(cache=cache, user=current_user)

        await socket_manager.broadcast_to_chat(chat_guid, outgoing_message)


@socket_manager.handler("user_typing")
async def user_typing_handler(
    websocket: WebSocket,
    incoming_message: dict,
    chats: dict,
    current_user: User,
    cache: aioredis.Redis,
    **kwargs,
):
    user_typing_schema = UserTypingSchema(**incoming_message)
    chat_guid: str = str(user_typing_schema.chat_guid)
    if chat_guid not in chats:
        await socket_manager.send_error(
            f"[user_typing] Chat with provided guid [{chat_guid}] does not exist", websocket
        )
        return

    await mark_user_as_online(
        cache=cache, current_user=current_user, socket_manager=socket_manager, chat_guid=chat_guid
    )

    # never trust the client-supplied user_guid: typing is always attributed to the authenticated user
    user_typing_schema.user_guid = current_user.guid
    outgoing_message: dict = user_typing_schema.model_dump_json()
    await socket_manager.broadcast_to_chat(chat_guid, outgoing_message)


@socket_manager.handler("add_user_to_chat")
async def add_user_to_chat_handler(
    websocket: WebSocket,
    db_session: AsyncSession,
    incoming_message: dict,
    chats: dict,
    current_user: User,
    cache: aioredis.Redis,
    **kwargs,
):
    """
    `add_user_to_chat` is sent by a non-initiator's websocket after it received `new_chat_created`.
    It subscribes this websocket to the newly created chat. The chat id is always resolved on the server
    (the client-supplied `chat_id` is ignored) and only if the current user participates in the chat.
    """
    add_user_to_chat_schema = AddUserToChatSchema(**incoming_message)
    chat_guid = str(add_user_to_chat_schema.chat_guid)

    chat_id: int | None = await get_user_chat_id_by_guid(db_session, chat_guid=chat_guid, user=current_user)
    if not chat_id:
        await socket_manager.send_error(
            f"[add_user_to_chat] Chat with provided guid [{chat_guid}] does not exist", websocket
        )
        return

    await socket_manager.add_user_to_chat(chat_guid=chat_guid, websocket=websocket)
    # modify chats variable in websocket view
    chats[chat_guid] = chat_id

    await mark_user_as_online(
        cache=cache, current_user=current_user, socket_manager=socket_manager, chat_guid=chat_guid
    )


@socket_manager.handler("chat_deleted")
async def chat_deleted_handler(
    websocket: WebSocket,
    incoming_message: dict,
    chats: dict,
    current_user: User,
    connection_id: str | None = None,
    **kwargs,
):
    """
    `chat_deleted` - notifies all other websocket connections of the chat (on every worker) to display
    a message that the chat has been deleted; the actual deletion happens via HTTP request.
    Every connection, including this one, stops listening to the chat.
    """

    notify_chat_removed_schema = NotifyChatRemovedSchema(**incoming_message)
    chat_guid = str(notify_chat_removed_schema.chat_guid)
    if chat_guid not in chats:
        await socket_manager.send_error(
            f"[chat_deleted] Chat with provided guid [{chat_guid}] does not exist", websocket
        )
        return

    outgoing_message = {
        "type": "chat_deleted",
        "user_guid": str(current_user.guid),
        "user_name": current_user.first_name,
        "chat_guid": chat_guid,
        # the connection that deleted the chat is not notified
        "sender_connection_id": connection_id,
    }
    await socket_manager.broadcast_to_chat(chat_guid, outgoing_message)

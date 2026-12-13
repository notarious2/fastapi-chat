import asyncio
import logging
from json.decoder import JSONDecodeError

import redis.asyncio as aioredis
from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect
from fastapi_limiter.depends import WebSocketRateLimiter
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import sessionmaker

from src.database import get_async_session, get_session_maker
from src.dependencies import (
    get_cache,
    get_cache_setting,
    get_current_user,
    get_session_id,
    verify_websocket_origin,
)
from src.models import User
from src.websocket.exceptions import WebsocketTooManyRequests
from src.websocket.handlers import socket_manager
from src.websocket.rate_limiter import websocket_callback
from src.websocket.services import (
    check_user_statuses,
    close_when_session_ends,
    get_user_active_direct_chats,
    mark_user_as_offline,
    register_user_connection,
    unregister_user_connection,
)

logger = logging.getLogger(__name__)


websocket_router = APIRouter()


# the origin is verified first, before authentication and before the handshake is accepted
@websocket_router.websocket("/ws/", dependencies=[Depends(verify_websocket_origin)])
async def websocket_endpoint(
    websocket: WebSocket,
    current_user: User = Depends(get_current_user),
    db_session: AsyncSession = Depends(get_async_session),
    session_maker: sessionmaker = Depends(get_session_maker),
    cache: aioredis.Redis = Depends(get_cache),
    cache_enabled: bool = Depends(get_cache_setting),
):
    await socket_manager.connect_socket(websocket=websocket)
    logger.info("Websocket connection is established")
    ratelimit = WebSocketRateLimiter(times=50, seconds=10, callback=websocket_callback)
    user_guid = str(current_user.guid)

    # guid/id pairs of the user's chats, to easily get chat_id based on chat_guid later;
    # handlers and the socket manager keep it up to date for this connection
    chats: dict[str, int] = await get_user_active_direct_chats(db_session, current_user=current_user) or {}
    # give the connection back to the pool: an idle websocket must not hold a database connection,
    # every incoming message gets its own short-lived session instead
    await db_session.close()

    user_status_task: asyncio.Task | None = None
    session_watch_task: asyncio.Task | None = None
    connection_counted = False
    try:
        # subscribe this websocket to the user's channel and to all of the user's chats
        connection_id = await socket_manager.register_connection(websocket, user_guid=user_guid, chats=chats)
        await register_user_connection(cache, current_user=current_user, connection_id=connection_id)
        connection_counted = True

        # sends "online"/"inactive" to the user's chats now and then periodically
        user_status_task = asyncio.create_task(
            check_user_statuses(cache, socket_manager, current_user, chats, connection_id=connection_id)
        )
        # closes this websocket when its login session ends (e.g. logout in another tab)
        if session_id := get_session_id(websocket.cookies.get("access_token")):
            session_watch_task = asyncio.create_task(close_when_session_ends(websocket, cache, session_id))

        while True:
            try:
                incoming_message = await websocket.receive_json()
                await ratelimit(websocket)

                message_type = incoming_message.get("type")
                if not message_type:
                    await socket_manager.send_error("You should provide message type", websocket)
                    continue

                handler = socket_manager.handlers.get(message_type)

                if not handler:
                    logger.error(f"No handler [{message_type}] exists")
                    await socket_manager.send_error(f"Type: {message_type} was not found", websocket)
                    continue

                async with session_maker() as event_session:
                    await handler(
                        websocket=websocket,
                        db_session=event_session,
                        cache=cache,
                        incoming_message=incoming_message,
                        chats=chats,
                        current_user=current_user,
                        cache_enabled=cache_enabled,
                        connection_id=connection_id,
                    )

            except WebSocketDisconnect:
                raise
            except (JSONDecodeError, AttributeError) as excinfo:
                logger.exception(f"Websocket error, detail: {excinfo}")
                await socket_manager.send_error("Wrong message format", websocket)
            except ValueError as excinfo:
                logger.exception(f"Websocket error, detail: {excinfo}")
                await socket_manager.send_error("Could not validate incoming message", websocket)
            except WebsocketTooManyRequests:
                logger.exception(f"User: {current_user} sent too many ws requests")
                await socket_manager.send_error("You have sent too many requests", websocket)
            except Exception as excinfo:
                # one failing message (e.g. a database error) must not kill the connection;
                # its session has been rolled back and closed by the context manager
                logger.exception(f"Websocket handler error, detail: {excinfo}")
                await socket_manager.send_error("Could not process the message", websocket)

    except WebSocketDisconnect:
        logger.info("Websocket is disconnected")
    except Exception as excinfo:
        logger.exception(f"Websocket connection failed, detail: {excinfo}")
    finally:
        # always runs, whatever ended the connection
        for task in (user_status_task, session_watch_task):
            if task:
                task.cancel()
        await socket_manager.unregister_connection(websocket, user_guid=user_guid)
        # other tabs/devices of the user may still be connected (to any worker)
        if connection_counted and await unregister_user_connection(
            cache, current_user=current_user, connection_id=connection_id
        ):
            for chat_guid in list(chats):
                await mark_user_as_offline(
                    cache=cache, socket_manager=socket_manager, current_user=current_user, chat_guid=chat_guid
                )

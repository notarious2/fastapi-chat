import asyncio
import json
import logging
import uuid

from fastapi import WebSocket
from fastapi.encoders import jsonable_encoder

from src.managers.pubsub_manager import RedisPubSubManager

logger = logging.getLogger(__name__)

USER_CHANNEL_PREFIX = "user:"


def get_user_channel(user_guid: str) -> str:
    """Redis channel of a user: reaches every websocket of the user, on every worker."""
    return f"{USER_CHANNEL_PREFIX}{user_guid}"


class WebSocketManager:
    """
    Keeps this process' websocket connections and relays Redis Pub/Sub messages to them.

    Channels:
    - `<chat_guid>`: messages, read receipts, typing and status updates of a chat
    - `user:<user_guid>`: notifications for a user (e.g. a new chat), handled on every worker
    """

    def __init__(self):
        self.handlers: dict = {}
        self.chats: dict[str, set[WebSocket]] = {}  # chat_guid: {ws1, ws2}
        self.user_guid_to_websocket: dict[str, set[WebSocket]] = {}  # user_guid: {ws1, ws2}
        self.connection_chats: dict[WebSocket, dict[str, int]] = {}  # ws: {chat_guid: chat_id} of the connection
        self.connection_ids: dict[WebSocket, str] = {}
        self.pubsub_client = RedisPubSubManager()
        self._subscription_lock = asyncio.Lock()
        self._reader_task: asyncio.Task | None = None

    def handler(self, message_type):
        def decorator(func):
            self.handlers[message_type] = func
            return func

        return decorator

    async def connect_socket(self, websocket: WebSocket):
        await websocket.accept()

    # ---- connection lifecycle -------------------------------------------------------------------------------

    async def register_connection(self, websocket: WebSocket, *, user_guid: str, chats: dict[str, int]) -> str:
        """Registers an accepted websocket for its user and chats. Returns the connection id."""
        connection_id = str(uuid.uuid4())
        self.connection_ids[websocket] = connection_id
        self.connection_chats[websocket] = chats
        await self.add_user_socket_connection(user_guid, websocket)
        for chat_guid in list(chats):
            await self.add_user_to_chat(chat_guid, websocket)
        return connection_id

    async def unregister_connection(self, websocket: WebSocket, *, user_guid: str) -> None:
        """Removes the websocket from all channels. Safe to call more than once."""
        chats = self.connection_chats.pop(websocket, {})
        self.connection_ids.pop(websocket, None)
        for chat_guid in list(chats):
            await self.remove_user_from_chat(chat_guid, websocket)
        await self.remove_user_guid_to_websocket(user_guid=user_guid, websocket=websocket)

    async def add_user_socket_connection(self, user_guid: str, websocket: WebSocket):
        await self._join(self.user_guid_to_websocket, user_guid, get_user_channel(user_guid), websocket)

    async def remove_user_guid_to_websocket(self, user_guid: str, websocket: WebSocket):
        await self._leave(self.user_guid_to_websocket, user_guid, get_user_channel(user_guid), websocket)

    async def add_user_to_chat(self, chat_guid: str, websocket: WebSocket):
        await self._join(self.chats, chat_guid, chat_guid, websocket)

    async def remove_user_from_chat(self, chat_guid: str, websocket: WebSocket) -> None:
        await self._leave(self.chats, chat_guid, chat_guid, websocket)

    async def _join(self, registry: dict[str, set[WebSocket]], key: str, channel: str, websocket: WebSocket) -> None:
        # subscription changes are serialized so that a concurrent leave/join can never reorder
        # UNSUBSCRIBE/SUBSCRIBE and leave a channel unsubscribed while sockets wait on it
        async with self._subscription_lock:
            sockets = registry.get(key)
            if sockets is None:
                registry[key] = {websocket}
                await self.pubsub_client.subscribe(channel)
                self._ensure_reader()
            else:
                sockets.add(websocket)

    async def _leave(self, registry: dict[str, set[WebSocket]], key: str, channel: str, websocket: WebSocket) -> None:
        async with self._subscription_lock:
            sockets = registry.get(key)
            if sockets is None:
                return
            sockets.discard(websocket)
            if not sockets:
                del registry[key]
                logger.info(f"Unsubscribing from PubSub channel {channel}")
                await self.pubsub_client.unsubscribe(channel)

    # ---- publishing -----------------------------------------------------------------------------------------

    async def broadcast_to_chat(self, chat_guid: str, message: str | dict) -> None:
        if isinstance(message, dict):
            message = json.dumps(jsonable_encoder(message))
        await self.pubsub_client.publish(chat_guid, message)

    async def send_to_user(self, user_guid: str, message: dict) -> None:
        """Sends a message to every websocket of the user, whichever worker holds it."""
        await self.pubsub_client.publish(get_user_channel(str(user_guid)), json.dumps(jsonable_encoder(message)))

    async def send_error(self, message: str, websocket: WebSocket):
        await websocket.send_json({"status": "error", "message": message})

    # ---- receiving ------------------------------------------------------------------------------------------

    def _ensure_reader(self) -> None:
        if self._reader_task is None or self._reader_task.done():
            self._reader_task = asyncio.create_task(self._pubsub_data_reader())

    async def _pubsub_data_reader(self):
        """The process' only Pub/Sub reader. A failure for one message or socket never stops it."""
        while True:
            try:
                message = await self.pubsub_client.get_message()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # e.g. Redis restarted: redis-py reconnects and re-subscribes on the next read
                logger.exception(f"PubSub read failed: {exc}")
                await asyncio.sleep(1)
                continue

            if not message or message.get("type") != "message":
                continue
            try:
                await self._dispatch(message["channel"].decode("utf-8"), message["data"].decode("utf-8"))
            except Exception as exc:
                logger.exception(f"PubSub dispatch failed: {exc}")

    async def _dispatch(self, channel: str, data: str) -> None:
        if channel.startswith(USER_CHANNEL_PREFIX):
            await self._dispatch_user_message(channel.removeprefix(USER_CHANNEL_PREFIX), data)
            return

        payload: dict | None = None
        if '"chat_deleted"' in data or '"sender_connection_id"' in data:
            payload = json.loads(data)
        sockets = list(self.chats.get(channel, ()))  # copy: the set may change while sending
        if payload and payload.get("type") == "chat_deleted":
            # every connection forgets the chat; the connection that deleted it is not notified
            for socket in sockets:
                self.connection_chats.get(socket, {}).pop(channel, None)
                await self.remove_user_from_chat(channel, socket)
        if payload and "sender_connection_id" in payload:
            sender = payload.pop("sender_connection_id")
            if sender is not None:
                sockets = [socket for socket in sockets if self.connection_ids.get(socket) != sender]
            data = json.dumps(payload)
        await self._send_to_sockets(sockets, data)

    async def _dispatch_user_message(self, user_guid: str, data: str) -> None:
        payload = json.loads(data)
        sockets = list(self.user_guid_to_websocket.get(user_guid, ()))
        if payload.get("type") == "new_chat_created":
            # subscribe every connection of the user to the new chat on the server side
            chat_guid, chat_id = str(payload["chat_guid"]), payload["chat_id"]
            for socket in sockets:
                chats = self.connection_chats.get(socket)
                if chats is not None and chat_guid not in chats:
                    chats[chat_guid] = chat_id
                    await self.add_user_to_chat(chat_guid, socket)
        await self._send_to_sockets(sockets, data)

    async def _send_to_sockets(self, sockets: list[WebSocket], data: str) -> None:
        if not sockets:
            return
        results = await asyncio.gather(*(socket.send_text(data) for socket in sockets), return_exceptions=True)
        for socket, result in zip(sockets, results):
            if isinstance(result, Exception):
                # the socket is closing; its own receive loop cleans it up
                logger.info(f"Could not send to websocket {self.connection_ids.get(socket)}: {result!r}")

    async def shutdown(self) -> None:
        """Stops the reader and forgets all connections (application shutdown and tests)."""
        if self._reader_task is not None:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except (asyncio.CancelledError, Exception):
                pass
            self._reader_task = None
        await self.pubsub_client.close()
        self.chats.clear()
        self.user_guid_to_websocket.clear()
        self.connection_chats.clear()
        self.connection_ids.clear()

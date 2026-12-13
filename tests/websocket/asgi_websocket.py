import asyncio
import json
import uuid
from typing import Any, Callable


class WebSocketRejected(Exception):
    pass


class ASGIWebSocketClient:
    """
    Minimal in-process websocket client that talks to the ASGI app directly.

    Unlike starlette's TestClient it runs in the current event loop, so the app shares the
    database engine and the Redis pool with the test fixtures (no cross-loop connections).
    """

    def __init__(self, app, *, path: str = "/ws/", cookies: dict[str, str] | None = None, origin: str | None = None):
        self.app = app
        self.path = path
        self.cookies = cookies or {}
        self.origin = origin
        self._to_app: asyncio.Queue = asyncio.Queue()
        self._from_app: asyncio.Queue = asyncio.Queue()
        self._task: asyncio.Task | None = None
        self.close_code: int | None = None

    def _scope(self) -> dict:
        # a unique forwarded-for address gives every test client its own rate limit bucket
        headers = [(b"host", b"test"), (b"x-forwarded-for", f"test-{uuid.uuid4()}".encode())]
        if self.cookies:
            cookie = "; ".join(f"{key}={value}" for key, value in self.cookies.items())
            headers.append((b"cookie", cookie.encode()))
        if self.origin:
            headers.append((b"origin", self.origin.encode()))
        return {
            "type": "websocket",
            "asgi": {"version": "3.0"},
            "scheme": "ws",
            "http_version": "1.1",
            "path": self.path,
            "raw_path": self.path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": headers,
            "client": ("127.0.0.1", 50000),
            "server": ("test", 80),
            "subprotocols": [],
            "state": {},
        }

    async def _run_app(self):
        try:
            await self.app(self._scope(), self._to_app.get, self._from_app.put)
        finally:
            await self._from_app.put({"type": "test.app_finished"})

    async def connect(self, timeout: float = 5) -> "ASGIWebSocketClient":
        self._task = asyncio.create_task(self._run_app())
        await self._to_app.put({"type": "websocket.connect"})
        message = await asyncio.wait_for(self._from_app.get(), timeout)
        if message["type"] != "websocket.accept":
            self.close_code = message.get("code")
            await self._finish()
            raise WebSocketRejected(message)
        return self

    async def send_json(self, data: dict) -> None:
        await self._to_app.put({"type": "websocket.receive", "text": json.dumps(data)})

    async def receive_json(self, timeout: float = 3) -> dict:
        while True:
            message = await asyncio.wait_for(self._from_app.get(), timeout)
            if message["type"] == "websocket.send":
                text = message.get("text") or message.get("bytes", b"").decode()
                return json.loads(text)
            if message["type"] in ("websocket.close", "test.app_finished"):
                self.close_code = message.get("code")
                raise ConnectionError(f"websocket closed: {message}")

    async def receive_until(self, predicate: Callable[[dict], bool], timeout: float = 3) -> dict:
        """Returns the first message matching `predicate`, skipping others (e.g. status updates)."""
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise asyncio.TimeoutError("no matching websocket message")
            message = await self.receive_json(timeout=remaining)
            if predicate(message):
                return message

    async def collect(self, duration: float = 0.5) -> list[dict[str, Any]]:
        """Returns every message received within `duration` seconds."""
        messages = []
        try:
            while True:
                messages.append(await self.receive_until(lambda _: True, timeout=duration))
        except (asyncio.TimeoutError, ConnectionError):
            return messages

    async def close(self, timeout: float = 5) -> None:
        if self._task and not self._task.done():
            await self._to_app.put({"type": "websocket.disconnect", "code": 1000})
        await self._finish(timeout)

    async def _finish(self, timeout: float = 5) -> None:
        if self._task:
            try:
                await asyncio.wait_for(self._task, timeout)
            except Exception:
                pass

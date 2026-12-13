import contextlib
from typing import AsyncGenerator, Callable

import pytest
import redis.asyncio as aioredis
from fastapi_limiter import FastAPILimiter

from src.authentication.utils import create_access_token
from src.database import redis_pool
from src.main import app
from src.models import User
from src.websocket.handlers import socket_manager
from tests.websocket.asgi_websocket import ASGIWebSocketClient

TEST_ORIGIN = "http://localhost:3000"


@pytest.fixture(autouse=True)
async def websocket_redis() -> AsyncGenerator[aioredis.Redis, None]:
    # keys written by the app are scoped by random guids (and expire), so tests and parallel
    # test workers sharing one Redis do not interfere; nothing is deleted globally
    redis = aioredis.Redis(connection_pool=redis_pool)
    await FastAPILimiter.init(redis)
    yield redis


@pytest.fixture
async def connect_ws() -> AsyncGenerator[Callable, None]:
    """Factory fixture: `await connect_ws(user)` opens an authenticated websocket for the user."""
    clients: list[ASGIWebSocketClient] = []

    async def _connect(user: User | None = None, *, origin: str | None = TEST_ORIGIN, **kwargs) -> ASGIWebSocketClient:
        cookies = {"access_token": create_access_token(subject=user.email)} if user else {}
        client = ASGIWebSocketClient(app, cookies=cookies, origin=origin, **kwargs)
        clients.append(client)
        await client.connect()
        # messages are handled only after the connection is fully registered (channels, counters, chats),
        # so the reply to a no-op message means the connection is ready
        await client.send_json({"type": "__ready__"})
        await client.receive_until(lambda message: message.get("message") == "Type: __ready__ was not found")
        return client

    yield _connect

    for client in clients:
        with contextlib.suppress(Exception):
            await client.close()
    # every test starts with a fresh socket manager (no reader task or subscriptions left behind)
    await socket_manager.shutdown()

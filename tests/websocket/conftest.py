import contextlib
from typing import AsyncGenerator, Callable

import pytest
import redis.asyncio as aioredis
from fastapi_limiter import FastAPILimiter

from src.authentication.utils import create_access_token
from src.database import redis_pool
from src.main import app
from src.models import User
from tests.websocket.asgi_websocket import ASGIWebSocketClient

TEST_ORIGIN = "http://localhost:3000"


@pytest.fixture(autouse=True)
async def websocket_redis() -> AsyncGenerator[aioredis.Redis, None]:
    redis = aioredis.Redis(connection_pool=redis_pool)
    await FastAPILimiter.init(redis)
    yield redis
    # remove keys written by the app so that tests stay independent
    for pattern in ("direct_chats_*", "messages_*", "user:*", "fastapi-limiter:*"):
        async for key in redis.scan_iter(match=pattern):
            await redis.delete(key)


@pytest.fixture
async def connect_ws() -> AsyncGenerator[Callable, None]:
    """Factory fixture: `await connect_ws(user)` opens an authenticated websocket for the user."""
    clients: list[ASGIWebSocketClient] = []

    async def _connect(user: User | None = None, *, origin: str | None = TEST_ORIGIN, **kwargs) -> ASGIWebSocketClient:
        cookies = {"access_token": create_access_token(subject=user.email)} if user else {}
        client = ASGIWebSocketClient(app, cookies=cookies, origin=origin, **kwargs)
        clients.append(client)
        return await client.connect()

    yield _connect

    for client in clients:
        with contextlib.suppress(Exception):
            await client.close()

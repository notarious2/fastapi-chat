"""
Fixed-window rate limits stored in Redis, per client address (replaces fastapi-limiter, which is unmaintained and
broke with newer FastAPI versions). Behind a proxy (Heroku) the client address is the first X-Forwarded-For entry.
"""

import math

import redis.asyncio as aioredis
from fastapi import HTTPException, Request, WebSocket, status

from src.database import redis_pool
from src.websocket.exceptions import WebsocketTooManyRequests

KEY_PREFIX = "rate-limit"


def client_address(connection: Request | WebSocket) -> str:
    forwarded_for = connection.headers.get("x-forwarded-for")
    if forwarded_for:
        return forwarded_for.split(",")[0].strip()
    return connection.client.host if connection.client else "unknown"


class _FixedWindowLimit:
    def __init__(self, times: int, *, seconds: int = 0, minutes: int = 0, hours: int = 0):
        self.times = times
        self.window_ms = ((hours * 60 + minutes) * 60 + seconds) * 1000
        if self.window_ms <= 0:
            raise ValueError("A rate limit needs a positive time window")

    async def _hit(self, connection: Request | WebSocket) -> int:
        """Counts a request; returns the milliseconds to wait if the limit is exceeded, else 0."""
        key = f"{KEY_PREFIX}:{connection.url.path}:{client_address(connection)}:{self.times}:{self.window_ms}"
        cache = aioredis.Redis(connection_pool=redis_pool)
        count = await cache.incr(key)
        if count == 1:
            await cache.pexpire(key, self.window_ms)
        if count <= self.times:
            return 0
        return max(await cache.pttl(key), 1)


class RateLimiter(_FixedWindowLimit):
    """Route dependency: at most `times` requests per window and client address, then 429."""

    async def __call__(self, request: Request) -> None:
        if retry_after_ms := await self._hit(request):
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too Many Requests",
                headers={"Retry-After": str(math.ceil(retry_after_ms / 1000))},
            )


class WebSocketRateLimiter(_FixedWindowLimit):
    """Counts websocket messages: at most `times` per window and client address."""

    async def __call__(self, websocket: WebSocket) -> None:
        if await self._hit(websocket):
            raise WebsocketTooManyRequests("Too many requests")

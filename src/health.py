import asyncio

import redis.asyncio as aioredis
from fastapi import APIRouter, Depends, HTTPException, status
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from src.database import get_async_session
from src.dependencies import get_cache

health_router = APIRouter(prefix="/health", tags=["Health"])


@health_router.get("/live")
async def liveness() -> dict[str, str]:
    return {"status": "ok"}


@health_router.get("/ready")
async def readiness(
    db_session: AsyncSession = Depends(get_async_session),
    cache: aioredis.Redis = Depends(get_cache),
) -> dict[str, str]:
    try:
        async with asyncio.timeout(2):
            await db_session.execute(text("SELECT 1"))
            await cache.ping()
    except (TimeoutError, OSError, RedisError, SQLAlchemyError):
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service is not ready") from None
    return {"status": "ok"}

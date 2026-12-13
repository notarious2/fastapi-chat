from redis.exceptions import ConnectionError

from src.dependencies import get_cache
from src.main import app


async def test_live_and_ready(async_client):
    assert (await async_client.get("/health/live")).json() == {"status": "ok"}
    response = await async_client.get("/health/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_live_but_not_ready_when_redis_is_unavailable(async_client, monkeypatch):
    class UnreachableCache:
        async def ping(self):
            raise ConnectionError("Redis is unavailable")

    monkeypatch.setitem(app.dependency_overrides, get_cache, UnreachableCache)
    response = await async_client.get("/health/ready")
    assert response.status_code == 503
    assert response.json() == {"detail": "Service is not ready"}
    assert (await async_client.get("/health/live")).status_code == 200

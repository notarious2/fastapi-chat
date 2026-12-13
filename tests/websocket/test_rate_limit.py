import uuid

from fastapi import status
from httpx import AsyncClient

from src.models import User


async def test_login_is_rate_limited_with_retry_after(async_client: AsyncClient, bob_user: User):
    payload = {"username": bob_user.username, "password": "wrong"}
    statuses = [(await async_client.post("/login/", data=payload)).status_code for _ in range(10)]
    assert statuses == [status.HTTP_400_BAD_REQUEST] * 10

    response = await async_client.post("/login/", data=payload)

    assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert 0 < int(response.headers["retry-after"]) <= 60


async def test_rate_limits_are_counted_per_client_address(async_client: AsyncClient, bob_user: User):
    payload = {"username": bob_user.username, "password": "wrong"}
    for _ in range(11):
        await async_client.post("/login/", data=payload)

    response = await async_client.post("/login/", data=payload, headers={"X-Forwarded-For": "198.51.100.7"})

    assert response.status_code == status.HTTP_400_BAD_REQUEST


async def test_websocket_messages_are_rate_limited(connect_ws, bob_user: User):
    ws = await connect_ws(bob_user)

    for _ in range(50):
        await ws.send_json({"type": "unknown"})
    await ws.send_json({"type": "unknown"})

    # 50 messages per 10 s: connect_ws' readiness check + 49 of these are handled, the last 2 are refused
    errors = [message.get("message") for message in await ws.collect(1.0)]
    assert errors.count("Type: unknown was not found") == 49
    assert errors.count("You have sent too many requests") == 2


async def test_spoofed_forwarded_addresses_do_not_bypass_the_login_limit(async_client: AsyncClient, bob_user: User):
    """Only the entry added by the trusted proxy counts; the client controls everything before it."""
    payload = {"username": bob_user.username, "password": "wrong"}
    real_address = f"real-{uuid.uuid4()}"  # unique: limits persist in Redis between test runs

    statuses = [
        (
            await async_client.post(
                "/login/", data=payload, headers={"X-Forwarded-For": f"10.0.0.{attempt}, {real_address}"}
            )
        ).status_code
        for attempt in range(11)
    ]

    assert statuses == [status.HTTP_400_BAD_REQUEST] * 10 + [status.HTTP_429_TOO_MANY_REQUESTS]


def test_client_address_without_trusted_proxy_ignores_the_header(mocker):
    from types import SimpleNamespace

    from src.config import settings
    from src.rate_limit import client_address

    mocker.patch.object(settings, "TRUSTED_PROXY_COUNT", 0)
    request = SimpleNamespace(headers={"x-forwarded-for": "1.2.3.4"}, client=SimpleNamespace(host="198.51.100.9"))

    assert client_address(request) == "198.51.100.9"

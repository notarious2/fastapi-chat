import asyncio
import time
from types import SimpleNamespace

import jwt
import pytest
from fastapi import status
from httpx import AsyncClient
from pytest_mock.plugin import MockerFixture

from src.authentication.sessions import REFRESH_GRACE_SECONDS
from src.authentication.utils import create_refresh_token
from src.config import settings
from src.main import app
from src.models import User
from tests.websocket.asgi_websocket import ASGIWebSocketClient


async def log_in(client: AsyncClient, user: User) -> dict[str, str]:
    response = await client.post("/login/", data={"username": user.username, "password": "password"})
    assert response.status_code == status.HTTP_200_OK
    client.cookies.clear()
    return dict(response.cookies)


async def get_chats(client: AsyncClient, access_token: str) -> int:
    return (await client.get("/chats/direct/", cookies={"access_token": access_token})).status_code


async def refresh(client: AsyncClient, refresh_token: str):
    response = await client.post("/refresh/", cookies={"refresh_token": refresh_token})
    client.cookies.clear()
    return response


def claims(token: str, secret: str) -> dict:
    return jwt.decode(token, options={"verify_signature": False})


async def test_login_tokens_belong_to_a_session(async_client: AsyncClient, bob_user: User):
    cookies = await log_in(async_client, bob_user)

    access, refresh_ = claims(cookies["access_token"], ""), claims(cookies["refresh_token"], "")
    assert access["sid"] == refresh_["sid"]
    assert refresh_["jti"]
    assert await get_chats(async_client, cookies["access_token"]) == status.HTTP_200_OK


@pytest.mark.parametrize("method", ["POST", "GET"])  # GET is still accepted for older frontends
async def test_logout_ends_the_session_immediately(async_client: AsyncClient, bob_user: User, method: str):
    cookies = await log_in(async_client, bob_user)

    response = await async_client.request(method, "/logout/", cookies=cookies)
    assert response.status_code == status.HTTP_200_OK
    async_client.cookies.clear()

    # copies of the tokens stop working right away, not when they expire
    response = await async_client.get("/chats/direct/", cookies={"access_token": cookies["access_token"]})
    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    assert response.json() == {"detail": "Session has ended"}
    assert (await refresh(async_client, cookies["refresh_token"])).status_code == status.HTTP_401_UNAUTHORIZED


async def test_logout_ends_only_its_own_session(async_client: AsyncClient, bob_user: User):
    laptop, phone = await log_in(async_client, bob_user), await log_in(async_client, bob_user)

    await async_client.post("/logout/", cookies=laptop)
    async_client.cookies.clear()

    assert await get_chats(async_client, laptop["access_token"]) == status.HTTP_401_UNAUTHORIZED
    assert await get_chats(async_client, phone["access_token"]) == status.HTTP_200_OK


async def test_refresh_rotates_the_refresh_token(async_client: AsyncClient, bob_user: User):
    cookies = await log_in(async_client, bob_user)

    response = await refresh(async_client, cookies["refresh_token"])

    assert response.status_code == status.HTTP_200_OK
    new_refresh = response.cookies["refresh_token"]
    assert claims(new_refresh, "")["jti"] != claims(cookies["refresh_token"], "")["jti"]
    assert claims(new_refresh, "")["sid"] == claims(cookies["refresh_token"], "")["sid"]
    assert await get_chats(async_client, response.cookies["access_token"]) == status.HTTP_200_OK
    # the refreshed access token lives as long as a fresh one (it used to be 4 times longer)
    lifetime = claims(response.cookies["access_token"], "")["exp"] - time.time()
    assert lifetime <= settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60 + 5


async def test_concurrent_refreshes_of_several_tabs_keep_the_session(async_client: AsyncClient, bob_user: User):
    """Tabs share the refresh token cookie and may all refresh at once when their access token expires."""
    cookies = await log_in(async_client, bob_user)

    responses = await asyncio.gather(*[refresh(async_client, cookies["refresh_token"]) for _ in range(4)])

    assert [response.status_code for response in responses] == [status.HTTP_200_OK] * 4
    for response in responses:
        assert (await refresh(async_client, response.cookies["refresh_token"])).status_code == status.HTTP_200_OK


async def test_replayed_refresh_token_ends_the_session(
    async_client: AsyncClient, bob_user: User, mocker: MockerFixture
):
    """A refresh token presented again after its grace period was copied before rotation: likely stolen."""
    cookies = await log_in(async_client, bob_user)
    rotated = (await refresh(async_client, cookies["refresh_token"])).cookies

    # within the grace period the previous token still works (another tab refreshing at the same moment)
    assert (await refresh(async_client, cookies["refresh_token"])).status_code == status.HTTP_200_OK

    later = time.time() + REFRESH_GRACE_SECONDS + 1
    mocker.patch("src.authentication.sessions.time", SimpleNamespace(time=lambda: later))
    response = await refresh(async_client, cookies["refresh_token"])
    assert response.status_code == status.HTTP_401_UNAUTHORIZED

    # the whole session has ended, including the legitimate holder's newer tokens
    assert (await refresh(async_client, rotated["refresh_token"])).status_code == status.HTTP_401_UNAUTHORIZED
    assert await get_chats(async_client, rotated["access_token"]) == status.HTTP_401_UNAUTHORIZED


async def test_refresh_token_issued_before_sessions_is_moved_onto_a_session(async_client: AsyncClient, bob_user: User):
    legacy_refresh = create_refresh_token(bob_user.email)  # no session id
    assert "sid" not in claims(legacy_refresh, "")

    response = await refresh(async_client, legacy_refresh)

    assert response.status_code == status.HTTP_200_OK
    assert claims(response.cookies["refresh_token"], "")["sid"]
    assert await get_chats(async_client, response.cookies["access_token"]) == status.HTTP_200_OK


async def test_websocket_closes_when_its_session_ends(async_client: AsyncClient, bob_user: User, mocker: MockerFixture):
    from src.websocket.handlers import socket_manager

    mocker.patch.object(settings, "SECONDS_TO_CHECK_SESSION", 0.1)
    cookies = await log_in(async_client, bob_user)
    ws = ASGIWebSocketClient(app, cookies={"access_token": cookies["access_token"]}, origin="http://localhost:3000")
    await ws.connect()
    try:
        await async_client.post("/logout/", cookies=cookies)

        with pytest.raises(ConnectionError):
            await ws.receive_until(lambda message: False, timeout=3)
        assert ws.close_code == 4401
    finally:
        await ws.close()
        await socket_manager.shutdown()

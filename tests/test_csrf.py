import pytest
from fastapi import status
from httpx import AsyncClient

from src.models import User

BLOCKED = {"detail": "Cross-site request blocked"}


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "https://evil.example"},
        {"Referer": "https://evil.example/page.html"},
        {"Origin": "null"},
    ],
    ids=["origin", "referer", "opaque-origin"],
)
async def test_state_changing_request_from_another_site_is_blocked(
    authenticated_bob_client: AsyncClient, emily_user: User, headers: dict
):
    response = await authenticated_bob_client.post(
        "/chat/direct/", json={"recipient_user_guid": str(emily_user.guid)}, headers=headers
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.json() == BLOCKED


async def test_login_from_another_site_is_blocked(async_client: AsyncClient, bob_user: User):
    """Login CSRF: a hidden form must not log the visitor into an attacker's account."""
    response = await async_client.post(
        "/login/",
        data={"username": bob_user.username, "password": "password"},
        headers={"Origin": "https://evil.example"},
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert "access_token" not in response.cookies


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "http://localhost:3000"},  # the frontend (ALLOWED_ORIGINS)
        {"Origin": "http://test"},  # the API's own origin (Swagger UI, admin panel)
        {"Referer": "http://localhost:3000/chat/"},
        {},  # no browser page involved
    ],
    ids=["frontend", "same-origin", "frontend-referer", "no-origin"],
)
async def test_state_changing_request_from_allowed_origin_succeeds(
    authenticated_bob_client: AsyncClient, emily_user: User, headers: dict
):
    response = await authenticated_bob_client.post(
        "/chat/direct/", json={"recipient_user_guid": str(emily_user.guid)}, headers=headers
    )

    assert response.status_code == status.HTTP_200_OK


async def test_reading_from_another_site_is_not_blocked_by_csrf(authenticated_bob_client: AsyncClient):
    # reads change nothing; CORS decides whether the other site may see the response
    response = await authenticated_bob_client.get("/chats/direct/", headers={"Origin": "https://evil.example"})

    assert response.status_code == status.HTTP_200_OK


async def test_cors_preflight_still_works(async_client: AsyncClient):
    response = await async_client.options(
        "/chat/direct/",
        headers={"Origin": "http://localhost:3000", "Access-Control-Request-Method": "POST"},
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.headers["access-control-allow-origin"] == "http://localhost:3000"

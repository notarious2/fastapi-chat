import pytest
from fastapi import HTTPException, status
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from src.admin.models import AdminUser
from src.admin.services import create_admin_token, verify_admin_user_by_token
from src.authentication.utils import create_access_token
from src.utils import get_hashed_password


@pytest.fixture
async def admin_user(db_session: AsyncSession) -> AdminUser:
    admin = AdminUser(
        name="Admin", username="site_admin", email="admin@example.com", password=get_hashed_password("s3cret-pass")
    )
    db_session.add(admin)
    await db_session.commit()
    return admin


def request_with_session() -> Request:
    return Request({"type": "http", "session": {}, "headers": []})


async def test_admin_can_log_in_and_open_the_admin_panel(async_client: AsyncClient, admin_user: AdminUser):
    response = await async_client.post("/admin/login", data={"username": "site_admin", "password": "s3cret-pass"})

    assert response.status_code == status.HTTP_302_FOUND
    response = await async_client.get("/admin/")
    assert response.status_code == status.HTTP_200_OK


async def test_admin_token_is_accepted(db_session: AsyncSession, admin_user: AdminUser):
    await verify_admin_user_by_token(create_admin_token(admin_user), request_with_session(), db_session)


async def test_user_access_token_is_not_an_admin_token(db_session: AsyncSession, admin_user: AdminUser):
    """User and admin tokens used to share one secret; a user token naming the admin must not open the panel."""
    user_token = create_access_token(subject=admin_user.username)

    with pytest.raises(HTTPException):
        await verify_admin_user_by_token(user_token, request_with_session(), db_session)


async def test_admin_panel_redirects_to_login_without_a_valid_session(async_client: AsyncClient):
    response = await async_client.get("/admin/")

    assert response.status_code == status.HTTP_302_FOUND
    assert response.headers["location"].endswith("/admin/login")


async def test_admin_login_is_blocked_after_repeated_failures(async_client: AsyncClient, admin_user: AdminUser):
    for _ in range(5):
        response = await async_client.post("/admin/login", data={"username": "site_admin", "password": "wrong"})
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    # even the right password is refused until the window has passed
    response = await async_client.post("/admin/login", data={"username": "site_admin", "password": "s3cret-pass"})
    assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS

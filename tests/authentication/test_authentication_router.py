from unittest import mock

from fastapi import status
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from src.authentication.utils import create_access_token
from src.models import User
from src.utils import get_hashed_password


async def test_user_login_succeeds_given_valid_credentials(async_client: AsyncClient, bob_user: User):
    url = "/login/"
    payload = {"username": bob_user.username, "password": "password"}

    response = await async_client.post(url, data=payload)

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {
        "first_name": bob_user.first_name,
        "last_name": bob_user.last_name,
        "email": bob_user.email,
        "username": bob_user.username,
        "user_guid": str(bob_user.guid),
        "user_image": None,
        "settings": {},
    }

    assert response.cookies["access_token"] == mock.ANY
    assert response.cookies["refresh_token"] == mock.ANY


async def test_user_login_succeeds_given_capitalized_username(async_client: AsyncClient, bob_user: User):
    url = "/login/"
    payload = {"username": bob_user.username.capitalize(), "password": "password"}

    response = await async_client.post(url, data=payload)

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {
        "first_name": bob_user.first_name,
        "last_name": bob_user.last_name,
        "email": bob_user.email,
        "username": bob_user.username,
        "user_guid": str(bob_user.guid),
        "user_image": None,
        "settings": {},
    }

    assert response.cookies["access_token"] == mock.ANY
    assert response.cookies["refresh_token"] == mock.ANY


async def test_user_login_succeeds_given_capitalized_email(async_client: AsyncClient, bob_user: User):
    url = "/login/"
    payload = {"username": bob_user.email.capitalize(), "password": "password"}

    response = await async_client.post(url, data=payload)

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {
        "first_name": bob_user.first_name,
        "last_name": bob_user.last_name,
        "email": bob_user.email,
        "username": bob_user.username,
        "user_guid": str(bob_user.guid),
        "user_image": None,
        "settings": {},
    }

    assert response.cookies["access_token"] == mock.ANY
    assert response.cookies["refresh_token"] == mock.ANY


async def test_user_login_fails_given_invalid_username(async_client: AsyncClient):
    url = "/login/"
    payload = {"username": "some username", "password": "password"}

    response = await async_client.post(url, data=payload)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json() == {"detail": "Incorrect email/username or password"}


async def test_user_login_fails_given_invalid_password(async_client: AsyncClient, bob_user: User):
    url = "/login/"
    payload = {"username": bob_user.username, "password": "wrong_password"}

    response = await async_client.post(url, data=payload)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json() == {"detail": "Incorrect email/username or password"}


async def test_username_equal_to_another_users_email_does_not_lock_that_user_out(
    db_session: AsyncSession, async_client: AsyncClient, bob_user: User
):
    # an account whose username is bob's email (possible before usernames were validated)
    db_session.add(User(username=bob_user.email, email="mallory@example.com", password=get_hashed_password("password")))
    await db_session.commit()

    # bob can still log in with his email and use the app with the token he gets
    response = await async_client.post("/login/", data={"username": bob_user.email, "password": "password"})
    assert response.status_code == status.HTTP_200_OK
    assert response.json()["user_guid"] == str(bob_user.guid)

    async_client.cookies.update({"access_token": create_access_token(subject=bob_user.email)})
    response = await async_client.get("/chats/direct/")
    assert response.status_code == status.HTTP_200_OK


async def test_user_login_succeeds_given_username(async_client: AsyncClient, bob_user: User):
    response = await async_client.post("/login/", data={"username": bob_user.username, "password": "password"})

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["user_guid"] == str(bob_user.guid)


async def test_login_records_last_login(db_session: AsyncSession, async_client: AsyncClient, bob_user: User):
    """last_login is written by a background task with its own session (the request's is closed by then)."""
    assert bob_user.last_login is None

    response = await async_client.post("/login/", data={"username": bob_user.username, "password": "password"})
    assert response.status_code == status.HTTP_200_OK

    await db_session.refresh(bob_user)
    assert bob_user.last_login is not None


async def test_deleted_user_cannot_log_in(db_session: AsyncSession, async_client: AsyncClient, bob_user: User):
    bob_user.is_deleted = True
    await db_session.commit()

    response = await async_client.post("/login/", data={"username": bob_user.username, "password": "password"})

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "access_token" not in response.cookies


async def test_unknown_user_login_checks_a_password_too(async_client: AsyncClient, mocker):
    """Skipping the (slow) password check for unknown users made them answer faster: account enumeration."""
    from src.authentication import services

    verify = mocker.spy(services, "verify_password")

    response = await async_client.post("/login/", data={"username": "nobody_here", "password": "whatever"})

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert verify.call_count == 1

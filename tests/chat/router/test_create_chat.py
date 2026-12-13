import asyncio
from unittest import mock
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import status
from httpx import AsyncClient, Response
from pytest_mock.plugin import MockerFixture
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.authentication.utils import create_access_token
from src.models import Chat, ChatType, User

url = "/chat/direct/"


@pytest.mark.integration
async def test_integration_post_succeeds_given_no_chat_exists(
    db_session: AsyncSession, authenticated_bob_client: AsyncClient, bob_user: User, emily_user: User
):
    payload: dict = {"recipient_user_guid": str(emily_user.guid)}

    response: Response = await authenticated_bob_client.post(url, json=payload)

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {
        "guid": mock.ANY,
        "chat_type": "direct",
        "created_at": mock.ANY,
        "updated_at": mock.ANY,
        "users": [
            {
                "guid": mock.ANY,
                "first_name": bob_user.first_name,
                "last_name": bob_user.last_name,
                "username": bob_user.username,
                "user_image": None,
            },
            {
                "guid": mock.ANY,
                "first_name": emily_user.first_name,
                "last_name": emily_user.last_name,
                "username": emily_user.username,
                "user_image": None,
            },
        ],
    }

    # check chat creation in db
    query = select(Chat).where(Chat.chat_type == ChatType.DIRECT).options(selectinload(Chat.users))
    result = await db_session.execute(query)
    chat: Chat | None = result.scalar_one_or_none()

    assert chat is not None
    assert chat.chat_type == ChatType.DIRECT
    assert {bob_user, emily_user} == set(chat.users)


@pytest.mark.integration
async def test_post_succeeds_given_no_chat_exists(
    mocker: MockerFixture,
    db_session: AsyncSession,
    authenticated_bob_client: AsyncClient,
    bob_emily_chat: Chat,
    emily_user: User,
):
    payload: dict = {"recipient_user_guid": str(uuid4())}

    mock_get_user_by_guid: AsyncMock = mocker.patch("src.chat.router.get_user_by_guid", return_value=emily_user)
    mock_direct_chat_exists: AsyncMock = mocker.patch("src.chat.router.direct_chat_exists", return_value=False)
    mock_create_direct_chat: AsyncMock = mocker.patch("src.chat.router.create_direct_chat", return_value=bob_emily_chat)

    response: Response = await authenticated_bob_client.post(url, json=payload)

    assert response.status_code == status.HTTP_200_OK
    assert {"guid", "users", "chat_type", "created_at", "updated_at"} == set(response.json().keys())
    mock_get_user_by_guid.assert_called_once()
    mock_direct_chat_exists.assert_called_once()
    mock_create_direct_chat.assert_called_once()


async def test_post_fails_given_chat_already_exists(
    mocker: AsyncMock, authenticated_bob_client: AsyncClient, bob_emily_chat: Chat, emily_user: User
):
    recipient_user_guid: str = str(uuid4())
    payload: dict = {"recipient_user_guid": recipient_user_guid}
    mock_get_user_by_guid: AsyncMock = mocker.patch("src.chat.router.get_user_by_guid", return_value=emily_user)
    mock_direct_chat_exists: AsyncMock = mocker.patch("src.chat.router.direct_chat_exists", return_value=True)
    mock_create_direct_chat: AsyncMock = mocker.patch("src.chat.router.create_direct_chat")

    response: Response = await authenticated_bob_client.post(url, json=payload)

    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.json() == {"detail": f"Chat with recipient user exists [{recipient_user_guid}]"}
    mock_get_user_by_guid.assert_called_once()
    mock_direct_chat_exists.assert_called_once()
    mock_create_direct_chat.assert_not_called()


async def test_post_fails_given_recipient_does_not_exist(
    mocker: MockerFixture,
    authenticated_bob_client: AsyncClient,
):
    mock_get_user_by_guid: AsyncMock = mocker.patch("src.chat.router.get_user_by_guid", return_value=None)
    mock_direct_chat_exists: AsyncMock = mocker.patch("src.chat.router.direct_chat_exists")
    mock_create_direct_chat: AsyncMock = mocker.patch("src.chat.router.create_direct_chat")
    recipient_user_guid: str = str(uuid4())
    payload: dict = {"recipient_user_guid": recipient_user_guid}

    response: Response = await authenticated_bob_client.post(url, json=payload)

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json() == {"detail": f"There is no recipient user with provided guid [{recipient_user_guid}]"}
    mock_get_user_by_guid.assert_called_once()
    mock_direct_chat_exists.assert_not_called()
    mock_create_direct_chat.assert_not_called()


async def count_direct_chats(db_session: AsyncSession, *users: User) -> int:
    query = select(func.count()).select_from(Chat).where(Chat.chat_type == ChatType.DIRECT)
    for user in users:
        query = query.where(Chat.users.contains(user))
    result = await db_session.execute(query)
    return result.scalar_one()


@pytest.mark.integration
async def test_concurrent_posts_create_a_single_chat(
    db_session: AsyncSession, async_client: AsyncClient, mocker: MockerFixture, bob_user: User, emily_user: User
):
    """Both users (or a double click) creating the same chat at once must not produce two chats."""
    from src.chat import router as chat_router_module

    original_direct_chat_exists = chat_router_module.direct_chat_exists

    async def slow_direct_chat_exists(*args, **kwargs):
        # widen the window between "does a chat exist?" and "create it" so that requests interleave there
        exists = await original_direct_chat_exists(*args, **kwargs)
        await asyncio.sleep(0.2)
        return exists

    mocker.patch("src.chat.router.direct_chat_exists", side_effect=slow_direct_chat_exists)
    bob_cookies = {"access_token": create_access_token(subject=bob_user.email)}
    emily_cookies = {"access_token": create_access_token(subject=emily_user.email)}

    responses = await asyncio.gather(
        *[
            async_client.post(url, json={"recipient_user_guid": str(emily_user.guid)}, cookies=bob_cookies)
            for _ in range(3)
        ],
        *[
            async_client.post(url, json={"recipient_user_guid": str(bob_user.guid)}, cookies=emily_cookies)
            for _ in range(3)
        ],
    )

    assert sorted(response.status_code for response in responses) == [200] + [409] * 5
    assert await count_direct_chats(db_session, bob_user, emily_user) == 1


@pytest.mark.integration
async def test_post_fails_given_recipient_is_the_current_user(
    db_session: AsyncSession, authenticated_bob_client: AsyncClient, bob_user: User
):
    response: Response = await authenticated_bob_client.post(url, json={"recipient_user_guid": str(bob_user.guid)})

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json() == {"detail": "Cannot create a chat with yourself"}
    assert await count_direct_chats(db_session, bob_user) == 0


@pytest.mark.integration
async def test_chat_is_not_created_when_creating_read_statuses_fails(
    db_session: AsyncSession, authenticated_bob_client: AsyncClient, mocker: MockerFixture, emily_user: User
):
    """Creating the chat and its read statuses is one transaction: a failure leaves no half-created chat."""
    mocker.patch.object(AsyncSession, "add_all", side_effect=RuntimeError("read statuses could not be added"))

    with pytest.raises(RuntimeError):
        await authenticated_bob_client.post(url, json={"recipient_user_guid": str(emily_user.guid)})

    mocker.stopall()
    assert await count_direct_chats(db_session) == 0


async def test_create_chat_can_reuse_existing_chat_after_a_retried_request(authenticated_bob_client, emily_user):
    data = {"recipient_user_guid": str(emily_user.guid), "reuse_existing": True}
    first = await authenticated_bob_client.post("/chat/direct/", json=data)
    retry = await authenticated_bob_client.post("/chat/direct/", json=data)
    assert first.status_code == retry.status_code == 200
    assert first.json()["guid"] == retry.json()["guid"]
    assert first.json()["users"] == retry.json()["users"]

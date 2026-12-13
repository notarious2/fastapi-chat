from unittest import mock
from uuid import uuid4

import pytest
from fastapi import status
from httpx import AsyncClient, Response

from src.authentication.utils import create_access_token
from src.models import Chat, ReadStatus, User


@pytest.mark.integration
async def test_get_messages_succeeds_given_existing_chat_with_messages(
    authenticated_bob_client: AsyncClient, bob_emily_chat: Chat, bob_emily_chat_messages_history: list[Chat]
):
    url: str = f"/chat/{bob_emily_chat.guid}/messages/"

    response: Response = await authenticated_bob_client.get(url)

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {"messages": mock.ANY, "has_more_messages": False, "last_read_message": None}
    messages = response.json()["messages"]
    assert len(messages) == 20
    assert set(messages[0].keys()) == {
        "message_guid",
        "content",
        "created_at",
        "user_guid",
        "chat_guid",
        "is_read",
    }


@pytest.mark.integration
async def test_get_messages_succeeds_given_existing_chat_with_messages_and_read_status_for_bob(
    authenticated_bob_client: AsyncClient,
    bob_emily_chat: Chat,
    bob_emily_chat_messages_history: list[Chat],
    bob_read_status: ReadStatus,
    emily_read_status: ReadStatus,
):
    url: str = f"/chat/{bob_emily_chat.guid}/messages/"

    response: Response = await authenticated_bob_client.get(url)

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {"has_more_messages": False, "messages": mock.ANY, "last_read_message": mock.ANY}
    messages = response.json()["messages"]
    assert len(messages) == 20
    assert sum([message["is_read"] for message in messages]) == 15


@pytest.mark.integration
async def test_get_messages_returns_all_messages_given_no_messages_are_read(
    authenticated_bob_client: AsyncClient, bob_emily_chat: Chat, bob_emily_chat_messages_history: list[Chat]
):
    url: str = f"/chat/{bob_emily_chat.guid}/messages/"

    response: Response = await authenticated_bob_client.get(url, params={"size": 10})

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {"messages": mock.ANY, "has_more_messages": False, "last_read_message": None}
    assert len(response.json()["messages"]) == 20


@pytest.mark.integration
async def test_get_messages_succeeds_given_existing_chat_without_messages(
    authenticated_bob_client: AsyncClient, bob_emily_chat: Chat
):
    url: str = f"/chat/{bob_emily_chat.guid}/messages/"

    response: Response = await authenticated_bob_client.get(url)

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {"messages": [], "has_more_messages": False, "last_read_message": None}


@pytest.mark.integration
async def test_get_messages_fails_given_chat_does_not_exist(authenticated_bob_client: AsyncClient):
    url = f"/chat/{uuid4()}/messages/"

    response = await authenticated_bob_client.get(url)

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json() == {"detail": "Chat with provided guid does not exist"}


@pytest.mark.integration
async def test_get_messages_fails_given_user_is_not_chat_participant(
    authenticated_doug_client: AsyncClient, bob_emily_chat: Chat
):
    url: str = f"/chat/{bob_emily_chat.guid}/messages/"

    response: Response = await authenticated_doug_client.get(url)

    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.json() == {"detail": "You don't have access to this chat"}


@pytest.mark.integration
async def test_get_messages_fails_for_non_participant_even_when_messages_are_cached(
    async_client: AsyncClient, bob_user: User, doug_user: User, bob_emily_chat: Chat, bob_emily_chat_messages_history
):
    url: str = f"/chat/{bob_emily_chat.guid}/messages/"

    # bob (a participant) populates the cache
    async_client.cookies.update({"access_token": create_access_token(subject=bob_user.email)})
    response: Response = await async_client.get(url)
    assert response.status_code == status.HTTP_200_OK

    # doug (not a participant) requests the same page
    async_client.cookies.update({"access_token": create_access_token(subject=doug_user.email)})
    response = await async_client.get(url)

    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.json() == {"detail": "You don't have access to this chat"}


@pytest.mark.integration
async def test_get_messages_returns_requesting_users_own_last_read_message(
    async_client: AsyncClient,
    bob_user: User,
    emily_user: User,
    bob_emily_chat: Chat,
    bob_emily_chat_messages_history: list,
    bob_read_status: ReadStatus,
    emily_read_status: ReadStatus,
):
    url: str = f"/chat/{bob_emily_chat.guid}/messages/"

    for user, last_read_message in (
        (bob_user, bob_emily_chat_messages_history[9]),
        (emily_user, bob_emily_chat_messages_history[14]),
    ):
        async_client.cookies.update({"access_token": create_access_token(subject=user.email)})
        response: Response = await async_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["last_read_message"]["guid"] == str(last_read_message.guid)

from unittest import mock

from fastapi import status
from httpx import AsyncClient

from src.config import settings
from src.dependencies import get_cache
from src.models import Chat, User
from src.utils import get_direct_chats_cache_key


async def test_get_user_chats_succeeds_given_chat_exists(authenticated_bob_client: AsyncClient, bob_emily_chat: Chat):
    response = await authenticated_bob_client.get("/chats/direct/")

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {"chats": mock.ANY, "total_unread_messages_count": 0}

    chats = response.json()["chats"]
    assert len(chats) == 1
    assert set(chats[0].keys()) == {
        "chat_guid",
        "chat_type",
        "created_at",
        "updated_at",
        "users",
        "new_messages_count",
    }


async def test_get_user_chats_succeeds_given_user_has_multiple_chats(
    authenticated_bob_client: AsyncClient, bob_emily_chat: Chat, bob_doug_chat: Chat
):
    response = await authenticated_bob_client.get("/chats/direct/")

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {"chats": mock.ANY, "total_unread_messages_count": 0}

    chats = response.json()["chats"]
    assert len(chats) == 2
    for chat in chats:
        assert set(chat.keys()) == {
            "chat_guid",
            "chat_type",
            "created_at",
            "updated_at",
            "users",
            "new_messages_count",
        }


async def test_get_user_chats_ignores_redis_cache_when_disabled(authenticated_bob_client, bob_user: User, monkeypatch):
    cache = await get_cache()
    key = get_direct_chats_cache_key(bob_user.guid)
    await cache.set(key, '{"chats":[],"total_unread_messages_count":99}', ex=30)
    monkeypatch.setattr(settings, "REDIS_CACHE_ENABLED", False)
    try:
        response = await authenticated_bob_client.get("/chats/direct/")
        assert response.status_code == 200
        assert response.json() == {"chats": [], "total_unread_messages_count": 0}
    finally:
        await cache.delete(key)

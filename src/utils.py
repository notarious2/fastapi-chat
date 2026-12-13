from uuid import UUID

import redis.asyncio as aioredis
from passlib.context import CryptContext

from src.models import User

password_context = CryptContext(schemes=["bcrypt"], deprecated="auto")


# bcrypt only uses the first 72 bytes of a password. bcrypt < 5 dropped the rest silently, bcrypt 5 raises instead;
# truncating here keeps every existing hash valid and long passwords working exactly as before.
BCRYPT_MAX_PASSWORD_BYTES = 72


def _bcrypt_secret(password: str) -> bytes:
    return password.encode("utf-8")[:BCRYPT_MAX_PASSWORD_BYTES]


def get_hashed_password(password: str) -> str:
    return password_context.hash(_bcrypt_secret(password))


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return password_context.verify(_bcrypt_secret(plain_password), hashed_password)


# Cached responses are invalidated without scanning Redis (SCAN walks the whole keyspace, on every message):
# - a user's chat list has one known key, which is deleted;
# - message pages and contact lists are many keys, so their keys contain a version number; invalidating them
#   increments the version (one command) and the old keys simply expire.
CACHE_VERSION_TTL_SECONDS = 60 * 60 * 24 * 30


async def _get_cache_version(cache: aioredis.Redis, scope: str) -> int:
    return int(await cache.get(f"cache-version:{scope}") or 0)


async def _bump_cache_version(cache: aioredis.Redis, scope: str) -> None:
    key = f"cache-version:{scope}"
    await cache.incr(key)
    await cache.expire(key, CACHE_VERSION_TTL_SECONDS)


async def get_messages_cache_key(cache: aioredis.Redis, *, chat_guid: UUID, user_guid: UUID, size: int) -> str:
    version = await _get_cache_version(cache, f"messages:{chat_guid}")
    return f"messages:{chat_guid}:v{version}:{user_guid}:{size}"


def get_direct_chats_cache_key(user_guid: UUID) -> str:
    return f"direct_chats_{user_guid}"


async def get_all_users_cache_key(cache: aioredis.Redis, *, user_guid: UUID) -> str:
    version = await _get_cache_version(cache, "all_users")
    return f"all_users:v{version}:{user_guid}"


async def clear_cache_for_get_messages(cache: aioredis.Redis, chat_guid: UUID):
    await _bump_cache_version(cache, f"messages:{chat_guid}")


async def clear_cache_for_get_direct_chats(cache: aioredis.Redis, user: User):
    await cache.delete(get_direct_chats_cache_key(user.guid))


async def clear_cache_for_all_users(cache: aioredis.Redis):
    await _bump_cache_version(cache, "all_users")

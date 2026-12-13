"""
Server-side login sessions, stored in Redis.

Every login creates a session; its id ("sid") is in both the access and the refresh token, so a session can be
ended at any time (logout, account claimed by Google sign-in) and its tokens stop working immediately.

Refresh tokens are rotated: each refresh issues a new refresh token (a new "jti") and the previous one stops
working. The previous token is still accepted for a short grace period, because several tabs of one browser share
the cookie and may refresh at the same moment. Presenting an older refresh token after that means it was copied
before being rotated (stolen), so the whole session is ended.
"""

import time
import uuid

import redis.asyncio as aioredis

from src.config import settings
from src.models import User

REFRESH_GRACE_SECONDS = 60

# atomically checks a presented refresh token id and rotates it (concurrent refreshes must not race)
_ROTATE_SCRIPT = """
local key = KEYS[1]
local presented, new_jti, now, grace, ttl = ARGV[1], ARGV[2], tonumber(ARGV[3]), tonumber(ARGV[4]), tonumber(ARGV[5])
if redis.call('EXISTS', key) == 0 then
  return {'missing'}
end
local current = redis.call('HGET', key, 'jti')
local previous = redis.call('HGET', key, 'prev_jti')
local previous_until = tonumber(redis.call('HGET', key, 'prev_until') or '0')
if presented == current then
  redis.call('HSET', key, 'jti', new_jti, 'prev_jti', current, 'prev_until', now + grace)
  redis.call('EXPIRE', key, ttl)
  return {'rotated', new_jti}
end
if presented == previous and now < previous_until then
  return {'rotated', current}
end
redis.call('DEL', key)
return {'reused'}
"""


def _session_key(session_id: str) -> str:
    return f"session:{session_id}"


def _user_sessions_key(user: User) -> str:
    return f"user:{user.guid}:sessions"


def _session_ttl_seconds() -> int:
    return settings.REFRESH_TOKEN_EXPIRE_MINUTES * 60


async def create_session(cache: aioredis.Redis, *, user: User) -> tuple[str, str]:
    """Creates a session for the user. Returns (session id, refresh token id)."""
    session_id, refresh_token_id = uuid.uuid4().hex, uuid.uuid4().hex
    await cache.hset(
        _session_key(session_id),
        mapping={"user": str(user.guid), "jti": refresh_token_id, "prev_jti": "", "prev_until": 0},
    )
    await cache.expire(_session_key(session_id), _session_ttl_seconds())
    await cache.sadd(_user_sessions_key(user), session_id)
    await cache.expire(_user_sessions_key(user), _session_ttl_seconds())
    return session_id, refresh_token_id


async def session_exists(cache: aioredis.Redis, session_id: str) -> bool:
    return bool(await cache.exists(_session_key(session_id)))


async def rotate_refresh_token(cache: aioredis.Redis, *, session_id: str, refresh_token_id: str) -> str | None:
    """
    Returns the refresh token id to issue next, or None if the session is over (missing, or ended now because an
    already rotated refresh token was presented again).
    """
    result = await cache.eval(
        _ROTATE_SCRIPT,
        1,
        _session_key(session_id),
        refresh_token_id,
        uuid.uuid4().hex,
        int(time.time()),
        REFRESH_GRACE_SECONDS,
        _session_ttl_seconds(),
    )
    status = result[0].decode() if isinstance(result[0], bytes) else result[0]
    if status != "rotated":
        return None
    new_id = result[1]
    return new_id.decode() if isinstance(new_id, bytes) else new_id


async def end_session(cache: aioredis.Redis, session_id: str) -> None:
    await cache.delete(_session_key(session_id))


async def end_all_sessions(cache: aioredis.Redis, *, user: User) -> None:
    """Ends every session of the user (e.g. the account was claimed by Google sign-in)."""
    key = _user_sessions_key(user)
    session_ids = await cache.smembers(key)
    for session_id in session_ids:
        await end_session(cache, session_id.decode() if isinstance(session_id, bytes) else session_id)
    await cache.delete(key)

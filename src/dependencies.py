from typing import Annotated

import jwt
import redis.asyncio as aioredis
from fastapi import Cookie, Depends, HTTPException, WebSocket, WebSocketException, status
from sqlalchemy.ext.asyncio import AsyncSession

from src.authentication.services import get_user_by_login_identifier
from src.authentication.sessions import session_exists
from src.config import settings
from src.database import get_async_session, redis_pool
from src.models import User


async def get_cache() -> aioredis.Redis:
    return aioredis.Redis(connection_pool=redis_pool)


def get_session_id(access_token: str | None) -> str | None:
    """Session id of an access token whose signature has already been verified (None for older tokens)."""
    if not access_token:
        return None
    try:
        payload = jwt.decode(
            access_token,
            settings.JWT_ACCESS_SECRET_KEY,
            algorithms=[settings.ENCRYPTION_ALGORITHM],
            options={"verify_exp": False},
        )
    except jwt.PyJWTError:
        return None
    return payload.get("sid")


async def get_current_user(
    access_token: Annotated[str | None, Cookie()],
    db_session: AsyncSession = Depends(get_async_session),
    cache: aioredis.Redis = Depends(get_cache),
) -> User:
    try:
        payload = jwt.decode(access_token, settings.JWT_ACCESS_SECRET_KEY, algorithms=[settings.ENCRYPTION_ALGORITHM])
        login_identifier: str = payload.get("sub")
        if not login_identifier:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Could not validate credentials",
                headers={"WWW-Authenticate": "Bearer"},
            )
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token expired")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid Access Token")
    except jwt.PyJWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    user: User | None = await get_user_by_login_identifier(db_session, login_identifier=login_identifier)

    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if user.is_deleted:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User is not active",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # tokens issued before the user's sessions were ended (e.g. the account was claimed by Google sign-in)
    if payload.get("ver", 0) != user.session_version:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session has ended")

    # logged out (or otherwise ended) sessions stop working immediately, not when the token expires;
    # tokens issued before server-side sessions carry no session id and stay valid until they expire
    if (session_id := payload.get("sid")) and not await session_exists(cache, session_id):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session has ended")

    return user


async def get_cache_setting():
    return settings.REDIS_CACHE_ENABLED


def get_allowed_origins() -> set[str]:
    return {origin.strip().rstrip("/") for origin in settings.ALLOWED_ORIGINS.split(",") if origin.strip()}


async def verify_websocket_origin(websocket: WebSocket) -> None:
    """
    Browsers attach cookies to cross-site websocket handshakes (cookies are SameSite=None) and CORS does not
    apply to websockets, so any website could open an authenticated socket on behalf of a visitor
    (cross-site websocket hijacking). Browsers always send Origin, so reject handshakes from unknown origins.
    Clients without an Origin header (non-browser clients) cannot ride a victim's cookies and are allowed.
    """
    origin = websocket.headers.get("origin")
    if origin is not None and origin.rstrip("/") not in get_allowed_origins():
        raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION, reason="Origin not allowed")

import asyncio
import functools
import logging
import secrets

from fastapi import status
from httpx import AsyncClient, Response
from sqlalchemy import and_, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import sessionmaker
from starlette.concurrency import run_in_threadpool

from src.config import settings
from src.models import User
from src.utils import get_hashed_password, verify_password

logger = logging.getLogger(__name__)


# Authenticate user based on username/email and password
async def authenticate_user(db_session: AsyncSession, login_identifier: str, password: str) -> User | None:
    # Introduce a small delay to mitigate user enumeration attacks
    await asyncio.sleep(0.1)

    user: User | None = await get_user_by_login_identifier(db_session, login_identifier=login_identifier)

    # the password is always checked (against a dummy hash for unknown users), so the response time does not
    # reveal whether an account exists
    password_matches = await run_in_threadpool(_verify_login_password, password, user.password if user else None)
    if not user or not password_matches or user.is_deleted:
        return None

    return user


def _verify_login_password(password: str, password_hash: str | None) -> bool:
    return verify_password(plain_password=password, hashed_password=password_hash or _dummy_password_hash())


@functools.cache
def _dummy_password_hash() -> str:
    return get_hashed_password(secrets.token_urlsafe(16))


async def get_user_by_login_identifier(db_session: AsyncSession, *, login_identifier: str) -> User | None:
    """
    An identifier containing "@" is an email, anything else a username. Matching both columns at once let a
    username equal to another user's email match two users, which broke every request of that user.
    """
    column = User.email if "@" in login_identifier else User.username
    query = select(User).where(column == login_identifier)
    result = await db_session.execute(query)
    user: User | None = result.scalars().first()

    return user


async def get_user_by_email(db_session: AsyncSession, *, email: str) -> User | None:
    query = select(User).where(and_(User.email == email, User.is_deleted.is_(False)))
    result = await db_session.execute(query)
    user: User | None = result.scalar_one_or_none()

    return user


def get_unusable_password_hash() -> str:
    """Hash of a random password nobody knows: password login is impossible, the hash format stays valid."""
    return get_hashed_password(secrets.token_urlsafe(32))


async def claim_account_for_google(db_session: AsyncSession, *, user: User) -> None:
    """Disables the password of an account claimed by Google sign-in and ends all of its sessions."""
    user.password = get_unusable_password_hash()
    user.google_linked = True
    user.session_version += 1
    await db_session.commit()


async def create_user_from_google_credentials(db_session: AsyncSession, **kwargs) -> User:
    hashed_password = get_unusable_password_hash()

    # emails are stored in lower case, like at registration (lookups use the lower case form)
    email: str = kwargs["email"].lower()
    user = User(
        username=email,  # Using Google email as username
        email=email,
        first_name=kwargs.get("given_name") or "",
        last_name=kwargs.get("family_name") or "",
        user_image=kwargs.get("picture"),
        password=hashed_password,
        google_linked=True,
    )
    db_session.add(user)
    await db_session.commit()

    return user


GOOGLE_TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"


def _is_true(value) -> bool:
    # tokeninfo returns "true"/"false" strings, userinfo returns booleans
    return value is True or str(value).lower() == "true"


async def verify_google_token(google_access_token: str) -> dict | None:
    """
    Returns the Google profile of the token's owner, or None if the token must not be trusted.

    A valid Google access token alone proves nothing about this app: any website using "Sign in with Google"
    receives tokens for its visitors and could replay them here to log in as them. So the token must have
    been issued to this app's client (GOOGLE_CLIENT_ID), and the email must be verified by Google.
    """
    if not settings.GOOGLE_CLIENT_ID:
        return None

    async with AsyncClient(timeout=10) as client:
        # the token travels in the request body/header, never in a URL (URLs end up in logs)
        token_response: Response = await client.post(GOOGLE_TOKENINFO_URL, data={"access_token": google_access_token})
        if token_response.status_code != status.HTTP_200_OK:
            return None
        token_info: dict = token_response.json()

        if token_info.get("aud") != settings.GOOGLE_CLIENT_ID:
            logger.warning("Google token issued to another client was rejected")
            return None
        if not token_info.get("email") or not _is_true(token_info.get("email_verified")):
            return None

        user_response: Response = await client.get(
            GOOGLE_USERINFO_URL, headers={"Authorization": f"Bearer {google_access_token}"}
        )
        if user_response.status_code != status.HTTP_200_OK:
            return None
        user_info: dict = user_response.json()

    # the profile must belong to the same Google account the token was checked for
    if user_info.get("sub") != token_info.get("sub"):
        return None
    if str(user_info.get("email", "")).lower() != str(token_info["email"]).lower():
        return None
    if not _is_true(user_info.get("email_verified")):
        return None

    return user_info


async def update_user_last_login(session_maker: sessionmaker, *, user_id: int) -> None:
    """
    Runs as a background task after the response, so it opens its own session: the request's session is
    already closed by then (FastAPI ends dependencies with yield before background tasks).
    """
    async with session_maker() as db_session:
        await db_session.execute(update(User).where(User.id == user_id).values(last_login=func.now()))
        await db_session.commit()

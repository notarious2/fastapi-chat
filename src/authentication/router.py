import logging
from datetime import datetime, timedelta
from typing import Annotated

import jwt
import redis.asyncio as aioredis
from fastapi import APIRouter, BackgroundTasks, Cookie, Depends, HTTPException, Response, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import sessionmaker

from src.authentication.schemas import GoogleLoginSchema, UserLoginResponseSchema
from src.authentication.services import (
    authenticate_user,
    claim_account_for_google,
    create_user_from_google_credentials,
    get_user_by_email,
    get_user_by_login_identifier,
    update_user_last_login,
    verify_google_token,
)
from src.authentication.sessions import create_session, end_all_sessions, end_session, rotate_refresh_token
from src.authentication.utils import create_access_token, create_refresh_token
from src.config import settings
from src.database import get_async_session, get_session_maker
from src.dependencies import get_cache
from src.models import User
from src.rate_limit import RateLimiter

logger = logging.getLogger(__name__)

auth_router = APIRouter(tags=["Authentication"])


def set_auth_cookies(response: Response, *, access_token: str, refresh_token: str) -> None:
    response.set_cookie(key="access_token", value=access_token, httponly=True, samesite="none", secure=True)
    response.set_cookie(key="refresh_token", value=refresh_token, httponly=True, samesite="none", secure=True)


async def start_session(response: Response, cache: aioredis.Redis, *, user: User, login_identifier: str) -> None:
    """Creates a server-side session for the user and sets its access and refresh token cookies."""
    session_id, refresh_token_id = await create_session(cache, user=user)
    set_auth_cookies(
        response,
        access_token=create_access_token(login_identifier, session_version=user.session_version, session_id=session_id),
        refresh_token=create_refresh_token(
            login_identifier,
            session_version=user.session_version,
            session_id=session_id,
            refresh_token_id=refresh_token_id,
        ),
    )


@auth_router.post(
    "/google-login/",
    dependencies=[
        Depends(RateLimiter(times=50, hours=24)),  # keep lower of result on top
        Depends(RateLimiter(times=10, minutes=1)),
    ],
    summary="Login with Google oauth2",
)
async def login_with_google(
    response: Response,
    google_login_schema: GoogleLoginSchema,
    background_tasks: BackgroundTasks,
    db_session: AsyncSession = Depends(get_async_session),
    cache: aioredis.Redis = Depends(get_cache),
    session_maker: sessionmaker = Depends(get_session_maker),
):
    if not settings.GOOGLE_CLIENT_ID:
        logger.error("Google sign-in is refused: GOOGLE_CLIENT_ID is not configured")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Google sign-in is not available")

    google_access_token: str = google_login_schema.access_token
    user_info: dict | None = await verify_google_token(google_access_token)

    if not user_info:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Could not verify Google credentials")

    # email field is case insensitive, db holds only lower case representation
    email: str = str(user_info.get("email", "")).lower()
    if not email:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Email was not provided")

    # a deleted account keeps its email: never sign it in, and never try to create a second account for it
    existing_user: User | None = await get_user_by_login_identifier(db_session, login_identifier=email)
    if existing_user and existing_user.is_deleted:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User is not active")

    if not (user := await get_user_by_email(db_session, email=email)):
        user: User = await create_user_from_google_credentials(db_session, **user_info)

    else:
        if not user.google_linked:
            # Google just proved who owns this email. The account was created with a password by someone who
            # may not own the email (registration does not verify emails), so it is claimed: the password is
            # disabled and every existing session ends. From now on the account signs in with Google only.
            await claim_account_for_google(db_session, user=user)
            await end_all_sessions(cache, user=user)
        # update last login for existing user
        background_tasks.add_task(update_user_last_login, session_maker, user_id=user.id)

    # Send access and refresh tokens in HTTP only cookies
    await start_session(response, cache, user=user, login_identifier=email)

    login_response = UserLoginResponseSchema.model_validate(user)
    return login_response


@auth_router.post(
    "/login/",
    dependencies=[
        Depends(RateLimiter(times=50, hours=24)),  # keep lower of result on top
        Depends(RateLimiter(times=10, minutes=1)),
    ],
    summary="Create access and refresh tokens for a user",
)
async def login(
    response: Response,
    background_tasks: BackgroundTasks,
    db_session: AsyncSession = Depends(get_async_session),
    cache: aioredis.Redis = Depends(get_cache),
    session_maker: sessionmaker = Depends(get_session_maker),
    form_data: OAuth2PasswordRequestForm = Depends(),
):
    login_identifier, password = form_data.username.lower(), form_data.password
    user: User | None = await authenticate_user(
        db_session=db_session, login_identifier=login_identifier, password=password
    )

    if not user:
        existing_user: User | None = await get_user_by_login_identifier(db_session, login_identifier=login_identifier)
        if existing_user and existing_user.google_linked:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="This account signs in with Google")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Incorrect email/username or password")

    # create token based on login identifier instead of static username/email
    await start_session(response, cache, user=user, login_identifier=login_identifier)

    # update last login date
    background_tasks.add_task(update_user_last_login, session_maker, user_id=user.id)

    login_response = UserLoginResponseSchema.model_validate(user)
    return login_response


@auth_router.post("/refresh/", summary="Create new access token for user")
async def get_new_access_token_from_refresh_token(
    refresh_token: Annotated[str, Cookie()],
    response: Response,
    db_session: AsyncSession = Depends(get_async_session),
    cache: aioredis.Redis = Depends(get_cache),
):
    try:
        payload = jwt.decode(refresh_token, settings.JWT_REFRESH_SECRET_KEY, algorithms=[settings.ENCRYPTION_ALGORITHM])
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

    if payload.get("ver", 0) != user.session_version:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session has ended")

    if session_id := payload.get("sid"):
        # rotation: this refresh token is replaced by a new one (see src.authentication.sessions)
        refresh_token_id: str | None = await rotate_refresh_token(
            cache, session_id=session_id, refresh_token_id=payload.get("jti", "")
        )
        if not refresh_token_id:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session has ended")
    else:
        # a refresh token issued before server-side sessions: move it onto a session
        session_id, refresh_token_id = await create_session(cache, user=user)

    set_auth_cookies(
        response,
        access_token=create_access_token(login_identifier, session_version=user.session_version, session_id=session_id),
        refresh_token=create_refresh_token(
            login_identifier,
            session_version=user.session_version,
            session_id=session_id,
            refresh_token_id=refresh_token_id,
        ),
    )

    return "Access token has been successfully refreshed"


# POST is the method to use; GET is still accepted for frontends deployed before the change
@auth_router.api_route("/logout/", methods=["POST", "GET"], summary="Logout: end the session and remove cookies")
async def logout(
    response: Response,
    access_token: Annotated[str | None, Cookie()] = None,
    refresh_token: Annotated[str | None, Cookie()] = None,
    cache: aioredis.Redis = Depends(get_cache),
):
    # the session ends on the server, so copies of its tokens stop working too (even an expired access token
    # identifies the session to end)
    for token, secret in (
        (access_token, settings.JWT_ACCESS_SECRET_KEY),
        (refresh_token, settings.JWT_REFRESH_SECRET_KEY),
    ):
        if not token:
            continue
        try:
            payload = jwt.decode(
                token, secret, algorithms=[settings.ENCRYPTION_ALGORITHM], options={"verify_exp": False}
            )
        except jwt.PyJWTError:
            continue
        if session_id := payload.get("sid"):
            await end_session(cache, session_id)

    expires = datetime.utcnow() + timedelta(seconds=1)
    for key in ("access_token", "refresh_token"):
        response.set_cookie(
            key=key,
            value="",
            secure=True,
            httponly=True,
            samesite="none",
            expires=expires.strftime("%a, %d %b %Y %H:%M:%S GMT"),
        )
    return "Cookies removed"

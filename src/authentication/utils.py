from datetime import datetime, timedelta
from typing import Any

from jose import jwt

from src.config import settings


def create_access_token(subject: str | Any, expires_delta: int = None, session_version: int = 0) -> str:
    if expires_delta is not None:
        expires_delta = datetime.utcnow() + expires_delta
    else:
        expires_delta = datetime.utcnow() + timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)

    # "ver": the user's session version when the token was issued (see User.session_version)
    to_encode = {"exp": expires_delta, "sub": str(subject), "ver": session_version}
    encoded_jwt = jwt.encode(to_encode, settings.JWT_ACCESS_SECRET_KEY, settings.ENCRYPTION_ALGORITHM)
    return encoded_jwt


def create_refresh_token(subject: str | Any, expires_delta: int = None, session_version: int = 0) -> str:
    if expires_delta is not None:
        expires_delta = datetime.utcnow() + expires_delta
    else:
        expires_delta = datetime.utcnow() + timedelta(minutes=settings.REFRESH_TOKEN_EXPIRE_MINUTES)

    # "ver": the user's session version when the token was issued (see User.session_version)
    to_encode = {"exp": expires_delta, "sub": str(subject), "ver": session_version}
    encoded_jwt = jwt.encode(to_encode, settings.JWT_REFRESH_SECRET_KEY, settings.ENCRYPTION_ALGORITHM)
    return encoded_jwt

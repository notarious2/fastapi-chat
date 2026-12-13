from typing import Optional

import redis.asyncio as aioredis
from fastapi import HTTPException
from sqladmin.authentication import AuthenticationBackend
from starlette.requests import Request
from starlette.responses import RedirectResponse

from src.admin.models import AdminUser
from src.admin.services import (
    admin_login_allowed,
    authenticate_admin_user,
    create_admin_token,
    record_failed_admin_login,
    verify_admin_user_by_token,
)
from src.config import settings
from src.database import async_session_maker, redis_pool


def client_address(request: Request) -> str:
    forwarded_for = request.headers.get("x-forwarded-for")
    if forwarded_for:
        return forwarded_for.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


class AdminAuth(AuthenticationBackend):
    async def login(self, request: Request) -> bool:
        form = await request.form()
        login_identifier, password = form["username"], form["password"]
        cache = aioredis.Redis(connection_pool=redis_pool)
        address = client_address(request)

        if not await admin_login_allowed(cache, client_address=address):
            raise HTTPException(status_code=429, detail="Too many failed login attempts, try again later")

        # Validate username/password credentials
        async with async_session_maker() as db_session:
            admin: AdminUser | None = await authenticate_admin_user(
                db_session=db_session, login_identifier=login_identifier, password=password
            )

        if not admin:
            await record_failed_admin_login(cache, client_address=address)
            raise HTTPException(status_code=401, detail="Invalid Credentials")

        request.session.update({"token": create_admin_token(admin)})
        return True

    async def logout(self, request: Request) -> bool:
        request.session.clear()
        return True

    async def authenticate(self, request: Request) -> Optional[RedirectResponse]:
        token = request.session.get("token")

        if not token:
            return RedirectResponse(request.url_for("admin:login"), status_code=302)

        # Check the token; an invalid or expired one leads back to the login page
        try:
            async with async_session_maker() as db_session:
                await verify_admin_user_by_token(token=token, db_session=db_session, request=request)
        except HTTPException:
            return RedirectResponse(request.url_for("admin:login"), status_code=302)

        return True


authentication_backend = AdminAuth(secret_key=settings.ADMIN_SECRET_KEY)

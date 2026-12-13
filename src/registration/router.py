import logging

import redis.asyncio as aioredis
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from redis.exceptions import RedisError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import sessionmaker

from src.database import get_async_session, get_session_maker
from src.dependencies import get_cache, get_cache_setting
from src.models import User
from src.rate_limit import RateLimiter
from src.registration.schemas import UserRegisterSchema
from src.registration.services import (
    ImageSaver,
    ProfileImage,
    create_user,
    get_user_by_email_or_username,
    validate_profile_image,
)
from src.utils import clear_cache_for_all_users

logger = logging.getLogger(__name__)

account_router = APIRouter(tags=["Account Management"])

# user data and image in one endpoint
# https://github.com/tiangolo/fastapi/issues/2257
# https://stackoverflow.com/questions/60127234/how-to-use-a-pydantic-model-with-form-data-in-fastapi


@account_router.post(
    "/register/",
    dependencies=[
        Depends(RateLimiter(times=20, hours=24)),  # keep lower of result on top
        Depends(RateLimiter(times=5, minutes=10)),
    ],
    summary="Register user",
)
async def register_user(
    background_tasks: BackgroundTasks,
    db_session: AsyncSession = Depends(get_async_session),
    session_maker: sessionmaker = Depends(get_session_maker),
    cache: aioredis.Redis = Depends(get_cache),
    user_schema: UserRegisterSchema = Depends(UserRegisterSchema),
    cache_enabled: bool = Depends(get_cache_setting),
):
    # validate the image before anything is created (size, real format, dimensions)
    profile_image: ProfileImage | None = None
    if user_schema.uploaded_image and user_schema.uploaded_image.filename:
        profile_image = await validate_profile_image(user_schema.uploaded_image)

    # check if user with username or email already exists
    if await get_user_by_email_or_username(db_session, email=user_schema.email, username=user_schema.username):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="User with provided credentials already exists"
        )

    try:
        user: User = await create_user(db_session, user_schema=user_schema)
    except IntegrityError:
        # registered concurrently with the same email or username
        await db_session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="User with provided credentials already exists"
        )
    except Exception:
        # details (SQL, parameters) are logged, never sent to the client
        logger.exception("Registration failed")
        await db_session.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Could not register the user")

    # background_task is executed after the response is sent to the client.
    # this allows to save an image without affecting the user experience.
    if profile_image:
        image_saver = ImageSaver(session_maker, user=user, cache=cache if cache_enabled else None)
        background_tasks.add_task(image_saver.save_user_image, user, profile_image)

    if cache_enabled:
        try:
            await clear_cache_for_all_users(cache)
        except RedisError:
            logger.exception("Could not invalidate the contact cache after registration")
    return "User has been successfully created"

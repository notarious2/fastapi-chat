import logging
import os
from dataclasses import dataclass
from io import BytesIO

import redis.asyncio as aioredis
from fastapi import HTTPException, UploadFile, status
from PIL import Image, UnidentifiedImageError
from redis.exceptions import RedisError
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import sessionmaker
from starlette.concurrency import run_in_threadpool

from src.config import settings
from src.models import User
from src.registration.schemas import UserRegisterSchema
from src.utils import clear_cache_for_all_users, get_hashed_password

logger = logging.getLogger(__name__)


MAX_PROFILE_IMAGE_BYTES = 5 * 1024 * 1024  # 5 MB
# a small compressed file can decode into a huge bitmap ("decompression bomb"): limit the pixels too
MAX_PROFILE_IMAGE_PIXELS = 25_000_000
# Pillow format -> (file extension, content type)
PROFILE_IMAGE_FORMATS = {
    "JPEG": ("jpg", "image/jpeg"),
    "PNG": ("png", "image/png"),
    "WEBP": ("webp", "image/webp"),
}


@dataclass
class ProfileImage:
    """An uploaded profile image that passed validation (read into memory, at most MAX_PROFILE_IMAGE_BYTES)."""

    data: bytes
    format: str  # Pillow format name, a key of PROFILE_IMAGE_FORMATS

    @property
    def extension(self) -> str:
        return PROFILE_IMAGE_FORMATS[self.format][0]

    @property
    def content_type(self) -> str:
        return PROFILE_IMAGE_FORMATS[self.format][1]


async def validate_profile_image(uploaded_image: UploadFile) -> ProfileImage:
    """
    Reads and checks an uploaded profile image before the user is created: size, real format (from the file
    content, not its name or content type) and dimensions. Raises HTTPException 413/415 otherwise.
    """
    data: bytes = await uploaded_image.read(MAX_PROFILE_IMAGE_BYTES + 1)
    if len(data) > MAX_PROFILE_IMAGE_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=f"Profile image must not be larger than {MAX_PROFILE_IMAGE_BYTES // (1024 * 1024)} MB",
        )

    return await run_in_threadpool(_verify_profile_image, data)


def _verify_profile_image(data: bytes) -> ProfileImage:
    try:
        with Image.open(BytesIO(data)) as image:
            image_format: str | None = image.format
            width, height = image.size
            if width * height > MAX_PROFILE_IMAGE_PIXELS:
                raise HTTPException(
                    status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                    detail="Profile image dimensions are too large",
                )
            image.verify()
    except HTTPException:
        raise
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, SyntaxError, ValueError):
        image_format = None

    if image_format not in PROFILE_IMAGE_FORMATS:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="Profile image must be a JPEG, PNG or WebP image",
        )
    return ProfileImage(data=data, format=image_format)


async def get_user_by_email_or_username(db_session: AsyncSession, *, email: str, username: str) -> User | None:
    # case-insensitive like the stored values; the email and the username may belong to two different users
    query = select(User).where(or_(User.email == email.lower(), User.username == username.lower()))
    result = await db_session.execute(query)
    user: User | None = result.scalars().first()
    return user


async def create_user(db_session: AsyncSession, *, user_schema: UserRegisterSchema) -> User:
    hashed_password = await run_in_threadpool(get_hashed_password, user_schema.password)
    new_user = User(
        username=user_schema.username.lower(),
        email=user_schema.email.lower(),
        first_name=user_schema.first_name,
        last_name=user_schema.last_name,
        password=hashed_password,
    )

    db_session.add(new_user)
    await db_session.commit()

    return new_user


class ImageSaver:
    """
    Saves a profile image in a background task after the response. It opens its own database session: the
    request's session is already closed by then (FastAPI ends dependencies with yield before background tasks).
    """

    def __init__(self, session_maker: sessionmaker, *, user: User, cache: aioredis.Redis | None = None):
        self.session_maker: sessionmaker = session_maker
        self.user: User = user
        self.cache = cache

    async def _store_image_url(self, user: User, image_url: str) -> None:
        async with self.session_maker() as db_session:
            await db_session.execute(update(User).where(User.id == user.id).values(user_image=image_url))
            await db_session.commit()
        user.user_image = image_url
        if self.cache is not None:
            try:
                await clear_cache_for_all_users(self.cache)
            except RedisError:
                logger.exception("Could not invalidate the contact cache after saving an avatar")

    async def save_user_image(self, user: User, image: ProfileImage) -> str | None:
        # the file name never contains user input: the user's guid and the extension of the detected format
        filename: str = f"{user.guid}.{image.extension}"

        match settings.ENVIRONMENT:
            case "development":
                image_url = await run_in_threadpool(self._save_image_to_static, image, filename)
            case "production":
                image_url = await run_in_threadpool(self._save_image_to_aws_bucket, image, filename)
            case _:
                logger.error(f"Unsupported environment: {settings.ENVIRONMENT}")
                return None

        if image_url:
            await self._store_image_url(user, image_url)
        return image_url

    def _save_image_to_static(self, image: ProfileImage, filename: str) -> str:
        """
        Saves the resized user image to the static folder 'static/images/profile' (development environment)
        and returns the URL address where the image is saved.
        """
        folder_path = "src/static/images/profile"
        os.makedirs(folder_path, exist_ok=True)

        resized_image: Image = self._resize_image(BytesIO(image.data))
        file_path = f"{folder_path}/{filename}"
        resized_image.save(file_path, resized_image.format)

        return file_path.replace("src/", "/")

    def _save_image_to_aws_bucket(self, image: ProfileImage, filename: str) -> str | None:
        """
        Uploads the resized user image to an AWS S3 bucket (production environment).
        Returns the URL address where the image is saved, or None if upload is not configured.
        """
        # Check if AWS client and bucket information are available
        if (
            (aws_client := settings.get_aws_client_for_image_upload(), aws_bucket := settings.AWS_IMAGES_BUCKET)
            and aws_client
            and aws_bucket
        ):
            resized_image: Image = self._resize_image(BytesIO(image.data))

            # Save the resized image to an in-memory file
            with BytesIO() as in_memory_image_file:
                resized_image.save(in_memory_image_file, format=resized_image.format)
                in_memory_image_file.seek(0)

                # Upload the resized image to AWS S3 bucket
                aws_client.upload_fileobj(
                    in_memory_image_file, aws_bucket, filename, ExtraArgs={"ContentType": image.content_type}
                )

            return f"https://{aws_bucket}.s3.amazonaws.com/{filename}"

        logger.error("AWS client or bucket information is missing when saving %s", filename)
        return None

    def _resize_image(self, file, width=600, height=600) -> Image:
        with Image.open(file) as image:
            resized_image = image.resize((width, height), Image.LANCZOS)
            resized_image.format = image.format
        return resized_image

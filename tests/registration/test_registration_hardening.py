from io import BytesIO

import pytest
from fastapi import status
from httpx import AsyncClient
from PIL import Image
from pytest_mock.plugin import MockerFixture
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models import User
from src.registration.services import MAX_PROFILE_IMAGE_BYTES, ImageSaver, ProfileImage

URL = "/register/"


def registration_data(number: int = 1) -> dict:
    return {
        "email": f"new{number}@example.com",
        "username": f"new_user_{number}",
        "password": "test_password",
        "first_name": "John",
        "last_name": "Doe",
    }


def image_bytes(image_format: str = "PNG", size: tuple[int, int] = (64, 64)) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", size, color=(200, 30, 30)).save(buffer, format=image_format)
    return buffer.getvalue()


async def user_exists(db_session: AsyncSession, email: str) -> bool:
    result = await db_session.execute(select(User).where(User.email == email))
    return result.scalar_one_or_none() is not None


@pytest.mark.parametrize("image_format", ["PNG", "JPEG", "WEBP"])
async def test_register_succeeds_given_supported_image(
    db_session: AsyncSession, async_client: AsyncClient, image_format: str
):
    files = {"uploaded_image": ("photo.img", image_bytes(image_format), "application/octet-stream")}

    response = await async_client.post(URL, data=registration_data(), files=files)

    assert response.status_code == status.HTTP_200_OK
    assert await user_exists(db_session, "new1@example.com")


async def test_register_fails_given_image_larger_than_limit(db_session: AsyncSession, async_client: AsyncClient):
    files = {"uploaded_image": ("big.jpg", b"\xff" * (MAX_PROFILE_IMAGE_BYTES + 1), "image/jpeg")}

    response = await async_client.post(URL, data=registration_data(), files=files)

    assert response.status_code == status.HTTP_413_CONTENT_TOO_LARGE
    assert not await user_exists(db_session, "new1@example.com")


async def test_register_fails_given_file_that_is_not_an_image(db_session: AsyncSession, async_client: AsyncClient):
    files = {"uploaded_image": ("photo.jpg", b"<?php echo 'not an image'; ?>", "image/jpeg")}

    response = await async_client.post(URL, data=registration_data(), files=files)

    assert response.status_code == status.HTTP_415_UNSUPPORTED_MEDIA_TYPE
    assert response.json() == {"detail": "Profile image must be a JPEG, PNG or WebP image"}
    assert not await user_exists(db_session, "new1@example.com")


async def test_register_fails_given_unsupported_image_format(db_session: AsyncSession, async_client: AsyncClient):
    files = {"uploaded_image": ("photo.gif", image_bytes("GIF"), "image/gif")}

    response = await async_client.post(URL, data=registration_data(), files=files)

    assert response.status_code == status.HTTP_415_UNSUPPORTED_MEDIA_TYPE
    assert not await user_exists(db_session, "new1@example.com")


async def test_register_fails_given_decompression_bomb(db_session: AsyncSession, async_client: AsyncClient):
    # a few KB on disk, 100 megapixels once decoded
    bomb = image_bytes("PNG", size=(10_000, 10_000))
    assert len(bomb) < MAX_PROFILE_IMAGE_BYTES
    files = {"uploaded_image": ("photo.png", bomb, "image/png")}

    response = await async_client.post(URL, data=registration_data(), files=files)

    assert response.status_code == status.HTTP_413_CONTENT_TOO_LARGE
    assert not await user_exists(db_session, "new1@example.com")


async def test_register_is_rate_limited(async_client: AsyncClient):
    statuses = [(await async_client.post(URL, data=registration_data(number))).status_code for number in range(6)]

    assert statuses == [status.HTTP_200_OK] * 5 + [status.HTTP_429_TOO_MANY_REQUESTS]


async def test_register_does_not_leak_error_details(async_client: AsyncClient, mocker: MockerFixture):
    mocker.patch(
        "src.registration.router.create_user",
        side_effect=RuntimeError('INSERT INTO chat."user" (password) VALUES ($2b$12$secret-hash)'),
    )

    response = await async_client.post(URL, data=registration_data())

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json() == {"detail": "Could not register the user"}


async def test_saved_image_name_contains_no_user_input(
    db_session: AsyncSession, bob_user: User, tmp_path, monkeypatch, mocker: MockerFixture
):
    monkeypatch.chdir(tmp_path)
    mocker.patch("src.registration.services.settings.ENVIRONMENT", "development")
    bob_user.username = "../../etc/evil"  # a legacy username from before validation

    from tests.conftest import async_session_maker

    cache = mocker.AsyncMock()
    image_url = await ImageSaver(async_session_maker, user=bob_user, cache=cache).save_user_image(
        bob_user, ProfileImage(data=image_bytes("PNG"), format="PNG")
    )

    assert image_url == f"/static/images/profile/{bob_user.guid}.png"
    assert (tmp_path / "src/static/images/profile" / f"{bob_user.guid}.png").is_file()
    assert [path.name for path in (tmp_path / "src/static/images/profile").iterdir()] == [f"{bob_user.guid}.png"]
    # stored with the background task's own session
    await db_session.refresh(bob_user)
    assert bob_user.user_image == image_url
    cache.incr.assert_awaited_once_with("cache-version:all_users")

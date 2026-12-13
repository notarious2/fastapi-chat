import bcrypt
import pytest
from fastapi import status
from httpx import AsyncClient

from src.utils import get_hashed_password, verify_password


@pytest.mark.parametrize("length", [72, 73, 100, 128])
def test_long_passwords_can_be_hashed_and_verified(length: int):
    password = "p" * length

    hashed = get_hashed_password(password)

    assert verify_password(password, hashed)
    assert not verify_password("q" * length, hashed)


def test_hashes_made_by_older_bcrypt_still_verify():
    """bcrypt < 5 silently used the first 72 bytes; such stored hashes must keep matching the full password."""
    password = "long-password-" * 8  # 112 bytes
    legacy_hash = bcrypt.hashpw(password.encode()[:72], bcrypt.gensalt()).decode()

    assert verify_password(password, legacy_hash)


def test_multibyte_passwords_are_truncated_by_bytes():
    password = "пароль" * 10  # 120 bytes in UTF-8

    assert verify_password(password, get_hashed_password(password))


async def test_register_and_log_in_with_a_long_password(async_client: AsyncClient):
    password = "a-long-passphrase-" * 7  # 126 characters
    data = {"email": "long@example.com", "username": "long_password", "password": password}
    data |= {"first_name": "Long", "last_name": "Password"}

    response = await async_client.post("/register/", data=data)
    assert response.status_code == status.HTTP_200_OK

    response = await async_client.post("/login/", data={"username": "long_password", "password": password})
    assert response.status_code == status.HTTP_200_OK

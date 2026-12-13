import httpx
import pytest
from fastapi import status
from httpx import AsyncClient
from pytest_mock.plugin import MockerFixture
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.models import User

URL = "/google-login/"
OUR_CLIENT_ID = "our-app.apps.googleusercontent.com"


def google_profile(**overrides) -> tuple[dict, dict]:
    """(tokeninfo, userinfo) answers of Google for a token issued to our client."""
    token_info = {
        "aud": OUR_CLIENT_ID,
        "azp": OUR_CLIENT_ID,
        "sub": "1234567890",
        "email": "Jane.Doe@Gmail.com",
        "email_verified": "true",
        "scope": "openid email profile",
    }
    user_info = {
        "sub": "1234567890",
        "email": "Jane.Doe@Gmail.com",
        "email_verified": True,
        "given_name": "Jane",
        "family_name": "Doe",
        "picture": "https://example.com/jane.png",
    }
    for key, value in overrides.items():
        target, field = key.split("__")
        (token_info if target == "token" else user_info)[field] = value
    return token_info, user_info


@pytest.fixture
def google(mocker: MockerFixture):
    """Replaces Google's HTTP API; returns a setter for its answers and the list of requests it received."""
    answers = {"token_info": None, "user_info": None, "token_status": 200}
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if "tokeninfo" in str(request.url):
            return httpx.Response(answers["token_status"], json=answers["token_info"] or {})
        return httpx.Response(200, json=answers["user_info"] or {})

    real_async_client = httpx.AsyncClient
    mocker.patch(
        "src.authentication.services.AsyncClient",
        lambda **kwargs: real_async_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    mocker.patch.object(settings, "GOOGLE_CLIENT_ID", OUR_CLIENT_ID)

    def answer(token_info: dict, user_info: dict, token_status: int = 200) -> None:
        answers.update(token_info=token_info, user_info=user_info, token_status=token_status)

    answer.requests = requests
    return answer


async def count_users(db_session: AsyncSession) -> int:
    result = await db_session.execute(select(User))
    return len(result.scalars().all())


async def test_google_login_creates_user_given_token_issued_to_our_client(
    db_session: AsyncSession, async_client: AsyncClient, google
):
    google(*google_profile())

    response = await async_client.post(URL, json={"access_token": "token-for-our-app"})

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["email"] == "jane.doe@gmail.com"
    assert {"access_token", "refresh_token"} <= set(response.cookies.keys())
    result = await db_session.execute(select(User).where(User.email == "jane.doe@gmail.com"))
    assert result.scalar_one().first_name == "Jane"
    # the token is sent in the body/header, never in a URL
    assert all("token-for-our-app" not in str(request.url) for request in google.requests)


async def test_google_login_logs_in_existing_user_given_differently_cased_email(
    db_session: AsyncSession, async_client: AsyncClient, google
):
    google(*google_profile())
    await async_client.post(URL, json={"access_token": "first"})

    response = await async_client.post(URL, json={"access_token": "second"})

    assert response.status_code == status.HTTP_200_OK
    assert await count_users(db_session) == 1


@pytest.mark.parametrize(
    "overrides",
    [
        {"token__aud": "another-app.apps.googleusercontent.com"},  # token replayed from another website
        {"token__email_verified": "false"},
        {"user__email_verified": False},
        {"user__sub": "someone-else"},
        {"user__email": "other@gmail.com"},
    ],
    ids=["other-client", "unverified-token-email", "unverified-profile-email", "other-account", "other-email"],
)
async def test_google_login_rejects_untrusted_tokens(
    db_session: AsyncSession, async_client: AsyncClient, google, overrides: dict
):
    google(*google_profile(**overrides))

    response = await async_client.post(URL, json={"access_token": "suspicious"})

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    assert response.json() == {"detail": "Could not verify Google credentials"}
    assert "access_token" not in response.cookies
    assert await count_users(db_session) == 0


async def test_google_login_rejects_invalid_token(db_session: AsyncSession, async_client: AsyncClient, google):
    google({"error": "invalid_token"}, {}, token_status=400)

    response = await async_client.post(URL, json={"access_token": "expired"})

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    assert await count_users(db_session) == 0


async def test_google_login_is_refused_when_client_id_is_not_configured(
    db_session: AsyncSession, async_client: AsyncClient, google, mocker: MockerFixture
):
    google(*google_profile())
    mocker.patch.object(settings, "GOOGLE_CLIENT_ID", None)

    response = await async_client.post(URL, json={"access_token": "token-for-our-app"})

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert google.requests == []
    assert await count_users(db_session) == 0

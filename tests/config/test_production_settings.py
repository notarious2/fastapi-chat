import secrets

import pytest
from pydantic import ValidationError

from src.config import DEVELOPMENT_SECRETS, ProductionSettings

AWS_SETTINGS = {
    "AWS_ACCESS_KEY_ID": "id",
    "AWS_SECRET_ACCESS_KEY": "key",
    "AWS_REGION_NAME": "region",
    "AWS_IMAGES_BUCKET": "bucket",
}


def strong_secrets() -> dict[str, str]:
    return {name: secrets.token_hex(32) for name in DEVELOPMENT_SECRETS}


def make_settings(**overrides) -> ProductionSettings:
    return ProductionSettings(_env_file=None, **(AWS_SETTINGS | strong_secrets() | overrides))


def test_production_settings_accept_strong_secrets():
    settings = make_settings()
    assert settings.JWT_ACCESS_SECRET_KEY != settings.JWT_REFRESH_SECRET_KEY


@pytest.mark.parametrize("name", list(DEVELOPMENT_SECRETS))
def test_production_settings_require_secrets(monkeypatch, name: str):
    values = AWS_SETTINGS | strong_secrets()
    values.pop(name)
    monkeypatch.delenv(name, raising=False)

    with pytest.raises(ValidationError, match=name):
        ProductionSettings(_env_file=None, **values)


@pytest.mark.parametrize("name", list(DEVELOPMENT_SECRETS))
def test_production_settings_reject_development_secrets(name: str):
    with pytest.raises(ValidationError, match="publicly known"):
        make_settings(**{name: DEVELOPMENT_SECRETS[name]})


def test_production_settings_reject_short_secrets():
    with pytest.raises(ValidationError, match="at least 32 characters"):
        make_settings(JWT_ACCESS_SECRET_KEY="short")


def test_production_settings_reject_identical_jwt_secrets():
    secret = secrets.token_hex(32)
    with pytest.raises(ValidationError, match="must differ"):
        make_settings(JWT_ACCESS_SECRET_KEY=secret, JWT_REFRESH_SECRET_KEY=secret)


def test_unknown_environment_fails_fast(monkeypatch):
    from src.config import get_settings

    monkeypatch.setenv("ENVIRONMENT", "prodution")

    with pytest.raises(ValueError, match="Unknown ENVIRONMENT 'prodution'"):
        get_settings()

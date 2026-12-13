import logging
import os
from uuid import uuid4

import boto3
from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Development-only secrets. They are public (committed to the repository), so production refuses to start with them.
DEVELOPMENT_SECRETS = {
    "JWT_ACCESS_SECRET_KEY": "9d9bc4d77ac3a6fce1869ec8222729d2",
    "JWT_REFRESH_SECRET_KEY": "fdc5635260b464a0b8e12835800c9016",
    "ADMIN_SECRET_KEY": "Hs9LGqARc909ceBUYDw2Fs0QaXOA3Ky4",
}
# previously committed values, rejected in production as well
LEAKED_SECRETS = set(DEVELOPMENT_SECRETS.values()) | {"Hv9LGqARc473ceBUYDw1FR0QaXOA3Ky4"}
MIN_SECRET_LENGTH = 32


class GlobalSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    ENVIRONMENT: str = "development"
    # app settings
    ALLOWED_ORIGINS: str = "http://127.0.0.1:3000,http://localhost:3000"

    # Logging
    LOG_LEVEL: int = logging.DEBUG

    # Sentry: share of requests traced and profiled (1.0 traced every request)
    SENTRY_DSN: str = ""
    SENTRY_TRACES_SAMPLE_RATE: float = 0.1
    SENTRY_PROFILES_SAMPLE_RATE: float = 0.1

    DB_USER: str = "postgres"
    DB_PASSWORD: str = "postgres"
    DB_HOST: str = "chat-postgres"
    DB_PORT: str = "5432"
    DB_NAME: str = "postgres"
    DB_SCHEMA: str = "chat"
    # specify single database url
    DATABASE_URL: str | None = None
    # per worker process: 4 workers * (5 + 5) = 40 connections at most
    DB_POOL_SIZE: int = 5
    DB_MAX_OVERFLOW: int = 5

    # authentication related
    JWT_ACCESS_SECRET_KEY: str = DEVELOPMENT_SECRETS["JWT_ACCESS_SECRET_KEY"]
    JWT_REFRESH_SECRET_KEY: str = DEVELOPMENT_SECRETS["JWT_REFRESH_SECRET_KEY"]
    ENCRYPTION_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    REFRESH_TOKEN_EXPIRE_MINUTES: int = 60 * 24

    # admin
    ADMIN_SECRET_KEY: str = DEVELOPMENT_SECRETS["ADMIN_SECRET_KEY"]

    # redis for caching
    REDIS_CACHE_ENABLED: bool = True
    REDIS_HOST: str = "chat-redis"
    REDIS_PORT: str | int = 6379
    REDIS_PASSWORD: str | None = None
    REDIS_CACHE_EXPIRATION_SECONDS: int = 60 * 30
    REDIS_DB: int = 0

    # websocket
    # user status
    SECONDS_TO_SEND_USER_STATUS: int = 60
    # how often an open websocket checks that its login session has not ended (e.g. logout)
    SECONDS_TO_CHECK_SESSION: int = 30

    # proxies in front of the app that append the client address to X-Forwarded-For (Heroku's router: 1);
    # 0 means the app is reached directly and the header is ignored
    TRUSTED_PROXY_COUNT: int = 0

    # static files
    STATIC_HOST: str = "http://localhost:8001"

    # OAuth client id of the frontend's "Sign in with Google" (the frontend's VITE_GOOGLE_CLIENT_ID).
    # Google sign-in is refused while it is not set: tokens are only accepted if issued to this client.
    GOOGLE_CLIENT_ID: str | None = None


class TestSettings(GlobalSettings):
    # test clients identify themselves with X-Forwarded-For (one entry each)
    TRUSTED_PROXY_COUNT: int = 1
    # unique per test process: parallel (xdist) workers must never share a schema, since each drops its own
    DB_SCHEMA: str = f"test_{uuid4().hex[:16]}"


class DevelopmentSettings(GlobalSettings):
    pass


class ProductionSettings(GlobalSettings):
    AWS_ACCESS_KEY_ID: str
    AWS_SECRET_ACCESS_KEY: str
    AWS_REGION_NAME: str
    AWS_IMAGES_BUCKET: str

    # secrets have no defaults in production: they must be provided by the environment
    JWT_ACCESS_SECRET_KEY: str
    JWT_REFRESH_SECRET_KEY: str
    ADMIN_SECRET_KEY: str

    LOG_LEVEL: int = logging.INFO

    # Heroku's router
    TRUSTED_PROXY_COUNT: int = 1

    @model_validator(mode="after")
    def reject_insecure_secrets(self) -> "ProductionSettings":
        for name in DEVELOPMENT_SECRETS:
            value: str = getattr(self, name)
            if value in LEAKED_SECRETS:
                raise ValueError(f"{name} uses a publicly known development value; set a new random secret")
            if len(value) < MIN_SECRET_LENGTH:
                raise ValueError(f"{name} must be at least {MIN_SECRET_LENGTH} characters long")
        if self.JWT_ACCESS_SECRET_KEY == self.JWT_REFRESH_SECRET_KEY:
            raise ValueError("JWT_ACCESS_SECRET_KEY and JWT_REFRESH_SECRET_KEY must differ")
        return self

    @staticmethod
    def get_aws_client_for_image_upload():
        if all(
            (
                aws_access_key_id := os.environ.get("AWS_ACCESS_KEY_ID"),
                aws_secret_access_key := os.environ.get("AWS_SECRET_ACCESS_KEY"),
                region_name := os.environ.get("AWS_REGION_NAME", ""),
            )
        ):
            aws_session = boto3.Session(
                aws_access_key_id=aws_access_key_id,
                aws_secret_access_key=aws_secret_access_key,
                region_name=region_name,
            )
            s3_resource = aws_session.resource("s3")

            return s3_resource.meta.client
        else:
            return None


def get_settings():
    env = os.environ.get("ENVIRONMENT", "development")
    if env == "test":
        return TestSettings()
    elif env == "development":
        return DevelopmentSettings()
    elif env == "production":
        return ProductionSettings()

    # a typo must not silently run with development defaults (DEBUG logging, development secrets)
    raise ValueError(f"Unknown ENVIRONMENT {env!r}: use development, test or production")


settings = get_settings()


LOGGING_CONFIG: dict = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "standard": {"format": "%(asctime)s [%(levelname)s] %(name)s: %(message)s"},
    },
    "handlers": {
        "default": {
            "level": settings.LOG_LEVEL,
            "formatter": "standard",
            "class": "logging.StreamHandler",
            "stream": "ext://sys.stdout",  # Default is stderr
        },
    },
    "loggers": {
        "": {"handlers": ["default"], "level": settings.LOG_LEVEL, "propagate": False},
        # python-multipart logs every parsed part at DEBUG
        "multipart": {"handlers": ["default"], "level": logging.INFO, "propagate": False},
        "uvicorn": {
            "handlers": ["default"],
            "level": logging.ERROR,
            "propagate": False,
        },
    },
}

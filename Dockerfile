FROM python:3.11.6-slim

RUN apt-get update && apt-get -y upgrade

ENV \
    PYTHONFAULTHANDLER=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONHASHSEED=random \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_DEFAULT_TIMEOUT=100

ENV \
    POETRY_HOME="/opt/poetry" \
    POETRY_NO_INTERACTION=1 \
    POETRY_VERSION=1.8.3

EXPOSE 8001

WORKDIR /opt/chat

COPY poetry.lock pyproject.toml ./
RUN pip install "poetry==$POETRY_VERSION"
RUN poetry export --with test,lint --output requirements.txt
RUN pip install --no-deps -r requirements.txt

COPY . .

# run as an unprivileged user (the app does not need root)
RUN useradd --create-home --uid 1000 chat && chown -R chat:chat /opt/chat
USER chat
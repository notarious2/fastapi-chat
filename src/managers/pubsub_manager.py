import redis.asyncio as aioredis

from src.database import redis_pool


class RedisPubSubManager:
    """
    A single Redis Pub/Sub connection per process (worker): every channel this process listens to is
    subscribed on it and read by one reader task, so there is no connection or reader per chat.
    """

    def __init__(self):
        self.redis_connection: aioredis.Redis | None = None
        self.pubsub: aioredis.client.PubSub | None = None

    def _ensure_connection(self) -> None:
        if self.redis_connection is None:
            self.redis_connection = aioredis.Redis(connection_pool=redis_pool)
            self.pubsub = self.redis_connection.pubsub()

    async def subscribe(self, channel: str) -> None:
        self._ensure_connection()
        await self.pubsub.subscribe(channel)

    async def unsubscribe(self, channel: str) -> None:
        if self.pubsub is not None:
            await self.pubsub.unsubscribe(channel)

    async def publish(self, channel: str, message: str) -> None:
        self._ensure_connection()
        await self.redis_connection.publish(channel, message)

    async def get_message(self) -> dict | None:
        # timeout=None blocks until a message arrives (the default of 0 would poll in a busy loop)
        return await self.pubsub.get_message(ignore_subscribe_messages=True, timeout=None)

    async def close(self) -> None:
        if self.pubsub is not None:
            await self.pubsub.reset()
        self.pubsub = None
        self.redis_connection = None

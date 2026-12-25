import asyncio

import redis.asyncio as redis

from app.core.config import settings
from app.services.redis_service import RedisService


def test_commands_past_the_connection_cap_queue_instead_of_failing():
    """A plain pool raises at the cap, and get() reports that as a missing key."""
    pool = asyncio.run(RedisService().get_client()).connection_pool

    assert isinstance(pool, redis.BlockingConnectionPool)
    assert pool.max_connections == settings.REDIS_MAX_CONNECTIONS

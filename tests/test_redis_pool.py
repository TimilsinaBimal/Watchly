import asyncio

import redis.asyncio as redis

from app.core.config import settings
from app.services.redis_service import RedisService


def test_commands_past_the_connection_cap_queue_instead_of_failing():
    """A plain pool raises at the cap, and get() reports that as a missing key."""
    pool = asyncio.run(RedisService().get_client()).connection_pool

    assert isinstance(pool, redis.BlockingConnectionPool)
    assert pool.max_connections == settings.REDIS_MAX_CONNECTIONS


def test_a_failed_command_does_not_log_the_token_in_its_key(monkeypatch):
    from loguru import logger

    service = RedisService()

    async def no_client():
        raise redis.ConnectionError("connection refused")

    monkeypatch.setattr(service, "get_client", no_client)
    lines = []
    sink = logger.add(lines.append)
    try:
        assert asyncio.run(service.get("watchly:catalog:SECRET-TOKEN-123:movie:watchly.rec")) is None
        assert asyncio.run(service.delete_by_pattern("watchly:catalog:SECRET-TOKEN-123:*")) == 0
    finally:
        logger.remove(sink)

    assert len(lines) == 2 and all("'watchly:catalog'" in line for line in lines)
    assert not any("SECRET-TOKEN-123" in line for line in lines)

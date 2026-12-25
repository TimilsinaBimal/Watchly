import asyncio

from app.services import token_store as token_store_module
from app.services.token_store import token_store


class FakeRedis:
    def __init__(self, users: int):
        self.data: dict[str, str] = {f"{token_store.KEY_PREFIX}{n}": "{}" for n in range(users)}
        self.scans = 0

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value, ttl=None):
        self.data[key] = str(value)
        return True

    async def set_nx(self, key, value, ttl=None):
        if key in self.data:
            return False
        self.data[key] = str(value)
        return True

    async def get_client(self):
        return self

    async def scan_iter(self, match, count):
        self.scans += 1
        for key in list(self.data):
            if key.startswith(match.rstrip("*")):
                yield key


def test_the_keyspace_is_scanned_once_per_window(monkeypatch):
    fake = FakeRedis(users=3)
    monkeypatch.setattr(token_store_module, "redis_service", fake)

    async def three_page_views():
        return [await token_store.count_users() for _ in range(3)]

    assert asyncio.run(three_page_views()) == [3, 3, 3]
    assert fake.scans == 1

    # The window ends when the marker expires; the stored count is neither a user nor lost.
    del fake.data[token_store_module.USER_COUNT_FRESH_KEY]
    fake.data[f"{token_store.KEY_PREFIX}new"] = "{}"

    assert asyncio.run(token_store.count_users()) == 4
    assert fake.scans == 2

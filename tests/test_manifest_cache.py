import asyncio

import pytest

from app.core.settings import UserSettings
from app.models.library import LibraryCollection
from app.services import manifest as manifest_module
from app.services import user_cache as user_cache_module
from app.services.manifest import manifest_service
from app.services.user_cache import user_cache

TOKEN = "tok_manifest"


class FakeRedis:
    def __init__(self):
        self.data: dict[str, str] = {}

    async def get(self, key: str):
        return self.data.get(key)

    async def set(self, key: str, value, ttl=None):
        self.data[key] = value
        return True

    async def delete(self, key: str):
        self.data.pop(key, None)

    async def expire(self, key: str, ttl: int):
        return True

    async def delete_by_pattern(self, pattern: str):
        return 0


@pytest.fixture
def fake_redis(monkeypatch):
    fake = FakeRedis()
    for name in ("get", "set", "delete", "expire", "delete_by_pattern"):
        monkeypatch.setattr(f"app.services.user_cache.redis_service.{name}", getattr(fake, name))
    return fake


@pytest.fixture
def count_builds(monkeypatch):
    """Stub the expensive assembly, counting how often it actually runs."""
    builds: list[str] = []

    class FakeContext:
        auth_key = None
        library = LibraryCollection(source="trakt")
        user_settings = UserSettings(catalogs=[], watch_history_source="trakt", language="en-US")

        async def close(self):
            pass

    async def fake_load(token, require_auth=False):
        builds.append(token)
        return FakeContext()

    class FakeDynamicCatalogs:
        def __init__(self, **kwargs):
            pass

        async def get_dynamic_catalogs(self, library, user_settings, token=None):
            return [{"id": "watchly.theme.action", "name": "Action", "type": "movie"}]

    monkeypatch.setattr(manifest_module, "load_user_context", fake_load)
    monkeypatch.setattr(manifest_module, "DynamicCatalogService", FakeDynamicCatalogs)
    return builds


def test_second_request_is_served_from_cache(fake_redis, count_builds):
    first = asyncio.run(manifest_service.get_manifest_for_token(TOKEN))
    second = asyncio.run(manifest_service.get_manifest_for_token(TOKEN))

    assert len(count_builds) == 1
    assert first == second
    assert any("manifest" in key for key in fake_redis.data)


def test_force_rebuild_bypasses_the_cache(fake_redis, count_builds):
    """The catalog updater relies on this: its job is producing a fresh catalog
    list, so reading its own cache would make it a silent no-op."""
    asyncio.run(manifest_service.get_manifest_for_token(TOKEN))
    asyncio.run(manifest_service.get_manifest_for_token(TOKEN, force_rebuild=True))

    assert len(count_builds) == 2


def test_invalidation_forces_the_next_request_to_rebuild(fake_redis, count_builds):
    asyncio.run(manifest_service.get_manifest_for_token(TOKEN))
    asyncio.run(user_cache.invalidate_manifest(TOKEN))
    asyncio.run(manifest_service.get_manifest_for_token(TOKEN))

    assert len(count_builds) == 2


def test_cache_key_is_scoped_to_the_addon_version(fake_redis):
    """The manifest embeds the addon version, so a deploy must not keep serving a
    manifest that advertises the previous one."""
    key = user_cache._manifest_key(TOKEN)

    assert user_cache_module.__version__ in key
    assert TOKEN in key


def test_saving_settings_invalidates_the_manifest(fake_redis, count_builds, monkeypatch):
    """A config change alters the catalog list, so the cached manifest must not
    survive the write that stores the new settings."""
    from app.services.token_store import token_store

    monkeypatch.setattr("app.services.token_store.redis_service.set", fake_redis.set)
    monkeypatch.setattr("app.services.token_store.redis_service.get", fake_redis.get)
    monkeypatch.setattr("app.services.token_store.redis_service.delete", fake_redis.delete)
    monkeypatch.setattr("app.services.token_store.settings.TOKEN_SALT", "unit-test-salt")
    token_store._get_user_data_cached.cache_clear()

    asyncio.run(manifest_service.get_manifest_for_token(TOKEN))
    assert asyncio.run(user_cache.get_manifest(TOKEN)) is not None

    asyncio.run(token_store.store_user_data(TOKEN, {"settings": {"language": "de-DE"}}))

    assert asyncio.run(user_cache.get_manifest(TOKEN)) is None


def test_dashboard_refresh_invalidates_the_manifest(fake_redis, count_builds):
    """invalidate_all_user_data is what the dashboard Refresh button drops through;
    without the manifest it would rebuild every row and still serve the old list."""
    asyncio.run(manifest_service.get_manifest_for_token(TOKEN))
    assert asyncio.run(user_cache.get_manifest(TOKEN)) is not None

    asyncio.run(user_cache.invalidate_all_user_data(TOKEN))

    assert asyncio.run(user_cache.get_manifest(TOKEN)) is None


def test_a_manifest_whose_rows_failed_to_build_is_not_cached(fake_redis, count_builds, monkeypatch):
    """Cached, it would hide the user's rows for a day over one failed request."""

    async def rows_fail(self, library, user_settings, token=None):
        raise RuntimeError("row generation failed")

    monkeypatch.setattr(manifest_module.DynamicCatalogService, "get_dynamic_catalogs", rows_fail)

    asyncio.run(manifest_service.get_manifest_for_token(TOKEN))
    asyncio.run(manifest_service.get_manifest_for_token(TOKEN))

    assert len(count_builds) == 2
    assert not any("manifest" in key for key in fake_redis.data)


def test_a_manifest_with_an_untranslated_name_is_cached_briefly(fake_redis, count_builds, monkeypatch):
    """Long enough that a translator outage isn't a rebuild per request, each one
    picking new rows; short enough that English names don't stand for a day."""
    from app.services.translation import TranslationService

    async def google_is_down(self, text, target_lang):
        raise ConnectionError("translate unreachable")

    ttls = []
    real_set = fake_redis.set

    async def record_ttl(key, value, ttl=None):
        ttls.append(ttl)
        return await real_set(key, value, ttl)

    monkeypatch.setattr(TranslationService, "translate", google_is_down)
    monkeypatch.setattr("app.services.user_cache.redis_service.set", record_ttl)

    manifest = asyncio.run(manifest_service.get_manifest_for_token(TOKEN))

    assert any(c["name"] == "Action" for c in manifest["catalogs"])
    assert ttls == [600]

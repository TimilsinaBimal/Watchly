import asyncio

import pytest
from fastapi import HTTPException

from app.core.settings import get_default_settings
from app.models.library import LibraryCollection, StremioLibraryItem
from app.services import context as context_module
from app.services.context import load_user_context
from app.services.token_store import token_store
from app.services.user_cache import user_cache

TOKEN = "tok_ctx"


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


def library(source: str, imdb_id: str) -> LibraryCollection:
    item = StremioLibraryItem(_id=imdb_id, type="movie", name=imdb_id, temp=False, removed=False)
    return LibraryCollection(watched=[item], source=source)


@pytest.fixture
def trakt_user(monkeypatch):
    """A stored Trakt-source account over a fake Redis; returns the list of library fetches."""
    fake = FakeRedis()
    for name in ("get", "set", "delete", "expire", "delete_by_pattern"):
        monkeypatch.setattr(f"app.services.user_cache.redis_service.{name}", getattr(fake, name))
    monkeypatch.setattr("app.services.token_store.settings.TOKEN_SALT", "unit-test-salt")
    token_store._get_user_data_cached.cache_clear()
    fetches: list[str] = []

    async def no_stremio_session(bundle, credentials, token):
        return None

    async def fetch(source, user_settings, token, bundle, auth_key):
        fetches.append(source)
        return library(source, "tt0000002")

    monkeypatch.setattr(context_module.auth_service, "resolve_auth_key_with_bundle", no_stremio_session)
    monkeypatch.setattr(context_module, "fetch_library_for_source", fetch)

    settings = get_default_settings()
    settings.watch_history_source = "trakt"
    asyncio.run(token_store.store_user_data(TOKEN, {"settings": settings.model_dump()}))
    return fetches


def watched_ids(token: str = TOKEN) -> list[str]:
    async def load():
        ctx = await load_user_context(token)
        await ctx.close()
        return [item.id for item in ctx.library.watched]

    return asyncio.run(load())


def test_a_cached_library_is_served_without_fetching(trakt_user):
    asyncio.run(user_cache.set_library_items(TOKEN, library("trakt", "tt0000001")))

    assert watched_ids() == ["tt0000001"]
    assert trakt_user == []


def test_a_missing_library_is_fetched_once_and_cached(trakt_user):
    assert watched_ids() == ["tt0000002"]
    assert watched_ids() == ["tt0000002"]
    assert trakt_user == ["trakt"]


def test_a_library_cached_from_another_source_is_replaced(trakt_user):
    """Otherwise switching the history source would keep serving the old library."""
    asyncio.run(user_cache.set_library_items(TOKEN, library("stremio", "tt0000001")))

    assert watched_ids() == ["tt0000002"]
    assert trakt_user == ["trakt"]


def test_an_unknown_token_is_a_401(trakt_user):
    with pytest.raises(HTTPException) as raised:
        watched_ids("tok_nobody")

    assert raised.value.status_code == 401


def test_external_history_uses_the_account_tmdb_key(monkeypatch):
    """The account key must reach the profile service; the server key is not always set."""
    user_settings = get_default_settings()
    user_settings.watch_history_source = "scrob"
    user_settings.tmdb_api_key = "account-tmdb-key"

    keys: list[str | None] = []

    class FakeProfileService:
        def __init__(self, *, tmdb_api_key=None):
            keys.append(tmdb_api_key)

        async def fetch_external_library(self, source, user_settings, token):
            return library(source, "tt0000002")

    monkeypatch.setattr("app.services.profile.service.ProfileService", FakeProfileService)

    result = asyncio.run(context_module.fetch_library_for_source("scrob", user_settings, TOKEN, None, None))

    assert result is not None
    assert keys == ["account-tmdb-key"]

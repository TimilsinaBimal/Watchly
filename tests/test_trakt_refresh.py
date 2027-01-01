import asyncio
import json
import time

import httpx
import pytest

from app.core.settings import get_default_settings
from app.models.history import WatchHistory
from app.services.profile.service import ProfileService
from app.services.token_store import token_store

TOKEN = "tok_trakt_refresh"
DAY = 86400


class FakeRedis:
    def __init__(self):
        self.data: dict[str, str] = {}

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value, ttl=None):
        self.data[key] = value
        return True

    async def set_nx(self, key, value, ttl=None):
        if key in self.data:
            return False
        self.data[key] = str(value)
        return True

    async def exists(self, key):
        return key in self.data

    async def delete(self, key):
        self.data.pop(key, None)


class FakeTrakt:
    """One session: each refresh token works once and issues the next pair, as Trakt does."""

    def __init__(self, refresh_status: int | None = None):
        self.generation = 0
        self.refresh_status = refresh_status
        self.refresh_calls: list[str] = []

    async def refresh_token(self, refresh_token, redirect_uri):
        self.refresh_calls.append(refresh_token)
        request = httpx.Request("POST", "https://auth.trakt.tv/oauth/token")
        if self.refresh_status:
            raise httpx.HTTPStatusError(
                "failed", request=request, response=httpx.Response(self.refresh_status, request=request)
            )
        if refresh_token != f"rt-{self.generation}":
            body = {"error": "invalid_grant", "error_description": "session not found"}
            raise httpx.HTTPStatusError(
                "rejected", request=request, response=httpx.Response(400, json=body, request=request)
            )
        self.generation += 1
        return {
            "access_token": f"at-{self.generation}",
            "refresh_token": f"rt-{self.generation}",
            "expires_in": 7 * DAY,
            "created_at": int(time.time()),
        }

    async def get_history(self, access_token):
        if access_token != f"at-{self.generation}":
            request = httpx.Request("GET", "https://api.trakt.tv/users/me/watched/movies")
            raise httpx.HTTPStatusError("rejected", request=request, response=httpx.Response(401, request=request))
        return WatchHistory(items=[], source="trakt")


@pytest.fixture
def account(monkeypatch):
    fake = FakeRedis()
    for name in ("get", "set", "delete"):
        monkeypatch.setattr(f"app.services.token_store.redis_service.{name}", getattr(fake, name))
    for name in ("set_nx", "exists", "delete"):
        monkeypatch.setattr(f"app.services.profile.service.redis_service.{name}", getattr(fake, name))
    monkeypatch.setattr("app.services.token_store.settings.TOKEN_SALT", "unit-test-salt")

    async def noop(token):
        return None

    monkeypatch.setattr("app.services.token_store.user_cache.invalidate_all_user_data", noop)
    token_store._get_user_data_cached.cache_clear()

    def store(refresh_token: str, expires_in: float):
        settings = get_default_settings()
        settings.watch_history_source = "trakt"
        settings.trakt_access_token = "at-0"
        settings.trakt_refresh_token = refresh_token
        settings.trakt_token_expires_at = int(time.time() + expires_in)
        fake.data[f"watchly:token:{TOKEN}"] = json.dumps({"settings": settings.model_dump(), "last_updated": "x"})
        return settings

    return store


def use(monkeypatch, trakt: FakeTrakt) -> FakeTrakt:
    monkeypatch.setattr("app.services.profile.service.trakt_service", trakt)
    return trakt


def stored_settings() -> dict:
    token_store._get_user_data_cached.cache_clear()
    return asyncio.run(token_store.get_user_data(TOKEN))["settings"]


def fetch(settings, times: int = 1):
    async def run():
        service = ProfileService()
        return await asyncio.gather(
            *(service.fetch_external_watch_history("trakt", settings.model_copy(), TOKEN) for _ in range(times))
        )

    return asyncio.run(run())


def test_a_week_long_token_is_not_refreshed_while_days_remain(monkeypatch, account):
    """Trakt access tokens last 7 days, so a 7-day refresh window meant a refresh on every fetch."""
    settings = account("rt-0", expires_in=5 * DAY)
    trakt = use(monkeypatch, FakeTrakt())

    [(history, _, revoked)] = fetch(settings)

    assert history is not None and not revoked
    assert trakt.refresh_calls == []


def test_concurrent_fetches_spend_the_refresh_token_once(monkeypatch, account):
    settings = account("rt-0", expires_in=3600)
    trakt = use(monkeypatch, FakeTrakt())

    results = fetch(settings, times=3)

    assert trakt.refresh_calls == ["rt-0"]
    assert all(history is not None and not revoked for history, _, revoked in results)
    stored = stored_settings()
    assert (stored["trakt_access_token"], stored["trakt_refresh_token"]) == ("at-1", "rt-1")


def test_a_worker_with_a_stale_record_uses_the_pair_another_worker_stored(monkeypatch, account):
    stale = account("rt-0", expires_in=3600)
    trakt = use(monkeypatch, FakeTrakt())
    fetch(stale)
    asyncio.run(token_store.get_user_data(TOKEN))

    [(history, _, revoked)] = fetch(stale)

    assert history is not None and not revoked
    assert trakt.refresh_calls == ["rt-0"]


def test_a_dead_session_disconnects_trakt(monkeypatch, account):
    settings = account("rt-from-before-the-migration", expires_in=3600)
    use(monkeypatch, FakeTrakt())

    fetch(settings)

    stored = stored_settings()
    assert stored["trakt_access_token"] is None and stored["trakt_refresh_token"] is None


def test_a_refresh_that_fails_for_another_reason_keeps_the_session(monkeypatch, account):
    settings = account("rt-0", expires_in=3600)
    use(monkeypatch, FakeTrakt(refresh_status=503))

    fetch(settings)

    assert stored_settings()["trakt_refresh_token"] == "rt-0"

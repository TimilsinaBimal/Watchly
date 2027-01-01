import asyncio
import json
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from starlette.testclient import TestClient

import app.services.token_store as token_store_module
from app.api.endpoints.oauth import _pkce_challenge
from app.core.app import app
from app.core.settings import get_default_settings
from app.models.history import WatchHistory
from app.services.profile.service import ProfileService
from app.services.simkl import simkl_service
from app.services.token_store import token_store

TOKEN = "tok_simkl_oauth2"
FAR_FUTURE = 4_000_000_000


@pytest.fixture
def simkl_app(monkeypatch):
    for name, value in (("SIMKL_CLIENT_ID", "cid"), ("SIMKL_CLIENT_SECRET", "sec"), ("HOST_NAME", "https://w.test")):
        monkeypatch.setattr(f"app.api.endpoints.oauth.settings.{name}", value)
    return TestClient(app, follow_redirects=False)


def test_a_legacy_app_is_sent_to_the_legacy_authorize_url(monkeypatch, simkl_app):
    monkeypatch.setattr("app.api.endpoints.oauth.settings.SIMKL_OAUTH_VERSION", 1)

    target = urlparse(simkl_app.get("/auth/simkl").headers["location"])

    assert target.path == "/oauth/authorize"
    assert "code_challenge" not in parse_qs(target.query)


def test_an_oauth2_app_is_sent_to_the_oauth2_url_with_a_pkce_challenge(monkeypatch, simkl_app):
    monkeypatch.setattr("app.api.endpoints.oauth.settings.SIMKL_OAUTH_VERSION", 2)

    response = simkl_app.get("/auth/simkl")

    target = urlparse(response.headers["location"])
    query = parse_qs(target.query)
    assert (target.netloc, target.path) == ("simkl.com", "/oauth2/authorize")
    assert query["code_challenge_method"] == ["S256"]
    assert query["code_challenge"] == [_pkce_challenge(response.cookies["watchly_oauth_state_simkl_verifier"])]
    assert query["state"] == [response.cookies["watchly_oauth_state_simkl"]]


def test_the_oauth2_callback_exchanges_with_the_verifier_and_hands_back_the_refresh_token(monkeypatch, simkl_app):
    monkeypatch.setattr("app.api.endpoints.oauth.settings.SIMKL_OAUTH_VERSION", 2)
    requests: list[tuple[str, dict]] = []

    async def post(url, json=None, **kwargs):
        requests.append((url, json))
        return {"access_token": "simkl_at_new", "refresh_token": "simkl_rt_1", "expires_in": 604800}

    async def get(url, headers=None, **kwargs):
        return {"user": {"name": "someone"}}

    monkeypatch.setattr(simkl_service.client, "post", post)
    monkeypatch.setattr(simkl_service.client, "get", get)
    cookies = {"watchly_oauth_state_simkl": "st", "watchly_oauth_state_simkl_verifier": "ver"}
    simkl_app.cookies.update(cookies)

    page = simkl_app.get("/auth/simkl/callback", params={"code": "c", "state": "st"}).text

    url, body = requests[0]
    assert url == "/oauth2/token" and body["code_verifier"] == "ver"
    assert '"refresh_token": "simkl_rt_1"' in page and '"access_token": "simkl_at_new"' in page


def test_a_legacy_exchange_keeps_the_legacy_token_endpoint(monkeypatch):
    requests: list[tuple[str, dict]] = []

    async def post(url, json=None, **kwargs):
        requests.append((url, json))
        return {}

    monkeypatch.setattr(simkl_service.client, "post", post)

    asyncio.run(simkl_service.exchange_code("c", "https://w.test/cb", "cid", "sec"))

    url, body = requests[0]
    assert url == "/oauth/token" and "code_verifier" not in body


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


class FakeSimkl:
    """One grant: a refresh issues the next access token and revokes the one before, as Simkl does."""

    def __init__(self, refresh_error: httpx.Response | None = None):
        self.live_token = "at-0"
        self.refreshes = 0
        self.refresh_error = refresh_error

    async def refresh_token(self, refresh_token, client_id, client_secret):
        request = httpx.Request("POST", "https://api.simkl.com/oauth2/token")
        if self.refresh_error or refresh_token != "rt-1":
            response = self.refresh_error or httpx.Response(400, json={"error": "invalid_grant"})
            response.request = request
            raise httpx.HTTPStatusError("rejected", request=request, response=response)
        self.refreshes += 1
        self.live_token = f"at-{self.refreshes}"
        return {"access_token": self.live_token, "refresh_token": "rt-1", "expires_in": 604800}

    async def get_history(self, access_token, client_id):
        if access_token != self.live_token:
            request = httpx.Request("GET", "https://api.simkl.com/sync/all-items/movies")
            raise httpx.HTTPStatusError("rejected", request=request, response=httpx.Response(401, request=request))
        return WatchHistory(items=[], source="simkl")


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

    def store(**simkl_fields):
        settings = get_default_settings()
        settings.watch_history_source = "simkl"
        for field, value in simkl_fields.items():
            setattr(settings, field, value)
        fake.data[f"watchly:token:{TOKEN}"] = json.dumps({"settings": settings.model_dump(), "last_updated": "x"})
        return settings

    return store


def use(monkeypatch, simkl: FakeSimkl) -> FakeSimkl:
    monkeypatch.setattr("app.services.profile.service.simkl_service", simkl)
    return simkl


def stored_settings() -> dict:
    token_store._get_user_data_cached.cache_clear()
    return asyncio.run(token_store.get_user_data(TOKEN))["settings"]


def fetch(settings, times: int = 1):
    async def run():
        service = ProfileService()
        return await asyncio.gather(*(service._fetch_simkl_history(TOKEN, settings.model_copy()) for _ in range(times)))

    return asyncio.run(run())


def test_concurrent_fetches_with_an_expiring_token_refresh_once(monkeypatch, account):
    settings = account(simkl_access_token="at-0", simkl_refresh_token="rt-1", simkl_token_expires_at=1)
    simkl = use(monkeypatch, FakeSimkl())

    results = fetch(settings, times=3)

    assert simkl.refreshes == 1
    assert all(history is not None and not revoked for history, revoked in results)
    stored = stored_settings()
    assert stored["simkl_access_token"] == "at-1" and stored["simkl_token_expires_at"] > 1


def test_a_rejected_token_is_refreshed_and_the_fetch_retried(monkeypatch, account):
    settings = account(simkl_access_token="stale", simkl_refresh_token="rt-1", simkl_token_expires_at=FAR_FUTURE)
    simkl = use(monkeypatch, FakeSimkl())

    [(history, revoked)] = fetch(settings)

    assert history is not None and not revoked and simkl.refreshes == 1


def test_a_token_revoked_by_another_workers_refresh_keeps_the_account(monkeypatch, account):
    settings = account(simkl_access_token="at-0", simkl_refresh_token="rt-1", simkl_token_expires_at=1)
    simkl = use(monkeypatch, FakeSimkl())
    issue = simkl.refresh_token

    async def refresh_then_lose_the_race(*args):
        data = await issue(*args)
        simkl.live_token = "issued-to-the-other-worker"
        return data

    simkl.refresh_token = refresh_then_lose_the_race

    assert fetch(settings) == [(None, False)]
    assert stored_settings()["simkl_refresh_token"] == "rt-1"


def test_an_expired_grant_clears_the_account(monkeypatch, account):
    settings = account(simkl_access_token="at-0", simkl_refresh_token="rt-gone", simkl_token_expires_at=1)
    use(monkeypatch, FakeSimkl())

    assert fetch(settings) == [(None, True)]


@pytest.mark.parametrize("response", [httpx.Response(401, json={"error": "invalid_client"}), httpx.Response(503)])
def test_a_refresh_that_fails_for_another_reason_keeps_the_tokens(monkeypatch, account, response):
    settings = account(simkl_access_token="at-0", simkl_refresh_token="rt-1", simkl_token_expires_at=1)
    use(monkeypatch, FakeSimkl(refresh_error=response))

    assert fetch(settings) == [(None, False)]
    assert stored_settings()["simkl_refresh_token"] == "rt-1"


def test_a_legacy_token_is_never_refreshed_and_a_rejection_clears_it(monkeypatch, account):
    settings = account(simkl_access_token="at-0")
    simkl = use(monkeypatch, FakeSimkl())
    assert fetch(settings) == [(WatchHistory(items=[], source="simkl"), False)]

    simkl.live_token = "something-else"
    assert fetch(settings) == [(None, True)]
    assert simkl.refreshes == 0


def test_refreshed_tokens_are_encrypted_at_rest(monkeypatch, account):
    settings = account(simkl_access_token="at-0", simkl_refresh_token="rt-1", simkl_token_expires_at=1)
    use(monkeypatch, FakeSimkl())
    fetch(settings)

    blob = asyncio.run(token_store_module.redis_service.get(f"watchly:token:{TOKEN}"))

    assert "simkl_refresh_token" in blob
    assert '"rt-1"' not in blob and '"at-1"' not in blob

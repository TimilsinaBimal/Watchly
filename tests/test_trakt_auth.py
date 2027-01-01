import asyncio
from urllib.parse import urlparse

import httpx
import pytest
from starlette.testclient import TestClient

from app.core.app import app
from app.services.trakt import TraktService


def test_sign_in_goes_to_trakts_auth_host(monkeypatch):
    monkeypatch.setattr("app.api.endpoints.oauth.settings.TRAKT_CLIENT_ID", "cid")

    response = TestClient(app, follow_redirects=False).get("/auth/trakt")

    target = urlparse(response.headers["location"])
    assert (target.netloc, target.path) == ("auth.trakt.tv", "/oauth/authorize")


@pytest.mark.parametrize(
    "call",
    [
        lambda s: s.exchange_code("code", "https://example.test/cb", "verifier"),
        lambda s: s.refresh_token("refresh", "https://example.test/cb"),
    ],
)
def test_token_requests_go_to_the_auth_host_and_name_the_client(call):
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={})

    service = TraktService()
    service.client.transport = httpx.MockTransport(answer)

    async def run():
        try:
            await call(service)
            await service.get_user_info("access")
        finally:
            await service.close()

    asyncio.run(run())

    token_request, api_request = seen
    assert str(token_request.url) == "https://auth.trakt.tv/oauth/token"
    assert api_request.url.host == "api.trakt.tv"
    assert all(request.headers["user-agent"].startswith("Watchly/") for request in seen)

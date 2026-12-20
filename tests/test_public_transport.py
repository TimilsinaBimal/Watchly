import asyncio

import httpx
import pytest
from pydantic import ValidationError

from app.api.models.tokens import TokenRequest
from app.core import public_transport
from app.core.base_client import BaseClient
from app.core.public_transport import BlockedAddressError, PublicAddressTransport
from app.services import scrob as scrob_module
from app.services.scrob import ScrobService

PUBLIC = "93.184.216.34"


@pytest.fixture
def sent(monkeypatch):
    """What reached the socket layer: the real connect is replaced, the guard is not."""
    requests: list[httpx.Request] = []

    async def connect(self, request):
        requests.append(request)
        return httpx.Response(200, json={}, request=request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", connect)
    return requests


def resolves_to(monkeypatch, *answers: list[str]):
    """Each call to the resolver returns the next answer; the last one repeats."""
    remaining = list(answers)

    async def resolve(host):
        return remaining.pop(0) if len(remaining) > 1 else remaining[0]

    monkeypatch.setattr(public_transport, "resolve_host", resolve)


def get(url: str) -> httpx.Response:
    async def run():
        async with httpx.AsyncClient(transport=PublicAddressTransport()) as client:
            return await client.get(url, headers={"X-Api-Key": "k"})

    return asyncio.run(run())


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8000/",
        "http://localhost/",
        "http://[::1]/",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/",
        "http://192.168.1.10:3000/",
        "http://[::ffff:127.0.0.1]/",
        "http://2130706433/",
        "http://0.0.0.0/",
    ],
)
def test_private_and_loopback_addresses_are_never_connected_to(sent, url):
    with pytest.raises(BlockedAddressError):
        get(url)
    assert sent == []


def test_public_host_is_sent_to_the_address_that_was_checked(sent, monkeypatch):
    resolves_to(monkeypatch, [PUBLIC])

    get("https://scrob.example.com:8443/api/proxy/history")

    request = sent[0]
    assert request.url.host == PUBLIC and request.url.port == 8443
    assert request.headers["host"] == "scrob.example.com:8443"
    assert request.extensions["sni_hostname"] == "scrob.example.com"


def test_ipv4_is_preferred_over_ipv6(sent, monkeypatch):
    resolves_to(monkeypatch, ["2606:4700::6810:84e5", PUBLIC])

    get("https://scrob.example.com/")

    assert sent[0].url.host == PUBLIC


def test_one_private_record_among_public_ones_blocks_the_host(sent, monkeypatch):
    resolves_to(monkeypatch, [PUBLIC, "10.0.0.5"])

    with pytest.raises(BlockedAddressError):
        get("https://scrob.example.com/")
    assert sent == []


def test_dns_answer_that_turns_private_is_refused_on_the_next_request(sent, monkeypatch):
    """Rebinding: the name is checked again on every request, not only at validation."""
    resolves_to(monkeypatch, [PUBLIC], ["127.0.0.1"])

    get("https://scrob.example.com/")
    with pytest.raises(BlockedAddressError):
        get("https://scrob.example.com/")
    assert len(sent) == 1


def test_scrob_client_does_not_follow_a_redirect(monkeypatch):
    resolves_to(monkeypatch, [PUBLIC])
    requests: list[httpx.Request] = []

    async def redirect(self, request):
        requests.append(request)
        return httpx.Response(302, headers={"location": "http://169.254.169.254/"}, request=request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", redirect)

    async def probe():
        await ScrobService().probe("https://scrob.example.com", "secret-key")

    with pytest.raises(httpx.HTTPStatusError) as raised:
        asyncio.run(probe())

    assert raised.value.response.status_code == 302
    assert len(requests) == 1


def test_blocked_address_is_not_retried(sent):
    client = BaseClient(base_url="http://127.0.0.1", max_retries=3, transport=PublicAddressTransport())

    async def run():
        try:
            await client.get("/")
        finally:
            await client.close()

    with pytest.raises(BlockedAddressError):
        asyncio.run(run())
    assert sent == []


def test_operator_setting_allows_private_hosts(monkeypatch):
    assert isinstance(ScrobService._client("http://192.168.1.10:3000").transport, PublicAddressTransport)

    monkeypatch.setattr(scrob_module.settings, "SCROB_ALLOW_PRIVATE_HOSTS", True)
    client = ScrobService._client("http://192.168.1.10:3000")

    assert client.transport is None
    assert client.follow_redirects is False


@pytest.mark.parametrize(
    "url",
    ["https://scrob.example.com", "http://scrob.lan:3000/", "https://example.com/scrob", "http://[2001:db8::1]:8080"],
)
def test_instance_url_shapes_that_are_accepted(url):
    assert TokenRequest(scrob_base_url=f"  {url} ").scrob_base_url == url


@pytest.mark.parametrize(
    "url",
    [
        "ftp://scrob.example.com",
        "file:///etc/passwd",
        "https://user:pw@scrob.example.com",
        "https://scrob.example.com/?next=http://10.0.0.5",
        "https://scrob.example.com/#frag",
        "scrob.example.com",
    ],
)
def test_instance_url_shapes_that_are_rejected(url):
    with pytest.raises(ValidationError):
        TokenRequest(scrob_base_url=url)

import asyncio

import httpx
import pytest

from app.services.nuvio import NuvioService
from app.services.simkl import SimklService
from app.services.trakt import TraktService


def failing_transport(requests: list[str]) -> httpx.MockTransport:
    def answer(request: httpx.Request) -> httpx.Response:
        requests.append(f"{request.method} {request.url.path}")
        return httpx.Response(503)

    return httpx.MockTransport(answer)


@pytest.mark.parametrize(
    "service_class, call",
    [
        (TraktService, lambda s: s.refresh_token("refresh", "https://example.test/cb")),
        (TraktService, lambda s: s.exchange_code("code", "https://example.test/cb", "verifier")),
        (SimklService, lambda s: s.exchange_code("code", "https://example.test/cb", "id", "secret")),
        (NuvioService, lambda s: s.refresh("refresh")),
    ],
)
def test_a_token_post_that_fails_is_not_sent_again(service_class, call):
    """A retry after a failure the server may have acted on presents a spent code or
    refresh token, and the provider's answer to that clears the stored credential."""
    service = service_class()
    requests: list[str] = []
    service.client.transport = failing_transport(requests)

    async def attempt():
        try:
            with pytest.raises(httpx.HTTPStatusError):
                await call(service)
        finally:
            await service.close()

    asyncio.run(attempt())

    assert len(requests) == 1

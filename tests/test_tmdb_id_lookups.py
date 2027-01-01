import asyncio

import httpx

from app.services.tmdb.service import TMDBService


def service_answering(statuses: list[int]) -> tuple[TMDBService, list[str]]:
    """A service whose client answers each call with the next status; 200 carries a match."""
    service = TMDBService(api_key="k")
    calls: list[str] = []

    async def get(path, params=None):
        calls.append(path)
        status = statuses[len(calls) - 1]
        response = httpx.Response(
            status,
            json={"movie_results": [{"id": 603}], "imdb_id": "tt0133093"},
            request=httpx.Request("GET", f"https://api.example.test{path}"),
        )
        response.raise_for_status()
        return response.json()

    service.client.get = get
    return service, calls


def test_a_rate_limited_lookup_is_not_remembered_as_no_such_title():
    service, calls = service_answering([429, 200])

    async def twice():
        return [await service.find_by_imdb_id("tt0133093") for _ in range(2)]

    assert asyncio.run(twice()) == [(None, None), (603, "movie")]
    assert len(calls) == 2


def test_an_unknown_title_is_remembered():
    service, calls = service_answering([404, 200])

    async def twice():
        return [await service.get_imdb_id("movie", 1) for _ in range(2)]

    assert asyncio.run(twice()) == [None, None]
    assert len(calls) == 1


def test_a_failed_reverse_lookup_is_retried():
    service, calls = service_answering([500, 200])

    async def twice():
        return [await service.get_imdb_id("movie", 603) for _ in range(2)]

    assert asyncio.run(twice()) == [None, "tt0133093"]

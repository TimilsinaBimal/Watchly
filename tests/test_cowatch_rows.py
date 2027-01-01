import asyncio
import json

import httpx
import pytest

from app.api.models.tokens import TokenRequest
from app.core.constants import COWATCH_INDEX_KEY, COWATCH_OPTOUT_KEY
from app.core.security import mask_stored_secrets
from app.core.settings import CatalogConfig, UserSettings, get_default_settings, settings_from_credentials
from app.models.library import LibraryCollection, StremioLibraryItem
from app.services.auth import AuthService
from app.services.catalog_definitions import DynamicCatalogService
from app.services.recommendation import cowatch as rows
from app.services.recommendation.cowatch import CowatchService
from app.services.token_store import token_store


def item(imdb_id: str, content_type: str = "movie", rating: float | None = None) -> StremioLibraryItem:
    return StremioLibraryItem(
        _id=imdb_id, type=content_type, name=imdb_id, state={}, temp=False, removed=False, rating=rating
    )


class FakeIndex:
    """Stands in for Redis: the per-title neighbour lists the daily build writes."""

    def __init__(self, monkeypatch, index: dict[tuple[str, str], dict[str, list]]):
        self.index = index

        async def get_client():
            return self

        monkeypatch.setattr("app.services.cowatch.redis_service.get_client", get_client)

    async def hmget(self, key, fields):
        for (kind, content_type), titles in self.index.items():
            if key == COWATCH_INDEX_KEY.format(kind=kind, content_type=content_type):
                return [json.dumps(titles[f]) if f in titles else None for f in fields]
        return [None for _ in fields]


class FakeTMDB:
    def __init__(self, details: dict[int, dict]):
        self.details = details

    async def find_by_imdb_id(self, imdb_id):
        return int(imdb_id[2:]), "movie"

    async def get_movie_details(self, tmdb_id):
        found = self.details.get(tmdb_id)
        if isinstance(found, Exception):
            raise found
        return found or {"id": tmdb_id, "genres": [{"id": 18}], "release_date": "2015-01-01"}


@pytest.fixture
def enriched(monkeypatch):
    """Replace the TMDB enrichment: what reaches it is what the row would show."""

    async def fetch_row(tmdb_service, ranked, media_type, user_settings, watched_imdb, limit):
        return [{"id": f"tt{c['id']}"} for c in ranked][:limit]

    monkeypatch.setattr("app.services.recommendation.cowatch.RecommendationMetadata.fetch_row", fetch_row)


def picks(tmdb: FakeTMDB, library: LibraryCollection, kind="loved", watched=frozenset(), **overrides):
    user_settings = UserSettings(catalogs=[], **overrides)
    service = CowatchService(tmdb, user_settings)
    found = asyncio.run(service.get_picks(kind, library, "movie", set(watched), 20))
    return [meta["id"] for meta in found]


def test_titles_backed_by_more_of_the_users_loved_titles_come_first(monkeypatch, enriched):
    FakeIndex(monkeypatch, {("loved", "movie"): {"tt1": [["tt10", 0.3], ["tt11", 0.5]], "tt2": [["tt10", 0.3]]}})
    library = LibraryCollection(loved=[item("tt1")], liked=[item("tt2")])

    assert picks(FakeTMDB({}), library) == ["tt10", "tt11"]


def test_the_loved_row_is_not_seeded_by_titles_that_were_only_watched(monkeypatch, enriched):
    FakeIndex(
        monkeypatch,
        {("loved", "movie"): {"tt3": [["tt30", 0.9]]}, ("watched", "movie"): {"tt3": [["tt31", 0.9]]}},
    )
    library = LibraryCollection(watched=[item("tt3")])

    assert picks(FakeTMDB({}), library, kind="loved") == []
    assert picks(FakeTMDB({}), library, kind="watched") == ["tt31"]


def test_a_title_the_user_rated_low_seeds_nothing_just_as_it_is_not_counted(monkeypatch, enriched):
    FakeIndex(monkeypatch, {("watched", "movie"): {"tt3": [["tt30", 0.9]], "tt4": [["tt40", 0.9]]}})
    library = LibraryCollection(watched=[item("tt3", rating=3), item("tt4", rating=8)])

    assert picks(FakeTMDB({}), library, kind="watched") == ["tt40"]


def test_a_row_whose_titles_mostly_failed_to_resolve_is_an_error_not_a_short_row(monkeypatch, enriched):
    FakeIndex(monkeypatch, {("loved", "movie"): {"tt1": [[f"tt{n}", 0.5] for n in range(10, 18)]}})

    class FailingFind(FakeTMDB):
        async def find_by_imdb_id(self, imdb_id):
            return (None, None) if int(imdb_id[2:]) < 13 else (int(imdb_id[2:]), "movie")

    with pytest.raises(RuntimeError):
        picks(FailingFind({}), LibraryCollection(loved=[item("tt1")]))


def test_watched_adult_excluded_genre_and_out_of_range_titles_never_reach_the_row(monkeypatch, enriched):
    neighbours = [[f"tt{n}", 0.9 - n / 100] for n in (10, 11, 12, 13, 14)]
    FakeIndex(monkeypatch, {("loved", "movie"): {"tt1": neighbours}})
    tmdb = FakeTMDB(
        {
            11: {"id": 11, "adult": True, "genres": [{"id": 18}], "release_date": "2015-01-01"},
            12: {"id": 12, "genres": [{"id": 27}], "release_date": "2015-01-01"},
            13: {"id": 13, "genres": [{"id": 18}], "release_date": "1950-01-01"},
        }
    )

    shown = picks(
        tmdb,
        LibraryCollection(loved=[item("tt1")]),
        watched={"tt10"},
        excluded_movie_genres=["27"],
        year_min=1990,
    )

    assert shown == ["tt14"]


def test_a_title_tmdb_dropped_is_skipped_but_a_tmdb_outage_fails_the_row(monkeypatch, enriched):
    FakeIndex(monkeypatch, {("loved", "movie"): {"tt1": [["tt10", 0.9], ["tt11", 0.8]]}})
    library = LibraryCollection(loved=[item("tt1")])

    def status_error(code: int) -> httpx.HTTPStatusError:
        request = httpx.Request("GET", "https://api.themoviedb.org/3/movie/10")
        return httpx.HTTPStatusError("x", request=request, response=httpx.Response(code, request=request))

    assert picks(FakeTMDB({10: status_error(404)}), library) == ["tt11"]
    with pytest.raises(httpx.HTTPStatusError):
        picks(FakeTMDB({10: status_error(503)}), library)


def manifest_rows(library: LibraryCollection, user_settings: UserSettings) -> list[tuple[str, str]]:
    found = asyncio.run(DynamicCatalogService()._cowatch_rows(library, user_settings))
    return [(row["type"], row["id"]) for row in found]


def test_the_manifest_lists_a_row_only_when_the_index_has_enough_for_this_user(monkeypatch):
    enough = [[f"tt{n}", 0.5] for n in range(100, 100 + rows.MIN_ROW_TITLES)]
    FakeIndex(
        monkeypatch,
        {("loved", "movie"): {"tt1": enough}, ("watched", "movie"): {"tt1": enough[:3]}},
    )
    library = LibraryCollection(loved=[item("tt1")], watched=[item("tt2", "series")])

    assert manifest_rows(library, get_default_settings()) == [("movie", "watchly.cowatch.loved")]


def test_a_row_the_user_switched_off_stays_off(monkeypatch):
    enough = [[f"tt{n}", 0.5] for n in range(100, 100 + rows.MIN_ROW_TITLES)]
    FakeIndex(monkeypatch, {("loved", "movie"): {"tt1": enough}})
    user_settings = UserSettings(catalogs=[CatalogConfig(id="watchly.cowatch.loved", enabled=False)])

    assert manifest_rows(LibraryCollection(loved=[item("tt1")]), user_settings) == []


def test_an_account_saved_before_the_rows_existed_gets_them_at_their_default():
    stored = {"settings": {"catalogs": [{"id": "watchly.rec", "enabled": False}]}, "last_updated": "2026-12-01"}

    catalogs = {c.id: c for c in settings_from_credentials(stored).catalogs}

    assert catalogs["watchly.rec"].enabled is False
    assert catalogs["watchly.cowatch.loved"].enabled is True
    assert catalogs["watchly.anime"].enabled is False
    assert settings_from_credentials(stored).cowatch_contribute is True


def test_a_saved_opt_out_comes_back_to_the_configure_page_as_opted_out():
    """The page ticks the box unless it is told false, and re-submits what it shows:
    an opt-out lost on the way back would be undone by the user's next save."""
    request = TokenRequest(cowatch_contribute=False, catalogs=get_default_settings().catalogs)
    stored = {"settings": AuthService()._build_user_settings(request).model_dump(), "last_updated": "2027-01-01"}

    sent_to_page = mask_stored_secrets(settings_from_credentials(stored).model_dump())

    assert sent_to_page["cowatch_contribute"] is False
    assert TokenRequest(catalogs=[]).cowatch_contribute is True


def test_saving_the_opt_out_marks_the_account_and_saving_it_back_or_deleting_clears_the_mark(monkeypatch):
    store: dict[str, str] = {}

    async def fake_set(key, value, ttl=None):
        store[key] = value
        return True

    async def fake_delete(key):
        store.pop(key, None)
        return True

    async def nothing(*args, **kwargs):
        return None

    monkeypatch.setattr("app.services.token_store.redis_service.set", fake_set)
    monkeypatch.setattr("app.services.token_store.redis_service.delete", fake_delete)
    monkeypatch.setattr("app.services.token_store.user_cache.invalidate_manifest", nothing)
    monkeypatch.setattr("app.services.token_store.user_cache.invalidate_all_user_data", nothing)
    monkeypatch.setattr("app.services.token_store.settings.TOKEN_SALT", "a-long-test-salt")
    mark = COWATCH_OPTOUT_KEY.format(token="tok_a")

    asyncio.run(token_store.store_user_data("tok_a", {"settings": {"catalogs": [], "cowatch_contribute": False}}))
    assert store[mark] == "1"

    asyncio.run(token_store.store_user_data("tok_a", {"settings": {"catalogs": []}}))
    assert mark not in store

    asyncio.run(token_store.store_user_data("tok_a", {"settings": {"catalogs": [], "cowatch_contribute": False}}))
    asyncio.run(token_store.delete_token("tok_a"))
    assert mark not in store


def test_an_opt_out_that_cannot_be_recorded_fails_the_save(monkeypatch):
    saved: list[str] = []

    async def unreachable(key, value, ttl=None):
        saved.append(key)
        return False

    monkeypatch.setattr("app.services.token_store.redis_service.set", unreachable)
    monkeypatch.setattr("app.services.token_store.settings.TOKEN_SALT", "a-long-test-salt")

    with pytest.raises(Exception) as raised:
        asyncio.run(token_store.store_user_data("tok_a", {"settings": {"cowatch_contribute": False}}))

    assert raised.value.status_code == 503
    assert saved == [COWATCH_OPTOUT_KEY.format(token="tok_a")]

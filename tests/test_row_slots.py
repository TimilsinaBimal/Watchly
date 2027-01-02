import asyncio
from datetime import datetime

import httpx
import pytest
from pydantic import ValidationError

from app.core.settings import MAX_ITEM_ROWS, CatalogConfig
from app.models.library import LibraryCollection, StremioLibraryItem
from app.services.catalog_definitions import DynamicCatalogService
from app.services.recommendation.catalog_service import catalog_service
from app.services.user_cache import user_cache

TOKEN = "tok_slots"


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


def resolve(catalog_id: str, content_type: str = "movie") -> str:
    return asyncio.run(catalog_service._resolve_slot(TOKEN, content_type, catalog_id))


def test_theme_slot_expands_to_its_stored_definition(fake_redis):
    asyncio.run(user_cache.set_row_map(TOKEN, "movie", {"theme.2": "a:g28.f:k1234.b:rshort"}))

    assert resolve("watchly.theme.2") == "watchly.theme.a:g28.f:k1234.b:rshort"


def test_item_slot_expands_to_its_seed(fake_redis):
    asyncio.run(user_cache.set_row_map(TOKEN, "movie", {"item.1": "tt0468569"}))

    assert resolve("watchly.item.1") == "watchly.item.tt0468569"


def test_the_id_survives_a_definition_change(fake_redis):
    """The whole point: an LLM rebuild or a re-randomised item seed changes what the
    row means without changing the id, so the cache key stays put."""
    asyncio.run(user_cache.set_row_map(TOKEN, "movie", {"theme.1": "a:g28"}))
    assert resolve("watchly.theme.1") == "watchly.theme.a:g28"

    asyncio.run(user_cache.set_row_map(TOKEN, "movie", {"theme.1": "a:g99.f:k77"}))
    assert resolve("watchly.theme.1") == "watchly.theme.a:g99.f:k77"


def test_slots_are_tracked_per_content_type(fake_redis):
    asyncio.run(user_cache.set_row_map(TOKEN, "movie", {"theme.1": "a:g28"}))
    asyncio.run(user_cache.set_row_map(TOKEN, "series", {"theme.1": "a:g10765"}))

    assert resolve("watchly.theme.1", "movie") == "watchly.theme.a:g28"
    assert resolve("watchly.theme.1", "series") == "watchly.theme.a:g10765"


def test_legacy_self_describing_ids_pass_through(fake_redis):
    """Manifests installed before slots carry the old ids and Stremio keeps asking
    for them until it refreshes, so they must still route."""
    asyncio.run(user_cache.set_row_map(TOKEN, "movie", {"theme.1": "a:g28"}))

    assert resolve("watchly.theme.a:g35.f:k99") == "watchly.theme.a:g35.f:k99"
    assert resolve("watchly.item.tt1375666") == "watchly.item.tt1375666"
    assert resolve("watchly.loved.tt1375666") == "watchly.loved.tt1375666"


def test_non_dynamic_ids_pass_through(fake_redis):
    assert resolve("watchly.rec") == "watchly.rec"
    assert resolve("watchly.creators") == "watchly.creators"


def test_unknown_slot_resolves_to_nothing(fake_redis):
    """A user who drops from 3 item rows to 1 still has a client asking for
    watchly.item.3. Passing the id through would make the item engine read the
    bare "3" as TMDB id 3, so an undefined slot must resolve to None instead."""
    asyncio.run(user_cache.set_row_map(TOKEN, "movie", {"item.1": "tt0468569"}))

    assert resolve("watchly.item.3") is None
    assert resolve("watchly.theme.7") is None


def test_rewriting_the_row_map_drops_catalogs_whose_slot_changed_or_vanished(fake_redis):
    """The cache is keyed on the slot id, so a rebuild that reseeds item.1 and drops
    item.2 must take both cached bodies with it; item.3 is untouched."""
    asyncio.run(
        user_cache.set_row_map(TOKEN, "movie", {"item.1": "tt0111161", "item.2": "tt0468569", "item.3": "tt1375666"})
    )
    for slot in ("1", "2", "3"):
        asyncio.run(user_cache.set_catalog(TOKEN, "movie", f"watchly.item.{slot}", {"metas": [{"id": slot}]}))

    asyncio.run(user_cache.set_row_map(TOKEN, "movie", {"item.1": "tt0068646", "item.3": "tt1375666"}))

    assert asyncio.run(user_cache.get_catalog(TOKEN, "movie", "watchly.item.1")) is None
    assert asyncio.run(user_cache.get_catalog(TOKEN, "movie", "watchly.item.2")) is None
    assert asyncio.run(user_cache.get_catalog(TOKEN, "movie", "watchly.item.3")) is not None


def library_item(item_id: str, loved: bool, mtime: str) -> StremioLibraryItem:
    return StremioLibraryItem(
        _id=item_id, type="movie", name=item_id.upper(), temp=False, removed=False, _is_loved=loved, _mtime=mtime
    )


def item_rows(rows: int, loved: int, watched: int) -> tuple[list[dict], dict[str, dict[str, str]]]:
    library = LibraryCollection(
        loved=[library_item(f"tt{n}", True, f"2026-01-{n:02d}T00:00:00Z") for n in range(1, loved + 1)],
        watched=[library_item(f"tt{n}", False, f"2026-02-{n:02d}T00:00:00Z") for n in range(11, 11 + watched)],
    )
    config = CatalogConfig(id="watchly.item", rows=rows)
    catalogs: list[dict] = []
    row_slots: dict[str, dict[str, str]] = {}
    service = DynamicCatalogService()
    asyncio.run(service._add_item_based_rows(catalogs, library, "movie", config, row_slots))
    return catalogs, row_slots


def test_one_row_by_default():
    catalogs, row_slots = item_rows(rows=1, loved=3, watched=3)

    assert [c["id"] for c in catalogs] == ["watchly.item.1"]
    assert set(row_slots["movie"]) == {"item.1"}


def test_each_row_gets_its_own_slot_and_a_distinct_seed():
    catalogs, row_slots = item_rows(rows=3, loved=3, watched=3)

    assert [c["id"] for c in catalogs] == ["watchly.item.1", "watchly.item.2", "watchly.item.3"]
    seeds = list(row_slots["movie"].values())
    assert len(set(seeds)) == 3
    for catalog, seed in zip(catalogs, seeds):
        expected = "Because you loved" if seed in {"tt1", "tt2", "tt3"} else "Because you watched"
        assert catalog["name"] == f"{expected} {seed.upper()}"


def test_rows_are_capped_by_the_candidate_pool():
    catalogs, row_slots = item_rows(rows=3, loved=1, watched=1)

    assert [c["id"] for c in catalogs] == ["watchly.item.1", "watchly.item.2"]
    assert set(row_slots["movie"].values()) == {"tt1", "tt11"}


def test_row_count_is_bounded():
    with pytest.raises(ValidationError):
        CatalogConfig(id="watchly.item", rows=0)
    with pytest.raises(ValidationError):
        CatalogConfig(id="watchly.item", rows=MAX_ITEM_ROWS + 1)


class FakeTitleLookup:
    """Stands in for TMDBService; `fail` makes the details call fail the way TMDB does."""

    def __init__(self, fail: bool = False):
        self.fail = fail

    async def find_by_imdb_id(self, imdb_id: str) -> tuple[int | None, str | None]:
        return (603, "movie") if imdb_id == "tt0133093" else (None, None)

    async def get_movie_details(self, movie_id: int) -> dict:
        if self.fail:
            raise httpx.ConnectError("boom")
        return {"id": movie_id, "title": "The Matrix"}


def nameless_seed_row(lookup: FakeTitleLookup, item_id: str = "tt0133093") -> dict:
    """Nuvio's watch-progress rows carry no title, so their library items arrive nameless."""
    item = StremioLibraryItem(_id=item_id, type="movie", name="", temp=False, removed=False)
    catalogs: list[dict] = []
    service = DynamicCatalogService()
    service.tmdb_service = lookup
    asyncio.run(
        service._add_item_based_rows(
            catalogs, LibraryCollection(watched=[item]), "movie", CatalogConfig(id="watchly.item"), {}
        )
    )
    return catalogs[0]


def test_a_nameless_seed_gets_its_title_from_tmdb():
    assert nameless_seed_row(FakeTitleLookup())["name"] == "Because you watched The Matrix"


def test_a_seed_tmdb_cannot_name_keeps_the_placeholder():
    assert nameless_seed_row(FakeTitleLookup(fail=True))["name"] == "Because you watched this title"
    assert nameless_seed_row(FakeTitleLookup(), "tt9999999")["name"] == "Because you watched this title"


def test_a_row_with_two_genres_is_queried_for_both():
    """One part per axis used to be emitted, and the parser keeps one value per
    (role, axis): a row titled for two genres was fetched as the last one alone."""
    from app.services.recommendation.theme_based import ThemeBasedService
    from app.services.row_generator import build_row_id

    row_id = build_row_id([("a", "g", 878), ("a", "g", 80), ("f", "k", 9), ("f", "k", 4), ("f", "k", 9)])
    service = ThemeBasedService.__new__(ThemeBasedService)
    anchors, flavors, _ = service._parse_theme_id(row_id)

    assert row_id == "watchly.theme.a:g80-878.f:k4-9"
    # The same picks in another order are the same row, or its slot would churn.
    assert build_row_id([("f", "k", 4), ("a", "g", 80), ("f", "k", 9), ("a", "g", 878)]) == row_id
    assert service._axes_to_params(anchors, "movie") == {"with_genres": "80|878"}
    assert service._axes_to_params(flavors, "movie") == {"with_keywords": "4|9"}


@pytest.mark.parametrize(("taste_memory", "reach"), [("recent", 3), ("balanced", 10), ("long", 12)])
def test_a_longer_taste_memory_lets_older_titles_seed_a_row(monkeypatch, taste_memory, reach):
    offered: list[str] = []

    def first(population, k):
        offered.extend(item.id for item, _ in population)
        return population[:k]

    monkeypatch.setattr("app.services.catalog_definitions.random.sample", first)
    watched = [library_item(f"tt{n}", False, f"2026-02-{n:02d}T00:00:00Z") for n in range(1, 13)]
    service = DynamicCatalogService(taste_memory=taste_memory)

    asyncio.run(
        service._add_item_based_rows(
            [], LibraryCollection(watched=watched), "movie", CatalogConfig(id="watchly.item", rows=1), {}
        )
    )

    assert offered == [f"tt{n}" for n in range(12, 12 - reach, -1)]


def test_item_rows_sort_a_history_mixing_undated_and_offsetless_watch_dates():
    """Scrob sends dates without an offset, and an entry without any date sorts as an
    aware minimum. Comparing the two raised and took every catalog off the manifest."""

    def movie(imdb_id: str, state: dict) -> StremioLibraryItem:
        return StremioLibraryItem(_id=imdb_id, type="movie", name=imdb_id, temp=False, removed=False, state=state)

    items = [
        movie("tt3", {}),
        movie("tt1", {"lastWatched": "2026-12-30T20:15:00"}),
        movie("tt2", {"lastWatched": datetime(2026, 12, 31, 8, 0)}),
    ]

    items.sort(key=DynamicCatalogService()._parse_item_last_watched, reverse=True)

    assert [item.id for item in items] == ["tt2", "tt1", "tt3"]

import asyncio
from types import SimpleNamespace

import httpx
import pytest
from loguru import logger

from app.core.settings import get_default_settings
from app.models.profile import TasteProfile
from app.services.catalog_definitions import get_catalogs_from_config
from app.services.recommendation import catalog_service as cs_module
from app.services.recommendation.anime import AnimeService
from app.services.recommendation.catalog_service import catalog_service

ANIMATION, DRAMA, HORROR = 16, 18, 27


class FakeTMDB:
    """Serves the given titles as one discover page each, in the order given."""

    def __init__(self, pages: list[list[tuple[int, list[int]]]]):
        self.pages = pages
        self.discover_calls: list[tuple[str, dict]] = []
        self.detail_calls = 0

    async def get_discover(self, media_type: str, page: int = 1, **params):
        self.discover_calls.append((media_type, params))
        if page > len(self.pages):
            return {"results": []}
        return {
            "results": [
                {"id": tid, "genre_ids": genres, "vote_average": 7.0, "vote_count": 500, "popularity": 10.0}
                for tid, genres in self.pages[page - 1]
            ]
        }

    async def get_movie_details(self, tmdb_id: int):
        self.detail_calls += 1
        return {
            "id": tmdb_id,
            "title": str(tmdb_id),
            "genres": [],
            "vote_average": 7.0,
            "vote_count": 500,
            "external_ids": {"imdb_id": f"tt{tmdb_id}"},
        }

    async def get_tv_details(self, tmdb_id: int):
        return {**await self.get_movie_details(tmdb_id), "name": str(tmdb_id)}

    async def get_images_for_title(self, media_type: str, tmdb_id: int, language: str):
        return {}


def picks(tmdb: FakeTMDB, settings=None, profile=None, watched_tmdb=(), watched_imdb=(), limit=20) -> list[str]:
    service = AnimeService(tmdb, settings or get_default_settings())
    result = asyncio.run(service.get_anime_picks(profile, "movie", set(watched_tmdb), set(watched_imdb), limit))
    return [m["id"] for m in result]


def test_asks_tmdb_for_japanese_animation_within_the_user_filters():
    tmdb = FakeTMDB([[(1, [ANIMATION])]])

    assert picks(tmdb) == ["tt1"]
    media_type, params = tmdb.discover_calls[0]
    assert media_type == "movie"
    assert params["with_genres"] == "16"
    assert params["with_origin_country"] == "JP"
    # The balanced discovery band, pushed into the query like every discover row.
    assert params["vote_count.gte"] == 250


def test_watched_and_excluded_titles_are_left_out():
    tmdb = FakeTMDB([[(1, [ANIMATION]), (2, [ANIMATION]), (3, [ANIMATION, HORROR]), (4, [ANIMATION])]])
    settings = get_default_settings()
    settings.excluded_movie_genres = [str(HORROR)]

    # 1 is known by TMDB id (Stremio), 2 only by IMDb id (Trakt, Simkl).
    assert picks(tmdb, settings, watched_tmdb=[1], watched_imdb=["tt2"]) == ["tt4"]


def test_excluding_animation_does_not_empty_the_anime_row():
    tmdb = FakeTMDB([[(1, [ANIMATION]), (2, [ANIMATION, HORROR])]])
    settings = get_default_settings()
    settings.excluded_movie_genres = [str(ANIMATION), str(HORROR)]

    assert picks(tmdb, settings) == ["tt1"]


def test_a_row_is_still_filled_when_the_best_matches_are_all_watched():
    """Watched titles known by IMDb id only drop out after enrichment, and they are
    the ones the profile ranks first."""
    tmdb = FakeTMDB([[(i, [ANIMATION, DRAMA]) for i in range(1, 41)], [(i, [ANIMATION]) for i in range(41, 61)]])
    profile = TasteProfile(genre_scores={DRAMA: 1.0})

    result = picks(tmdb, profile=profile, watched_imdb=[f"tt{i}" for i in range(1, 41)], limit=20)

    assert result == [f"tt{i}" for i in range(41, 61)]


def test_enrichment_stops_once_the_row_is_full():
    tmdb = FakeTMDB([[(i, [ANIMATION]) for i in range(1, 61)]])

    assert len(picks(tmdb, limit=20)) == 20
    assert tmdb.detail_calls == 20


def test_series_row_is_routed_to_tv_discover():
    tmdb = FakeTMDB([[(1, [ANIMATION])]])
    settings = get_default_settings()

    result = asyncio.run(
        catalog_service._get_recommendations(
            catalog_id="watchly.anime",
            content_type="series",
            services={"anime": AnimeService(tmdb, settings)},
            profile=None,
            watched_tmdb=set(),
            watched_imdb=set(),
            library_items=None,
            limit=20,
            user_settings=settings,
        )
    )

    assert [m["id"] for m in result] == ["tt1"]
    assert tmdb.discover_calls[0][0] == "tv"


def test_profile_decides_the_order():
    tmdb = FakeTMDB([[(1, [ANIMATION, HORROR])], [(2, [ANIMATION, DRAMA])]])

    assert picks(tmdb) == ["tt1", "tt2"]
    assert picks(tmdb, profile=TasteProfile(genre_scores={DRAMA: 1.0})) == ["tt2", "tt1"]


def test_row_is_cut_to_the_limit():
    tmdb = FakeTMDB([[(i, [ANIMATION]) for i in range(1, 11)]])

    assert picks(tmdb, limit=3) == ["tt1", "tt2", "tt3"]


def test_a_failed_discover_page_fails_the_row():
    class FlakyTMDB(FakeTMDB):
        async def get_discover(self, media_type: str, page: int = 1, **params):
            if page == 2:
                raise ConnectionError("tmdb down")
            return await super().get_discover(media_type, page=page, **params)

    with pytest.raises(ConnectionError):
        picks(FlakyTMDB([[(1, [ANIMATION])]]))


def test_catalog_is_off_by_default_and_served_once_enabled():
    settings = get_default_settings()
    assert get_catalogs_from_config(settings, "watchly.anime", "Anime for you", True, True) == []

    next(c for c in settings.catalogs if c.id == "watchly.anime").enabled = True
    rows = get_catalogs_from_config(settings, "watchly.anime", "Anime for you", True, True)
    assert [(r["type"], r["id"]) for r in rows] == [("movie", "watchly.anime"), ("series", "watchly.anime")]

    catalog_service._validate_inputs("tok", "movie", "watchly.anime")


def failed_build_log(monkeypatch, failure) -> str:
    async def no_cached_profile(token, content_type):
        return None, set(), set()

    async def failing_recommendations(**kwargs):
        failure()

    monkeypatch.setattr(cs_module.user_cache, "get_profile_and_watched_sets", no_cached_profile)
    monkeypatch.setattr(catalog_service, "_get_recommendations", failing_recommendations)
    ctx = SimpleNamespace(token="tok", user_settings=get_default_settings(), library=None)
    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(m.record["message"]), level="ERROR")
    try:
        data, _ = asyncio.run(catalog_service._build_catalog(ctx, "movie", "watchly.anime", {}))
    finally:
        logger.remove(sink)

    assert data == {"metas": []}
    return "".join(lines)


def test_a_failed_build_does_not_log_the_request_url(monkeypatch):
    """httpx puts the full URL in the exception text, and TMDB's key is in the query."""
    request = httpx.Request("GET", "https://api.themoviedb.org/3/discover/movie?api_key=SECRET-KEY")

    log = failed_build_log(monkeypatch, httpx.Response(500, request=request).raise_for_status)

    assert "HTTPStatusError" in log
    assert "SECRET-KEY" not in log


def test_a_failed_build_still_logs_what_a_bug_said(monkeypatch):
    def scoring_bug():
        raise TypeError("unsupported operand for score")

    assert "TypeError: unsupported operand for score" in failed_build_log(monkeypatch, scoring_bug)


def test_a_row_is_filled_from_ranked_candidates_without_enriching_the_rest(monkeypatch):
    """Enrichment is two TMDB calls a title. Three engines used to enrich every
    candidate they had, a few hundred for a row of twenty."""
    from app.services.recommendation.metadata import RecommendationMetadata

    enriched_ids: list[int] = []

    async def fetch_batch(tmdb_service, items, media_type, user_settings=None):
        enriched_ids.extend(item["id"] for item in items)
        return [{"id": f"tt{item['id']}"} for item in items]

    monkeypatch.setattr(RecommendationMetadata, "fetch_batch", fetch_batch)
    ranked = [{"id": n} for n in range(200)]

    row = asyncio.run(RecommendationMetadata.fetch_row(None, ranked, "movie", None, {"tt0", "tt1", "tt2"}, limit=20))

    # The first batch loses three watched titles, so a second one tops the row up.
    assert [m["id"] for m in row] == [f"tt{n}" for n in range(3, 23)]
    assert enriched_ids == list(range(40))

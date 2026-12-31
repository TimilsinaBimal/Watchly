import asyncio

import pytest
from pydantic import ValidationError

from app.api.models.tokens import TokenRequest
from app.core.settings import get_default_settings
from app.models.library import LibraryCollection, StremioLibraryItem
from app.models.profile import TasteProfile
from app.services.recommendation.anime import AnimeService
from app.services.recommendation.creators import CreatorsService
from app.services.recommendation.theme_based import ThemeBasedService
from app.services.recommendation.top_picks import TopPicksService
from app.services.row_generator import RowGeneratorService

DRAMA = 18
DOMESTIC, FOREIGN = 1, 999


class FakeTMDB:
    """Answers with a foreign title unless the query names exactly the allowed countries,
    which is what TMDB does with a missing or wider filter."""

    def __init__(self, allowed: str):
        self.allowed = allowed
        self.discover_params: list[dict] = []
        self.recommendation_calls = 0

    async def get_discover(self, media_type: str, page: int = 1, **params):
        self.discover_params.append(params)
        tmdb_id = DOMESTIC if params.get("with_origin_country") == self.allowed else FOREIGN
        result = {"id": tmdb_id, "genre_ids": [DRAMA], "vote_average": 8.0, "vote_count": 900, "popularity": 10.0}
        return {"results": [result] if page == 1 else []}

    async def find_by_imdb_id(self, imdb_id: str):
        return 100, "movie"

    async def get_recommendations(self, tmdb_id: int, media_type: str, page: int = 1):
        self.recommendation_calls += 1
        return {
            "results": [
                {
                    "id": FOREIGN,
                    "genre_ids": [DRAMA],
                    "vote_average": 8.0,
                    "vote_count": 900,
                    "release_date": "2020-01-01",
                }
            ]
        }

    async def get_movie_details(self, tmdb_id: int):
        return {
            "id": tmdb_id,
            "title": str(tmdb_id),
            "genres": [],
            "vote_average": 8.0,
            "vote_count": 900,
            "external_ids": {"imdb_id": f"tt{tmdb_id}"},
        }

    async def get_images_for_title(self, media_type: str, tmdb_id: int, language: str):
        return {}


def settings_for(*countries: str):
    settings = get_default_settings()
    settings.origin_countries = list(countries)
    return settings


def ids(metas: list[dict]) -> list[str]:
    return [m["id"] for m in metas]


PROFILE = TasteProfile(
    genre_scores={DRAMA: 1.0},
    country_scores={"US": 1.0},
    director_scores={7: 1.0},
    director_frequency={7: 2},
)
LIBRARY = LibraryCollection(
    loved=[StremioLibraryItem(_id="tt100", type="movie", name="seed", temp=False, removed=False)]
)


def top_picks(tmdb: FakeTMDB, settings) -> list[str]:
    service = TopPicksService(tmdb, settings)
    return ids(asyncio.run(service.get_top_picks(PROFILE, "movie", LIBRARY, set(), set())))


def test_top_picks_ask_discover_for_the_allowed_countries_only():
    tmdb = FakeTMDB("KR|JP")

    assert top_picks(tmdb, settings_for("KR", "JP")) == [f"tt{DOMESTIC}"]
    # Recommendations cannot be asked for a country, so they are not asked at all,
    # and the profile's own favourite country no longer gets a query of its own.
    assert tmdb.recommendation_calls == 0
    assert {p["with_origin_country"] for p in tmdb.discover_params} == {"KR|JP"}


def test_top_picks_are_unchanged_without_a_restriction():
    tmdb = FakeTMDB("KR")

    top_picks(tmdb, get_default_settings())

    assert tmdb.recommendation_calls > 0
    assert {p.get("with_origin_country") for p in tmdb.discover_params} == {None, "US"}


def test_creators_row_is_restricted():
    tmdb = FakeTMDB("KR")
    service = CreatorsService(tmdb, settings_for("KR"))

    result = asyncio.run(service.get_recommendations_from_creators(PROFILE, "movie", set(), set()))

    assert ids(result) == [f"tt{DOMESTIC}"]


def test_theme_row_is_restricted_through_every_widening_step():
    tmdb = FakeTMDB("KR")
    service = ThemeBasedService(tmdb, settings_for("KR"))

    # One result per query keeps the row sparse, so the per-axis and expanded
    # searches run as well as the combined one.
    result = asyncio.run(service.get_recommendations_for_theme("watchly.theme.a:g18.f:k55", "movie", PROFILE))

    assert ids(result) == [f"tt{DOMESTIC}"]
    assert len({tuple(sorted(p)) for p in tmdb.discover_params}) > 1
    assert {p["with_origin_country"] for p in tmdb.discover_params} == {"KR"}


def test_anime_row_stays_japanese():
    tmdb = FakeTMDB("JP")
    service = AnimeService(tmdb, settings_for("KR"))

    assert ids(asyncio.run(service.get_anime_picks(None, "movie", set(), set(), 20))) == [f"tt{DOMESTIC}"]


def theme_row_ids(monkeypatch, allowed: list[str] | None) -> str:
    # Always take the country branch and the first candidate.
    monkeypatch.setattr("app.services.row_generator.random.choice", lambda options: options[0])
    profile = TasteProfile(genre_scores={18: 5.0, 28: 4.0, 35: 3.0, 53: 2.0}, country_scores={"US": 5.0})
    service = RowGeneratorService(tmdb_service=object())
    rows = asyncio.run(service.generate_rows(profile, "movie", allowed_countries=allowed))
    return " ".join(row.id for row in rows)


def test_theme_rows_take_no_country_axis_outside_the_restriction(monkeypatch):
    """A country axis overrides the restriction in the query, so it must not be generated."""
    assert "ctUS" in theme_row_ids(monkeypatch, None)
    assert "ctUS" in theme_row_ids(monkeypatch, ["US", "KR"])
    assert "ct" not in theme_row_ids(monkeypatch, ["KR"])


@pytest.mark.parametrize("countries", [["usa"], ["kr"], ["K|R"], ["KR"] * 21])
def test_only_country_codes_are_accepted(countries):
    with pytest.raises(ValidationError):
        TokenRequest(origin_countries=countries)


def test_top_picks_drop_an_excluded_genre_from_every_source():
    """Discover takes the exclusion as a query parameter; /recommendations takes none,
    so its candidates used to reach the row whatever the user excluded."""
    settings = settings_for()
    settings.excluded_movie_genres = [str(DRAMA)]

    assert top_picks(FakeTMDB(allowed=""), settings) == []


def test_creators_row_draws_on_every_creator():
    """The row is the first twenty unwatched candidates. Collected creator by creator,
    that was two pages of the top director and nobody else."""

    class Filmographies(FakeTMDB):
        async def get_discover(self, media_type: str, page: int = 1, **params):
            first = int(params["with_crew"]) * 1000 + (page - 1) * 20
            return {
                "results": [
                    {"id": n, "genre_ids": [DRAMA], "vote_average": 8.0, "vote_count": 900}
                    for n in range(first, first + 20)
                ]
            }

    profile = TasteProfile(director_scores={7: 1.0, 8: 0.9}, director_frequency={7: 2, 8: 2})
    service = CreatorsService(Filmographies(allowed=""), get_default_settings())

    row = asyncio.run(service.get_recommendations_from_creators(profile, "movie", set(), set(), limit=20))

    by_director = {int(meta["id"][2:]) // 1000 for meta in row}
    assert len(row) == 20
    assert by_director == {7, 8}

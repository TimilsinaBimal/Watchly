import asyncio

import httpx
import pytest

from app.core.settings import get_default_settings
from app.services.recommendation.metadata import RecommendationMetadata


class TMDB:
    """Details for every id except the ones listed, which answer with that status."""

    def __init__(self, failing: dict[int, int]):
        self.failing = failing

    async def get_movie_details(self, tmdb_id: int):
        if tmdb_id in self.failing:
            request = httpx.Request("GET", f"https://api.example.test/3/movie/{tmdb_id}")
            httpx.Response(self.failing[tmdb_id], request=request).raise_for_status()
        return {"id": tmdb_id, "title": f"Movie {tmdb_id}", "external_ids": {"imdb_id": f"tt{tmdb_id}"}}

    async def get_images_for_title(self, media_type, tmdb_id, language):
        return {}


def enrich(failing: dict[int, int]) -> list[dict]:
    candidates = [{"id": n} for n in range(1, 21)]
    return asyncio.run(RecommendationMetadata.fetch_batch(TMDB(failing), candidates, "movie", get_default_settings()))


def test_titles_tmdb_no_longer_has_are_left_out():
    assert len(enrich({n: 404 for n in range(1, 11)})) == 10


def test_a_few_failed_lookups_still_give_a_row():
    assert len(enrich({1: 500, 2: 429})) == 18


def test_a_batch_that_mostly_failed_is_not_returned_as_a_short_row():
    """The caller would cache it as today's row."""
    with pytest.raises(RuntimeError, match="10 of 20"):
        enrich({n: 429 for n in range(1, 11)})


def test_the_top_picks_quality_gate_uses_the_movie_prior_for_movies():
    """It had the movie and series priors the wrong way round, so a movie just under
    the rating floor with a few hundred votes was pulled towards 6.8 and cut."""
    from app.services.recommendation.diversity import apply_diversity_caps
    from app.services.recommendation.filtering import RecommendationFiltering

    settings = get_default_settings()
    min_rating, min_votes = RecommendationFiltering.get_quality_thresholds(settings)
    assert min_rating < 7.2 and min_votes <= 300
    movie = {"id": 1, "genre_ids": [18], "vote_average": min_rating - 0.1, "vote_count": 300}

    assert apply_diversity_caps([(0.9, movie)], 20, "movie", settings) == [movie]


def test_a_simkl_candidate_can_be_scored():
    """Scoring no longer swallows a raise per title, so one shape it can't take would
    empty the whole loved/liked row. Simkl candidates have no genres, and an unrated
    title comes with null ratings and no date."""
    from app.models.profile import TasteProfile
    from app.services.profile.scorer import ProfileScorer
    from app.services.recommendation.scoring import RecommendationScoring
    from app.services.simkl import normalize_simkl_to_tmdb

    profile = TasteProfile(genre_scores={18: 1.0}, country_scores={"US": 1.0})
    for simkl_item in (
        {"ids": {"tmdb": 1}, "ratings": {"simkl": {"rating": 7.9, "votes": 1200}}, "year": 2019, "rank": 40},
        {"ids": {"tmdb": 2}, "ratings": {"simkl": {"rating": None, "votes": None}}},
        {"ids": {"tmdb": 3}},
    ):
        candidate = normalize_simkl_to_tmdb(simkl_item, "movie")
        score = RecommendationScoring.calculate_final_score(candidate, profile, ProfileScorer(), "movie")
        assert 0.0 <= score <= 1.0

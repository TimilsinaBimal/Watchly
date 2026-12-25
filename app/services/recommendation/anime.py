import asyncio
from typing import Any

from app.core.settings import UserSettings
from app.models.profile import TasteProfile
from app.services.profile.scorer import ProfileScorer
from app.services.recommendation.digital_release import drop_unreleased_movies
from app.services.recommendation.filtering import (
    RecommendationFiltering,
    apply_discover_filters,
    filter_by_genres,
    filter_watched_by_imdb,
)
from app.services.recommendation.metadata import RecommendationMetadata
from app.services.recommendation.scoring import RecommendationScoring
from app.services.recommendation.utils import content_type_to_mtype
from app.services.tmdb.service import TMDBService

ANIMATION_GENRE_ID = 16
DISCOVER_PAGES = (1, 2, 3, 4, 5)


class AnimeService:
    """Japanese animation, ranked by the taste profile.

    TMDB has no anime type; origin country JP plus the Animation genre is the
    usual way to select it on /discover.
    """

    def __init__(self, tmdb_service: TMDBService, user_settings: UserSettings):
        self.tmdb_service = tmdb_service
        self.user_settings = user_settings
        self.scorer = ProfileScorer()

    async def get_anime_picks(
        self,
        profile: TasteProfile | None,
        content_type: str,
        watched_tmdb: set[int],
        watched_imdb: set[str],
        limit: int,
    ) -> list[dict[str, Any]]:
        mtype = content_type_to_mtype(content_type)
        params = apply_discover_filters(
            {
                "with_genres": str(ANIMATION_GENRE_ID),
                "with_origin_country": "JP",
                "sort_by": RecommendationFiltering.get_sort_by_preference(self.user_settings),
            },
            self.user_settings,
        )
        # A failed page raises: a row built from the pages that did answer would be
        # cached as if it were the full one.
        pages = await asyncio.gather(*(self.tmdb_service.get_discover(mtype, page=p, **params) for p in DISCOVER_PAGES))
        candidates = {item["id"]: item for page in pages for item in page.get("results", [])}

        # Excluding Animation keeps it out of the other rows; in this one it would
        # leave nothing, and the user switched the row on.
        excluded_ids = [
            genre_id
            for genre_id in RecommendationFiltering.get_excluded_genre_ids(self.user_settings, content_type)
            if genre_id != ANIMATION_GENRE_ID
        ]
        filtered = filter_by_genres(list(candidates.values()), watched_tmdb, excluded_ids)
        filtered = await drop_unreleased_movies(filtered, self.tmdb_service, self.user_settings, content_type)

        if profile:
            filtered.sort(
                key=lambda item: RecommendationScoring.calculate_final_score(item, profile, self.scorer, mtype),
                reverse=True,
            )

        # Most watched titles are known by IMDb id only, which a candidate has just
        # after enrichment, and the profile ranks titles like them first. So enrich a
        # row's worth at a time until the row is full, not one fixed slice.
        picks: list[dict[str, Any]] = []
        for start in range(0, len(filtered), limit):
            enriched = await RecommendationMetadata.fetch_batch(
                self.tmdb_service, filtered[start : start + limit], content_type, user_settings=self.user_settings
            )
            picks += filter_watched_by_imdb(enriched, watched_imdb)
            if len(picks) >= limit:
                break
        return picks[:limit]

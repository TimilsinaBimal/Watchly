import asyncio
import random
from datetime import date
from typing import Any

from loguru import logger

from app.core.security import error_text
from app.core.settings import UserSettings
from app.models.library import LibraryCollection
from app.models.profile import ScoredItem, TasteProfile
from app.services.profile.sampling import sample_items
from app.services.profile.scoring import ScoringService
from app.services.recommendation.filtering import (
    RecommendationFiltering,
    apply_discover_filters,
    filter_items_by_settings,
    origin_country_params,
)
from app.services.recommendation.utils import resolve_tmdb_id
from app.services.simkl import simkl_service
from app.services.tmdb.service import TMDBService


def _era_to_year_start(era: str) -> int | None:
    """Convert era bucket to starting year."""
    era_map = {
        "pre-1970s": 1950,
        "1970s": 1970,
        "1980s": 1980,
        "1990s": 1990,
        "2000s": 2000,
        "2010s": 2010,
        "2020s": 2020,
    }
    return era_map.get(era)


SEED_COUNT = 15
# Every watched title scores about 18 before recency adds up to 30, so a draw
# weighted by the plain score is close to uniform. Squared, a title from this
# week is drawn about six times as often as one from three years ago; on a
# 3-year unrated library about half the seeds are then under a year old.
SEED_WEIGHT_POWER = 2


class CandidateFetcher:
    """Fetches recommendation candidates from multiple sources (TMDB, Simkl, Discover)."""

    def __init__(
        self,
        tmdb_service: TMDBService,
        user_settings: UserSettings | None = None,
        scoring_service: ScoringService | None = None,
    ):
        self.tmdb_service = tmdb_service
        self.user_settings = user_settings
        self.scoring_service = scoring_service or ScoringService()

    def seed_items(self, library_items: LibraryCollection, content_type: str) -> list[ScoredItem]:
        """The library titles whose recommendations feed Top Picks.

        With the default taste memory these are the strongest titles. In a library
        with no ratings or rewatches that is just the most recent ones, whatever the
        decay, so a longer memory draws them at random, weighted by score, instead.
        """
        if not self.user_settings or self.user_settings.taste_memory == "recent":
            return sample_items(library_items, content_type, self.scoring_service, max_items=SEED_COUNT)

        unique = {item.id: item for item in library_items.all_items() if item.type == content_type and item.id}
        scored = [self.scoring_service.process_item(item) for item in unique.values()]
        # Weighted draw without replacement (Efraimidis-Spirakis): the largest
        # u ** (1 / weight) keys are a sample with probability proportional to weight.
        scored.sort(key=lambda s: random.random() ** (1 / max(s.score, 1.0) ** SEED_WEIGHT_POWER), reverse=True)
        return scored[:SEED_COUNT]

    async def fetch_recommendations_from_top_items(
        self,
        library_items: LibraryCollection,
        content_type: str,
        mtype: str,
    ) -> list[dict[str, Any]]:
        """Fetch recommendations from top items (loved/watched/liked/added)."""
        top_items = self.seed_items(library_items, content_type)

        candidates = []
        tmdb_ids = await asyncio.gather(
            *(resolve_tmdb_id(item.item.id, self.tmdb_service) for item in top_items if item.item.id)
        )
        tasks = [self.tmdb_service.get_recommendations(tmdb_id, mtype, page=1) for tmdb_id in tmdb_ids if tmdb_id]

        logger.debug(f"Fetching recommendations from {len(tasks)} top library items")
        results = await asyncio.gather(*tasks, return_exceptions=True)

        failed_count = 0
        for res in results:
            if isinstance(res, Exception):
                failed_count += 1
                logger.debug(f"Recommendation fetch failed: {res}")
                continue
            candidates.extend(res.get("results", []))

        if failed_count > 0:
            logger.debug(f"{failed_count}/{len(tasks)} recommendation fetches failed (expected for items with no recs)")
        logger.debug(f"Fetched {len(candidates)} candidates from top items")

        return candidates

    async def fetch_simkl_recommendations(
        self,
        library_items: LibraryCollection,
        content_type: str,
        mtype: str,
    ) -> list[dict[str, Any]]:
        """Fetch recommendations from Simkl for top library items."""
        simkl_api_key = self.user_settings.simkl_api_key if self.user_settings else None
        if not simkl_api_key:
            logger.warning("Simkl API key not found, skipping Simkl recommendations")
            return []

        top_items = self.seed_items(library_items, content_type)

        imdb_ids = []
        for scored_item in top_items:
            item_id = scored_item.item.id
            if item_id and item_id.startswith("tt"):
                imdb_ids.append(item_id)

        if not imdb_ids:
            logger.warning("No valid IMDB IDs found for Simkl recommendations")
            return []

        logger.debug(f"Fetching Simkl recommendations for {len(imdb_ids)} items")

        year_min = getattr(self.user_settings, "year_min", None)
        year_max = getattr(self.user_settings, "year_max", None)

        try:
            candidates = await simkl_service.get_recommendations_batch(
                imdb_ids,
                mtype,
                simkl_api_key,
                max_per_item=8,
                year_min=year_min,
                year_max=year_max,
            )
        except Exception as e:
            logger.error(f"Error fetching Simkl recommendations: {e}")
            return []

        logger.debug(f"Fetched {len(candidates)} candidates from Simkl")
        return candidates

    def _add_discover_task(self, tasks: list, mtype: str, without_genres: str | None, **kwargs: Any) -> None:
        """Add a discover task to the list of tasks with default parameters."""
        sort_by = RecommendationFiltering.get_sort_by_preference(self.user_settings)
        params = {
            "sort_by": sort_by,
            **kwargs,
        }
        if without_genres:
            params["without_genres"] = without_genres

        params = apply_discover_filters(params, self.user_settings)
        tasks.append(self.tmdb_service.get_discover(mtype, **params))

    async def fetch_discover_with_profile(
        self, profile: TasteProfile, content_type: str, mtype: str
    ) -> list[dict[str, Any]]:
        """Fetch discover results using profile features."""
        excluded_genre_ids = RecommendationFiltering.get_excluded_genre_ids(self.user_settings, content_type)
        without_genres = "|".join(str(g) for g in excluded_genre_ids) if excluded_genre_ids else None

        logger.debug(f"Excluded genres for {content_type}: {excluded_genre_ids}")

        top_genres = profile.get_top_genres(limit=5)
        top_keywords = profile.get_top_keywords(limit=5)
        top_directors = profile.get_top_directors(limit=3)
        top_cast = profile.get_top_cast(limit=5)
        top_eras = profile.get_top_eras(limit=2)
        top_countries = profile.get_top_countries(limit=5)

        candidates = []
        tasks = []

        if top_genres:
            genre_ids = [g[0] for g in top_genres]
            self._add_discover_task(
                tasks,
                mtype,
                without_genres,
                with_genres="|".join(str(g) for g in genre_ids),
                page=1,
            )

        if top_keywords:
            keyword_ids = [k[0] for k in top_keywords]
            for page in range(1, 3):
                self._add_discover_task(
                    tasks,
                    mtype,
                    without_genres,
                    with_keywords="|".join(str(k) for k in keyword_ids),
                    page=page,
                )

        if top_directors:
            director_ids = [d[0] for d in top_directors]
            self._add_discover_task(
                tasks,
                mtype,
                without_genres,
                with_crew="|".join(str(d) for d in director_ids),
                page=1,
            )

        if top_cast:
            cast_ids = [c[0] for c in top_cast]
            self._add_discover_task(
                tasks,
                mtype,
                without_genres,
                with_cast="|".join(str(c) for c in cast_ids),
                page=1,
            )

        if top_eras:
            era = top_eras[0][0]
            year_start = _era_to_year_start(era)
            if year_start:
                prefix = "first_air_date" if mtype == "tv" else "primary_release_date"
                lte_prefix = (
                    date.today().isoformat() if year_start + 9 > date.today().year else f"{year_start + 9}-12-31"
                )
                params = {
                    f"{prefix}.gte": f"{year_start}-01-01",
                    f"{prefix}.lte": lte_prefix,
                    "page": 1,
                }
                self._add_discover_task(tasks, mtype, without_genres, **params)

        # Under a country restriction every query above is already limited to the
        # allowed countries, and this one would ask for the profile's instead.
        if top_countries and not origin_country_params(self.user_settings):
            country_codes = [c[0] for c in top_countries]
            params = {
                "with_origin_country": "|".join(country_codes),
                "page": 1,
            }
            self._add_discover_task(tasks, mtype, without_genres, **params)

        logger.debug(f"Fetching {len(tasks)} discover queries with profile features")
        results = await asyncio.gather(*tasks, return_exceptions=True)

        failed_count = 0
        for res in results:
            if isinstance(res, Exception):
                failed_count += 1
                logger.warning(f"Discover query failed: {error_text(res)}")
                continue
            candidates.extend(res.get("results", []))

        if failed_count > 0:
            logger.warning(f"{failed_count}/{len(tasks)} discover queries failed")
        logger.debug(f"Fetched {len(candidates)} candidates from discover")

        return candidates

    async def fetch_all_candidates(
        self,
        profile: TasteProfile,
        library_items: LibraryCollection,
        content_type: str,
        mtype: str,
    ) -> dict[int, dict[str, Any]]:
        """Fetch and merge candidates from all sources, deduped by TMDB ID."""
        all_candidates: dict[int, dict[str, Any]] = {}

        # 1. Fetch recommendations from top items
        simkl_api_key = self.user_settings.simkl_api_key if self.user_settings else None
        if origin_country_params(self.user_settings):
            # Neither source can be asked for a country, and a movie's origin country
            # is not in a compact result to filter on afterwards.
            logger.debug("Country restriction set: top picks use discover only")
            rec_candidates = []
        elif simkl_api_key:
            rec_candidates = await self.fetch_simkl_recommendations(library_items, content_type, mtype)
            if not rec_candidates:
                logger.debug("Simkl returned no results, falling back to TMDB")
                rec_candidates = await self.fetch_recommendations_from_top_items(library_items, content_type, mtype)
                rec_candidates = filter_items_by_settings(rec_candidates, self.user_settings)
        else:
            rec_candidates = await self.fetch_recommendations_from_top_items(library_items, content_type, mtype)
            rec_candidates = filter_items_by_settings(rec_candidates, self.user_settings)

        for item in rec_candidates:
            if item.get("id"):
                all_candidates[item["id"]] = item

        # 2. Fetch discover with profile features
        discover_candidates = await self.fetch_discover_with_profile(profile, content_type, mtype)
        discover_candidates = filter_items_by_settings(discover_candidates, self.user_settings)
        for item in discover_candidates:
            if item.get("id"):
                all_candidates[item["id"]] = item

        return all_candidates

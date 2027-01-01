import asyncio
from typing import Any

import httpx

from app.core.settings import TasteMemory, UserSettings
from app.models.library import LibraryCollection, StremioLibraryItem
from app.services import cowatch as cowatch_index
from app.services.profile.sampling import sample_items
from app.services.profile.scoring import ScoringService
from app.services.recommendation.digital_release import drop_unreleased_movies
from app.services.recommendation.filtering import RecommendationFiltering, filter_items_by_settings
from app.services.recommendation.metadata import RecommendationMetadata
from app.services.recommendation.utils import content_type_to_mtype, resolve_tmdb_id
from app.services.tmdb.service import TMDBService
from app.services.user_cache import user_cache

SEED_COUNT = 30
# Candidates looked up on TMDB per build: two rows' worth, so genre, year and
# watched filters still leave a full row.
POOL_SIZE = 40
# Below this the manifest leaves the row out: a shelf of three titles reads as broken.
MIN_ROW_TITLES = 10


async def ranked_ids(
    kind: str,
    library_items: LibraryCollection,
    content_type: str,
    taste_memory: TasteMemory,
    watched_imdb: set[str],
) -> list[str]:
    """Unwatched titles other accounts hold alongside this user's, best supported first."""
    typed = library_items.for_type(content_type)
    buckets = user_cache.bucket_map(typed)

    def counted(items: list[StremioLibraryItem]) -> list[StremioLibraryItem]:
        return [item for item in items if cowatch_index.counted(kind, buckets[item.id])]

    seeds = LibraryCollection(
        loved=counted(typed.loved), liked=counted(typed.liked), watched=counted(typed.watched), source=typed.source
    )
    sampled = sample_items(seeds, content_type, ScoringService(taste_memory), max_items=SEED_COUNT)
    support = await cowatch_index.neighbours(kind, content_type, [s.item.id for s in sampled])
    return sorted((title for title in support if title not in watched_imdb), key=support.__getitem__, reverse=True)


class CowatchService:
    """Titles that accounts with the same history also watched or loved.

    Ranked by the co-watch counts alone. The taste profile is left out on
    purpose: every other row already ranks by it, and this one exists to surface
    what the profile would not.
    """

    def __init__(self, tmdb_service: TMDBService, user_settings: UserSettings):
        self.tmdb_service = tmdb_service
        self.user_settings = user_settings

    async def get_picks(
        self,
        kind: str,
        library_items: LibraryCollection,
        content_type: str,
        watched_imdb: set[str],
        limit: int,
    ) -> list[dict[str, Any]]:
        ranked = await ranked_ids(kind, library_items, content_type, self.user_settings.taste_memory, watched_imdb)
        imdb_ids = ranked[:POOL_SIZE]
        tmdb_ids = await asyncio.gather(*(resolve_tmdb_id(imdb_id, self.tmdb_service) for imdb_id in imdb_ids))
        # The lookup answers None for a title TMDB does not know and for a lookup
        # that failed alike. A few unknown ids are normal; a quarter of them is
        # TMDB failing, and that row must not be cached as the full one.
        unresolved = tmdb_ids.count(None)
        if unresolved * 4 > len(imdb_ids):
            raise RuntimeError(f"TMDB id lookup failed for {unresolved} of {len(imdb_ids)} co-watch titles")

        mtype = content_type_to_mtype(content_type)
        fetch = self.tmdb_service.get_movie_details if mtype == "movie" else self.tmdb_service.get_tv_details
        details_list = await asyncio.gather(
            *(fetch(tmdb_id) for tmdb_id in tmdb_ids if tmdb_id), return_exceptions=True
        )

        excluded = set(RecommendationFiltering.get_excluded_genre_ids(self.user_settings, content_type))
        candidates = []
        for details in details_list:
            if isinstance(details, httpx.HTTPStatusError) and details.response.status_code == 404:
                continue
            # Anything but a title TMDB has dropped fails the build: a row made of
            # the lookups that did answer would be cached as if it were the full one.
            if isinstance(details, BaseException):
                raise details
            # The index is built from whatever accounts hold, which includes titles
            # TMDB flags as adult; they never belong on a shared-taste shelf.
            if not details or details.get("adult"):
                continue
            # A copy: the details dict is the alru_cache entry. Full details carry
            # `genres`, the filters read `genre_ids`.
            item = {**details, "genre_ids": [g["id"] for g in details.get("genres", [])]}
            if not excluded.intersection(item["genre_ids"]):
                candidates.append(item)

        # No quality band: the co-watch count is the quality signal here, and the
        # TMDB vote floors would cut the niche titles this row is for.
        candidates = filter_items_by_settings(candidates, self.user_settings, apply_quality_band=False)
        candidates = await drop_unreleased_movies(candidates, self.tmdb_service, self.user_settings, content_type)
        return await RecommendationMetadata.fetch_row(
            self.tmdb_service, candidates, content_type, self.user_settings, watched_imdb, limit
        )

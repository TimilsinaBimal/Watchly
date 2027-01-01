import asyncio
from typing import Any

import httpx
from loguru import logger

from app.core.constants import DEFAULT_CONCURRENCY_LIMIT
from app.services.poster_ratings.factory import PosterProvider, poster_ratings_factory
from app.services.recommendation.filtering import filter_watched_by_imdb


class RecommendationMetadata:
    """
    Handles fetching and formatting metadata for Stremio.
    """

    @staticmethod
    def extract_year(item: dict[str, Any]) -> int | None:
        """Extract year from TMDB item."""
        date_str = item.get("release_date") or item.get("first_air_date")
        if not date_str:
            ri = item.get("releaseInfo")
            if isinstance(ri, str) and len(ri) >= 4 and ri[:4].isdigit():
                return int(ri[:4])
            return None
        try:
            return int(date_str[:4])
        except Exception:
            return None

    @classmethod
    async def format_for_stremio(
        cls, details: dict[str, Any], media_type: str, user_settings: Any = None, logo_url: str | None = None
    ) -> dict[str, Any] | None:
        """Format TMDB details into Stremio metadata object."""
        external_ids = details.get("external_ids", {})
        imdb_id = external_ids.get("imdb_id")
        tmdb_id_raw = details.get("id")

        if imdb_id:
            stremio_id = imdb_id
        elif tmdb_id_raw:
            stremio_id = f"tmdb:{tmdb_id_raw}"
        else:
            return None

        title = details.get("title") or details.get("name")
        if not title:
            return None

        # Base Fields
        genres_full = details.get("genres", []) or []
        release_date = details.get("release_date") or details.get("first_air_date") or ""

        stremio_type = "series" if media_type in ["tv", "series"] else "movie"
        meta_data = {
            "id": stremio_id,
            "imdb_id": imdb_id,
            "type": stremio_type,
            "name": title,
            "poster": cls._get_poster_url(details, stremio_id, user_settings, stremio_type),
            "background": cls._get_backdrop_url(details),
            "description": details.get("overview"),
            "releaseInfo": release_date[:4] if release_date else None,
            "imdbRating": str(details.get("vote_average", "")),
            "genres": [g.get("name") for g in genres_full if isinstance(g, dict)],
            "vote_average": details.get("vote_average"),
            "vote_count": details.get("vote_count"),
            "popularity": details.get("popularity"),
            "original_language": details.get("original_language"),
            "_external_ids": external_ids,
            "_tmdb_id": tmdb_id_raw,
            "genre_ids": [g.get("id") for g in genres_full if isinstance(g, dict) and g.get("id") is not None],
        }
        if logo_url:
            meta_data["logo"] = logo_url

        # Extensions
        runtime_str = cls._extract_runtime_string(details)
        if runtime_str:
            meta_data["runtime"] = runtime_str

        if media_type == "movie":
            coll = details.get("belongs_to_collection")
            if isinstance(coll, dict):
                meta_data["_collection_id"] = coll.get("id")

        # Cast & Crew
        cast = details.get("credits", {}).get("cast", []) or []
        meta_data["_top_cast_ids"] = [c.get("id") for c in cast[:3] if isinstance(c, dict) and c.get("id")]

        # Keywords & Credits for similarity re-ranking
        if details.get("keywords"):
            meta_data["keywords"] = details.get("keywords")
        if details.get("credits"):
            meta_data["credits"] = details.get("credits")

        return meta_data

    @staticmethod
    def _get_poster_url(details: dict, item_id: str, user_settings: Any, media_type: str) -> str | None:
        """Resolve poster URL using poster rating provider if configured, otherwise TMDB."""
        path = details.get("poster_path")
        poster_url = f"https://image.tmdb.org/t/p/w500{path}"

        poster_rating = getattr(user_settings, "poster_rating", None)
        if poster_rating and (poster_rating.api_key or poster_rating.url_template):
            try:
                provider_enum = PosterProvider(poster_rating.provider)
                custom_url = poster_ratings_factory.get_poster_url(
                    provider_enum,
                    poster_rating.api_key,
                    "imdb",
                    item_id,
                    fallback=poster_url,
                    url_template=poster_rating.url_template,
                    language=user_settings.language,
                    media_type=media_type,
                )
                # A custom template returns None for TMDB-only items; keep TMDB poster then.
                if custom_url:
                    poster_url = custom_url
            except ValueError as e:
                logger.warning(f"Error getting poster URL for item ID {item_id}: {e}")

        return poster_url

    @staticmethod
    def _get_backdrop_url(details: dict) -> str | None:
        """Construct full TMDB backdrop URL."""
        path = details.get("backdrop_path")
        return f"https://image.tmdb.org/t/p/original{path}" if path else None

    @staticmethod
    def _extract_runtime_string(details: dict) -> str | None:
        """Extract and format runtime from either movie or TV format."""
        runtime = details.get("runtime")
        if not runtime and details.get("episode_run_time"):
            runtime = details.get("episode_run_time")[0]
        return f"{runtime} min" if runtime else None

    @classmethod
    async def fetch_batch(
        cls,
        tmdb_service: Any,
        items: list[dict[str, Any]],
        media_type: str,
        user_settings: Any = None,
    ) -> list[dict[str, Any]]:
        """Fetch details for a batch of items in parallel with target-based short-circuiting."""
        final_results = []
        valid_items = [it for it in items if it.get("id")]
        query_type = "movie" if media_type == "movie" else "tv"
        sem = asyncio.Semaphore(DEFAULT_CONCURRENCY_LIMIT)

        failures = 0

        async def _fetch_one(tid: int):
            nonlocal failures
            async with sem:
                try:
                    if query_type == "movie":
                        return await tmdb_service.get_movie_details(tid)
                    return await tmdb_service.get_tv_details(tid)
                except httpx.HTTPError as e:
                    # A 404 is a title TMDB dropped; anything else is TMDB failing.
                    if not (isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 404):
                        failures += 1
                    return None

        details_list = [d for d in await asyncio.gather(*(_fetch_one(it["id"]) for it in valid_items)) if d]
        # Callers cache what comes back as a fresh row for a day, so a batch that
        # mostly failed must not come back as a short one.
        if failures * 4 > len(valid_items):
            raise RuntimeError(f"TMDB details failed for {failures} of {len(valid_items)} titles")
        if failures:
            logger.warning(f"TMDB details failed for {failures} of {len(valid_items)} titles; row built without them")

        language = getattr(user_settings, "language", None) or "en-US"
        mt = "movie" if media_type == "movie" else "tv"

        async def _images_one(d: dict[str, Any]) -> dict[str, str]:
            async with sem:
                try:
                    return await tmdb_service.get_images_for_title(mt, d["id"], language=language)
                except Exception:
                    return {}

        successful_details = [d for d in details_list if d]
        image_tasks = [_images_one(d) for d in successful_details]
        images_list = await asyncio.gather(*image_tasks, return_exceptions=True)

        format_task = []
        for details, imgs in zip(successful_details, images_list):
            logo_url = None
            if isinstance(imgs, dict):
                logo_url = imgs.get("logo") or None
            format_task.append(cls.format_for_stremio(details, media_type, user_settings, logo_url=logo_url))

        formatted_list = await asyncio.gather(*format_task, return_exceptions=True)

        for formatted in formatted_list:
            if isinstance(formatted, Exception):
                logger.warning(f"Error formatting metadata: {formatted}")
                continue
            if formatted:
                final_results.append(formatted)

        return final_results

    @classmethod
    async def fetch_row(
        cls,
        tmdb_service: Any,
        ranked: list[dict[str, Any]],
        media_type: str,
        user_settings: Any,
        watched_imdb: set[str],
        limit: int,
    ) -> list[dict[str, Any]]:
        """The first `limit` unwatched titles of a ranked candidate list, enriched.

        Enrichment is two TMDB calls per title, so it runs a row's worth at a time
        and stops once the row is full. One fixed slice isn't enough: most watched
        titles are known by IMDb id only, which a candidate has just after
        enrichment, and a profile ranks titles like them first.
        """
        row: list[dict[str, Any]] = []
        for start in range(0, len(ranked), limit):
            enriched = await cls.fetch_batch(
                tmdb_service, ranked[start : start + limit], media_type, user_settings=user_settings
            )
            row += filter_watched_by_imdb(enriched, watched_imdb)
            if len(row) >= limit:
                break
        return row[:limit]

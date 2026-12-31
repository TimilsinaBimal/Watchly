import asyncio
from typing import Any

from loguru import logger

from app.core.base_client import BaseClient
from app.core.config import settings
from app.core.version import __version__
from app.models.history import WatchHistory, WatchHistoryItem, parse_iso_datetime

# Trakt's own maximum page size, so this is the fewest requests possible.
HISTORY_PAGE_LIMIT = 100
# Backstop against a pagination contract change turning the loop endless. 100
# pages is 10k titles — far past any real library.
MAX_HISTORY_PAGES = 100


class TraktService:
    """Service for interacting with the Trakt API."""

    BASE_URL = "https://api.trakt.tv"
    # Tokens are issued by the sign-in host, not the API host.
    TOKEN_URL = "https://auth.trakt.tv/oauth/token"

    def __init__(self):
        self.client = BaseClient(
            base_url=self.BASE_URL,
            timeout=15.0,
            max_retries=3,
            # Trakt asks every client to name itself and may block one that does not.
            headers={"User-Agent": f"Watchly/{__version__}"},
        )

    async def close(self) -> None:
        await self.client.close()

    def _headers(self, access_token: str) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "trakt-api-version": "2",
            "trakt-api-key": settings.TRAKT_CLIENT_ID or "",
            "Authorization": f"Bearer {access_token}",
        }

    async def get_user_info(self, access_token: str) -> dict[str, Any]:
        """GET /users/me - validate token and get username."""
        return await self.client.get("/users/me", headers=self._headers(access_token))

    @staticmethod
    def _client_credentials() -> dict[str, str]:
        # PKCE-mode Trakt apps are issued no secret; client_secret is optional on /oauth/token.
        creds = {"client_id": settings.TRAKT_CLIENT_ID or ""}
        if settings.TRAKT_CLIENT_SECRET:
            creds["client_secret"] = settings.TRAKT_CLIENT_SECRET
        return creds

    # Token POSTs get one attempt: a retry after a timeout the server did act on would
    # present a code or refresh token that is already spent, and Trakt answers that
    # with invalid_grant, which clears the stored credential.
    async def exchange_code(self, code: str, redirect_uri: str, code_verifier: str) -> dict[str, Any]:
        """Exchange authorization code for tokens."""
        return await self.client.post(
            self.TOKEN_URL,
            max_tries=1,
            json={
                "code": code,
                "code_verifier": code_verifier,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
                **self._client_credentials(),
            },
        )

    async def refresh_token(self, refresh_token: str, redirect_uri: str) -> dict[str, Any]:
        """Refresh expired Trakt access token."""
        return await self.client.post(
            self.TOKEN_URL,
            max_tries=1,
            json={
                "refresh_token": refresh_token,
                "redirect_uri": redirect_uri,
                "grant_type": "refresh_token",
                **self._client_credentials(),
            },
        )

    async def _get_all_pages(self, url: str, headers: dict[str, str]) -> list[dict[str, Any]]:
        """Fetch every page of a Trakt list endpoint.

        Without explicit paging we only ever received Trakt's first page, so a
        history longer than one page was silently truncated — which also truncated
        the already-watched exclusion set, letting watched titles come back as
        recommendations.

        Safe for Trakt's unpaginated endpoints too: they ignore the page params and
        return the lot, so the "exactly one full page" test fails and the loop stops
        after a single request.
        """
        items: list[dict[str, Any]] = []
        for page in range(1, MAX_HISTORY_PAGES + 1):
            batch = self._safe_list(
                await self.client.get(url, params={"page": page, "limit": HISTORY_PAGE_LIMIT}, headers=headers)
            )
            items.extend(batch)
            if len(batch) != HISTORY_PAGE_LIMIT:
                return items

        logger.warning(f"Trakt {url}: stopped at the {MAX_HISTORY_PAGES}-page cap with {len(items)} items")
        return items

    async def get_history(self, access_token: str) -> WatchHistory:
        """Fetch watched + rated items, return as WatchHistory."""
        headers = self._headers(access_token)

        # A failed endpoint raises rather than degrading to an empty list: an empty
        # history looks like a user who has watched nothing, and the callers cache it
        # as the user's library.
        watched_movies, watched_shows, rated_movies, rated_shows = await asyncio.gather(
            self._get_all_pages("/users/me/watched/movies", headers),
            self._get_all_pages("/users/me/watched/shows", headers),
            self._get_all_pages("/users/me/ratings/movies", headers),
            self._get_all_pages("/users/me/ratings/shows", headers),
        )

        # Build rating lookup: imdb_id -> rating (1-10)
        ratings: dict[str, float] = {}
        for item in rated_movies + rated_shows:
            media = item.get("movie") or item.get("show") or {}
            imdb_id = media.get("ids", {}).get("imdb")
            if imdb_id and item.get("rating"):
                ratings[imdb_id] = float(item["rating"])

        # Convert watched items to WatchHistoryItem
        items: list[WatchHistoryItem] = []
        seen_ids: set[str] = set()

        for entry in watched_movies:
            movie = entry.get("movie", {})
            imdb_id = movie.get("ids", {}).get("imdb")
            if not imdb_id or imdb_id in seen_ids:
                continue
            seen_ids.add(imdb_id)
            items.append(
                WatchHistoryItem(
                    imdb_id=imdb_id,
                    type="movie",
                    name=movie.get("title", ""),
                    rating=ratings.get(imdb_id),
                    watch_count=entry.get("plays", 1),
                    completion=1.0,
                    last_watched=parse_iso_datetime(entry.get("last_watched_at")),
                    source="trakt",
                )
            )

        for entry in watched_shows:
            show = entry.get("show", {})
            imdb_id = show.get("ids", {}).get("imdb")
            if not imdb_id or imdb_id in seen_ids:
                continue
            seen_ids.add(imdb_id)
            items.append(
                WatchHistoryItem(
                    imdb_id=imdb_id,
                    type="series",
                    name=show.get("title", ""),
                    rating=ratings.get(imdb_id),
                    # A show's plays sum its episode plays, so two watched episodes
                    # would pass the >=2 rewatch-as-loved proxy. Same as Simkl.
                    watch_count=1,
                    completion=1.0,
                    last_watched=parse_iso_datetime(entry.get("last_watched_at")),
                    source="trakt",
                )
            )

        # Add rated-but-not-watched items (user rated without watching on Trakt)
        for item in rated_movies + rated_shows:
            media = item.get("movie") or item.get("show") or {}
            imdb_id = media.get("ids", {}).get("imdb")
            if not imdb_id or imdb_id in seen_ids:
                continue
            seen_ids.add(imdb_id)
            mtype = "movie" if "movie" in item else "series"
            items.append(
                WatchHistoryItem(
                    imdb_id=imdb_id,
                    type=mtype,
                    name=media.get("title", ""),
                    rating=float(item.get("rating", 0)),
                    watch_count=0,
                    completion=0.0,
                    last_watched=parse_iso_datetime(item.get("rated_at")),
                    source="trakt",
                )
            )

        logger.info(f"Trakt history: {len(items)} items ({len(ratings)} rated)")
        return WatchHistory(items=items, source="trakt")

    @staticmethod
    def _safe_list(result) -> list:
        # BaseClient returns dict for JSON objects; Trakt list endpoints return
        # arrays which BaseClient parses to list — but its type is annotated as
        # dict. Accept either shape defensively.
        return result if isinstance(result, list) else []


trakt_service = TraktService()

import asyncio
import copy
import time
from typing import Any

import httpx
from loguru import logger

from app.core.config import settings
from app.core.constants import NUVIO_REFRESH_LOCK_KEY, SIMKL_REFRESH_LOCK_KEY, TRAKT_REFRESH_LOCK_KEY
from app.core.security import redact_token
from app.core.settings import TasteMemory, UserSettings, resolve_tmdb_api_key
from app.models.history import WatchHistory
from app.models.library import LibraryCollection
from app.models.profile import TasteProfile
from app.services.mdblist import mdblist_service
from app.services.nuvio import nuvio_service
from app.services.profile.builder import ProfileBuilder
from app.services.profile.constants import TASTE_MEMORY_DAYS
from app.services.profile.sampling import sample_items
from app.services.profile.scoring import ScoringService
from app.services.profile.vectorizer import ItemVectorizer
from app.services.recommendation.filtering import RecommendationFiltering
from app.services.redis_service import redis_service
from app.services.scrob import scrob_service
from app.services.simkl import simkl_service
from app.services.stremio.library import stremio_library_to_watch_history, watch_history_to_library_collection
from app.services.tmdb.service import get_tmdb_service
from app.services.token_store import token_store
from app.services.trakt import trakt_service
from app.services.user_cache import user_cache


class ProfileService:
    """Builds, updates, caches, and exposes user taste profiles."""

    def __init__(self, language: str = "en-US", tmdb_api_key: str | None = None, taste_memory: TasteMemory = "recent"):
        self.scoring_service = ScoringService(taste_memory)
        tmdb_service = get_tmdb_service(language=language, api_key=tmdb_api_key)
        vectorizer = ItemVectorizer(tmdb_service)
        self.builder = ProfileBuilder(vectorizer, TASTE_MEMORY_DAYS[taste_memory])

    async def build_profile_from_library(
        self,
        library_items: LibraryCollection,
        content_type: str,
        stremio_service: Any = None,
        auth_key: str | None = None,
    ) -> tuple[TasteProfile | None, set[int], set[str]]:
        """Build taste profile from library items and get watched sets."""
        watched_imdb, watched_tmdb = await RecommendationFiltering.get_exclusion_sets(
            stremio_service, library_items, auth_key
        )

        typed = library_items.for_type(content_type)
        if typed.is_empty():
            return None, watched_tmdb, watched_imdb

        sampled = sample_items(typed, content_type, self.scoring_service)
        profile = await self.builder.build_profile(sampled, content_type=content_type)
        if profile is not None:
            profile.source = "stremio"
        return profile, watched_tmdb, watched_imdb

    @staticmethod
    def _is_legacy_profile(profile: TasteProfile) -> bool:
        """A cached profile whose shape predates a field the recs now rely on.

        Either case forces a full rebuild instead of an incremental update:
        - processed_items was lost, so we can't diff it against the library; or
        - creator scores exist but director_frequency/cast_frequency are empty.
          The new code populates a frequency entry for every creator it sees, so
          scores-without-frequency means the profile was cached before the field
          existed. The creators catalog filters on those counts, so serving the
          empty frequency view would silently blank the row.
        """
        if not profile.processed_items and (profile.genre_scores or profile.director_scores):
            return True
        has_creator_scores = profile.director_scores or profile.cast_scores
        return bool(has_creator_scores and not (profile.director_frequency or profile.cast_frequency))

    async def build_profile_incremental(
        self,
        library_items: LibraryCollection,
        content_type: str,
        token: str,
        stremio_service: Any = None,
        auth_key: str | None = None,
    ) -> tuple[TasteProfile | None, set[int], set[str]]:
        """Build profile incrementally if possible, fallback to full rebuild."""
        watched_imdb, watched_tmdb = await RecommendationFiltering.get_exclusion_sets(
            stremio_service, library_items, auth_key
        )

        typed = library_items.for_type(content_type)
        typed_items = typed.all_items()

        if not typed_items:
            return None, watched_tmdb, watched_imdb

        try:
            existing_profile = await user_cache.get_profile(token, content_type)
            plan, new_ids = await self._plan_build(token, content_type, typed, existing_profile)

            if plan == "reuse":
                return existing_profile, watched_tmdb, watched_imdb

            if plan == "incremental":
                logger.debug(
                    f"[{redact_token(token)}] {len(new_ids)} new items for {content_type}, updating incrementally"
                )
                sampled = sample_items(self._items_with_ids(typed, new_ids), content_type, self.scoring_service)
                if not sampled:
                    return existing_profile, watched_tmdb, watched_imdb

                updated_profile = await self.builder.update_profile_incrementally(
                    existing_profile, sampled, content_type=content_type
                )
                await user_cache.set_library_buckets(token, content_type, typed)
                return updated_profile, watched_tmdb, watched_imdb

        except Exception as e:
            logger.warning(f"[{redact_token(token)}] Incremental update failed, falling back to full rebuild: {e}")

        logger.debug(f"[{redact_token(token)}] Using full rebuild")
        profile, _, _ = await self.build_profile_from_library(library_items, content_type, stremio_service, auth_key)
        await user_cache.set_library_buckets(token, content_type, typed)
        return profile, watched_tmdb, watched_imdb

    async def _plan_build(
        self,
        token: str,
        content_type: str,
        typed: LibraryCollection,
        existing_profile: TasteProfile | None,
    ) -> tuple[str, set[str]]:
        """Decide between reusing, extending or rebuilding a cached profile.

        Returns (plan, new_item_ids) where plan is "reuse", "incremental" or "full".

        Scores accumulate additively, so an item already in the profile that has
        been removed or re-rated can't be corrected by adding more — those force a
        full rebuild. Only additions can be folded in.

        The decision is keyed on the profile's own processed_items rather than on
        the whole library, because sampling means the profile may hold a subset:
        changes to items it never scored can't invalidate it.
        """
        stored_buckets = await user_cache.get_library_buckets(token, content_type)
        if existing_profile is None or stored_buckets is None:
            return "full", set()

        if self._is_legacy_profile(existing_profile):
            logger.debug(f"[{redact_token(token)}] Legacy profile shape, falling back to full rebuild")
            return "full", set()

        current_buckets = user_cache.bucket_map(typed)
        for item_id in existing_profile.processed_items:
            if item_id not in current_buckets:
                logger.debug(f"[{redact_token(token)}] Scored item left the library, falling back to full rebuild")
                return "full", set()
            if stored_buckets.get(item_id) != current_buckets[item_id]:
                logger.debug(f"[{redact_token(token)}] Scored item was re-rated, falling back to full rebuild")
                return "full", set()

        new_ids = current_buckets.keys() - existing_profile.processed_items
        return ("incremental", set(new_ids)) if new_ids else ("reuse", set())

    @staticmethod
    def _items_with_ids(typed: LibraryCollection, ids: set[str]) -> LibraryCollection:
        """The subset of a collection whose items are in `ids`, buckets preserved."""
        return LibraryCollection(
            loved=[i for i in typed.loved if i.id in ids],
            liked=[i for i in typed.liked if i.id in ids],
            watched=[i for i in typed.watched if i.id in ids],
            added=[i for i in typed.added if i.id in ids],
            source=typed.source,
        )

    async def build_profile_from_watch_history(
        self,
        watch_history: WatchHistory,
        content_type: str,
        extra_exclusion_imdb: set[str] | None = None,
        source: str | None = None,
    ) -> tuple[TasteProfile | None, set[str]]:
        """Build taste profile from external watch history (Trakt/Simkl)."""
        collection = watch_history_to_library_collection(watch_history)
        profile = await self._build_from_collection(
            collection, content_type, source or watch_history.source or "stremio"
        )

        watched_imdb = watch_history.imdb_ids()
        if extra_exclusion_imdb:
            watched_imdb |= extra_exclusion_imdb

        return profile, watched_imdb

    async def _build_from_collection(
        self, collection: LibraryCollection, content_type: str, source: str
    ) -> TasteProfile | None:
        """Score and vectorise a library collection into a profile.

        The single build path for external sources. Every item is scored — unlike
        the Stremio path, which samples first — so the ratings a user connected
        Trakt or Simkl for all reach the profile.
        """
        typed_items = collection.for_type(content_type).all_items()
        if not typed_items:
            return None

        scored_items = [self.scoring_service.process_item(it) for it in typed_items]
        profile = await self.builder.build_profile(scored_items, content_type=content_type)
        if profile is not None:
            profile.source = source
        return profile

    async def build_and_cache_profile(
        self,
        token: str,
        content_type: str,
        library_items: LibraryCollection,
        stremio_service: Any = None,
        auth_key: str | None = None,
        user_settings: UserSettings | None = None,
    ) -> tuple[TasteProfile | None, set[int], set[str]]:
        """Build profile data and cache the profile and watched sets.

        Dispatches on user_settings.watch_history_source: uses Trakt or Simkl
        when the user connected those, otherwise the Stremio library.
        """
        source = user_settings.watch_history_source if user_settings else "stremio"

        # Drop a cached profile that was built from a different source than the
        # one the user has currently selected — otherwise switching sources in
        # the configure page silently keeps serving the old (wrong) profile.
        cached = await user_cache.get_profile(token, content_type)
        if cached and getattr(cached, "source", "stremio") != source:
            logger.info(
                f"[{redact_token(token)}] Cached profile source '{cached.source}' "
                f"!= requested '{source}'; invalidating before rebuild."
            )
            await user_cache.invalidate_profile(token, content_type)
            await user_cache.invalidate_watched_sets(token, content_type)

        if source in ("trakt", "simkl", "mdblist", "nuvio", "scrob"):
            profile, watched_tmdb, watched_imdb = await self._build_from_external_source(
                source, user_settings, content_type, library_items, token=token
            )
        else:
            profile, watched_tmdb, watched_imdb = await self.build_profile_incremental(
                library_items,
                content_type,
                token,
                stremio_service,
                auth_key,
            )

        await user_cache.set_profile_and_watched_sets(token, content_type, profile, watched_tmdb, watched_imdb)
        return profile, watched_tmdb, watched_imdb

    async def fetch_external_watch_history(
        self,
        source: str,
        user_settings: UserSettings | None,
        token: str | None = None,
    ) -> tuple[WatchHistory | None, bool, bool]:
        """Fetch watch history from Trakt or Simkl with token refresh + revoke handling.

        Returns (history, token_missing, token_revoked). On any non-auth failure
        history is None and both flags are False — caller decides whether to
        fall back. token_revoked=True implies the stored credential has been
        cleared from the user record by `_clear_revoked_token`.
        """
        watch_history: WatchHistory | None = None
        token_missing = False
        token_revoked = False

        if source == "trakt":
            if user_settings and user_settings.trakt_access_token:
                # Refresh proactively in the token's last day, then fetch.
                # On a 401 from get_history, attempt one reactive refresh + retry
                # before giving up — covers cases where expires_at was missing
                # or the server clock skewed past it.
                access_token, _ = await self._ensure_trakt_token_fresh(token, user_settings)

                try:
                    watch_history = await trakt_service.get_history(access_token)
                except httpx.HTTPStatusError as e:
                    if e.response.status_code == 401 and user_settings.trakt_refresh_token and token:
                        logger.info(f"[{redact_token(token)}] Trakt 401 on get_history; attempting reactive refresh.")
                        refreshed = await self._refresh_trakt_token(token, user_settings.trakt_refresh_token)
                        if refreshed:
                            try:
                                watch_history = await trakt_service.get_history(refreshed)
                            except httpx.HTTPStatusError as retry_e:
                                if retry_e.response.status_code in (401, 403):
                                    token_revoked = True
                                    logger.error(
                                        f"Trakt token still rejected after refresh (HTTP "
                                        f"{retry_e.response.status_code}). Clearing stored token."
                                    )
                                else:
                                    logger.error(
                                        f"Trakt history fetch failed after refresh (HTTP "
                                        f"{retry_e.response.status_code}: {retry_e})."
                                    )
                                watch_history = None
                        else:
                            # Not a revocation: the refresh can fail on a network error or
                            # because a concurrent request already spent this refresh token
                            # (Trakt rotates them), and that request has persisted the new pair.
                            logger.warning("Trakt refresh failed after 401; keeping stored token for this request.")
                    elif e.response.status_code in (401, 403):
                        token_revoked = True
                        logger.error(
                            f"Trakt token rejected (HTTP {e.response.status_code}). "
                            "Clearing stored token; user must reconnect Trakt."
                        )
                    else:
                        logger.error(
                            f"Trakt history fetch failed (HTTP {e.response.status_code}: {e}). "
                            "Falling back to Stremio library."
                        )
                        watch_history = None
                except Exception as e:
                    logger.error(
                        f"Trakt history fetch failed ({type(e).__name__}: {e}). Falling back to Stremio library."
                    )
                    watch_history = None
            else:
                token_missing = True
        elif source == "simkl":
            if user_settings and user_settings.simkl_access_token:
                watch_history, token_revoked = await self._fetch_simkl_history(token, user_settings)
            else:
                token_missing = True
        elif source == "mdblist":
            if user_settings and user_settings.mdblist_api_key:
                # The key is a query parameter, so neither the exception text nor the
                # request URL may reach the log: status code and exception type only.
                try:
                    watch_history = await mdblist_service.get_history(user_settings.mdblist_api_key)
                except httpx.HTTPStatusError as e:
                    if e.response.status_code in (401, 403):
                        token_revoked = True
                        logger.error(
                            f"MDBList key rejected (HTTP {e.response.status_code}). "
                            "Clearing stored key; user must reconnect MDBList."
                        )
                    else:
                        logger.error(
                            f"MDBList history fetch failed (HTTP {e.response.status_code}). "
                            "Falling back to Stremio library."
                        )
                except Exception as e:
                    logger.error(f"MDBList history fetch failed ({type(e).__name__}). Falling back to Stremio library.")
            else:
                token_missing = True
        elif source == "nuvio":
            if user_settings and user_settings.nuvio_access_token and user_settings.nuvio_profile_id:
                watch_history, token_revoked = await self._fetch_nuvio_history(token, user_settings)
            else:
                token_missing = True
        elif source == "scrob":
            if user_settings and user_settings.scrob_base_url and user_settings.scrob_api_key:
                tmdb_service = get_tmdb_service(api_key=resolve_tmdb_api_key(user_settings))
                try:
                    watch_history = await scrob_service.get_history(
                        user_settings.scrob_base_url, user_settings.scrob_api_key, tmdb_service
                    )
                except httpx.HTTPStatusError as e:
                    if e.response.status_code in (401, 403):
                        token_revoked = True
                        logger.error(
                            f"Scrob key rejected (HTTP {e.response.status_code}). "
                            "Clearing stored key; user must reconnect Scrob."
                        )
                    else:
                        logger.warning(
                            f"Scrob history fetch failed (HTTP {e.response.status_code}). "
                            "Falling back to Stremio library."
                        )
                except Exception as e:
                    logger.warning(f"Scrob history fetch failed ({type(e).__name__}). Falling back to Stremio library.")
            else:
                token_missing = True

        if token_missing:
            logger.error(
                f"watch_history_source='{source}' but no {source}_access_token in user settings. "
                "Falling back to Stremio library — the user likely needs to redo OAuth."
            )

        if token_revoked and token:
            await self._clear_revoked_token(token, source)

        return watch_history, token_missing, token_revoked

    async def fetch_external_library(
        self,
        source: str,
        user_settings: UserSettings | None,
        token: str | None = None,
    ) -> LibraryCollection | None:
        """Fetch external watch history and return it as a LibraryCollection.

        Returns None when no history could be fetched (missing/revoked token,
        network failure). The collection's `source` field carries the origin
        so cache layers can detect a source switch.
        """
        history, _, _ = await self.fetch_external_watch_history(source, user_settings, token)
        if history is None:
            return None
        return watch_history_to_library_collection(history)

    async def _build_from_external_source(
        self,
        source: str,
        user_settings: UserSettings | None,
        content_type: str,
        library: LibraryCollection,
        token: str | None = None,
    ) -> tuple[TasteProfile | None, set[int], set[str]]:
        """Build a profile from an external history source, falling back to the
        Stremio library when the external fetch fails or no token is set.

        When the passed-in library was already built from the same external
        source (load_user_context handles that), we avoid the duplicate fetch
        and read history straight off the library.
        """
        # The bucket map describes the library, so it can only stand in for the build
        # input when the library came from this same source. The fallback branch
        # re-fetches history that was never recorded, so it always rebuilds.
        if not token or library.source != source:
            watch_history, _, _ = await self.fetch_external_watch_history(source, user_settings, token)

            # An empty WatchHistory still counts as "the source spoke" — only fall
            # back on actual failure (None), not on a user with zero history.
            effective_source = source
            if watch_history is None:
                watch_history = stremio_library_to_watch_history(library)
                effective_source = "stremio"

            profile, watched_imdb = await self.build_profile_from_watch_history(
                watch_history, content_type, extra_exclusion_imdb=library.all_imdb_ids(), source=effective_source
            )
            return profile, set(), watched_imdb

        # The context layer already pulled from this source and the library is itself
        # a conversion of that history, so it is the build input.
        typed = library.for_type(content_type)
        watched_imdb = library.all_imdb_ids()
        existing_profile = await user_cache.get_profile(token, content_type)
        plan, new_ids = await self._plan_build(token, content_type, typed, existing_profile)

        if plan == "reuse":
            cached = await user_cache.get_profile_and_watched_sets(token, content_type)
            if cached:
                logger.debug(
                    f"[{redact_token(token)}] {source} library unchanged; reusing cached {content_type} profile"
                )
                return cached

        elif plan == "incremental":
            new_items = self._items_with_ids(typed, new_ids).all_items()
            scored = [self.scoring_service.process_item(item) for item in new_items]
            if scored:
                logger.debug(
                    f"[{redact_token(token)}] {len(scored)} new {source} items, updating {content_type} incrementally"
                )
                profile = await self.builder.update_profile_incrementally(
                    existing_profile, scored, content_type=content_type
                )
                await user_cache.set_library_buckets(token, content_type, typed)
                return profile, set(), watched_imdb

        profile = await self._build_from_collection(library, content_type, source)
        await user_cache.set_library_buckets(token, content_type, typed)
        return profile, set(), watched_imdb

    async def _ensure_trakt_token_fresh(self, token: str | None, user_settings: UserSettings) -> tuple[str, bool]:
        """(access token to use, whether it was refreshed just now).

        Trakt access tokens last a week, so one is renewed in its last day. If the
        refresh fails the stored token is returned, so the caller's request surfaces
        the real failure.
        """
        access_token = user_settings.trakt_access_token or ""
        expires_at = user_settings.trakt_token_expires_at or 0
        if not (token and user_settings.trakt_refresh_token and expires_at):
            return access_token, False
        if time.time() < expires_at - 86400:
            return access_token, False

        refreshed = await self._refresh_trakt_token(token, user_settings.trakt_refresh_token)
        if refreshed:
            return refreshed, True
        return access_token, False

    async def _refresh_trakt_token(self, token: str, refresh_token: str) -> str | None:
        """Rotate the Trakt tokens once per account, however many rows ask at once.

        A Trakt refresh token works once, and presenting a spent one can end the
        session it belongs to. The lock holder refreshes and persists; the others
        wait for it and read the pair it stored.
        """
        lock_key = TRAKT_REFRESH_LOCK_KEY.format(token=token)
        if not await redis_service.set_nx(lock_key, "1", 30):
            for _ in range(40):
                await asyncio.sleep(0.25)
                if not await redis_service.exists(lock_key):
                    break
            return await self._stored_trakt_access_token(token, refresh_token)

        try:
            if stored := await self._stored_trakt_access_token(token, refresh_token):
                return stored
            try:
                data = await trakt_service.refresh_token(refresh_token, f"{settings.HOST_NAME}/auth/trakt/callback")
            except httpx.HTTPStatusError as e:
                # Under the lock and with the stored token just re-read, invalid_grant
                # is not a lost race: Trakt no longer knows this session.
                if '"invalid_grant"' in e.response.text:
                    logger.error(f"[{redact_token(token)}] Trakt session is gone (invalid_grant). Clearing it.")
                    await self._clear_revoked_token(token, "trakt")
                else:
                    logger.warning(f"[{redact_token(token)}] Trakt refresh rejected (HTTP {e.response.status_code}).")
                return None
            except Exception as e:
                logger.warning(f"[{redact_token(token)}] Trakt refresh failed ({type(e).__name__}).")
                return None

            new_access = data.get("access_token")
            credentials = copy.deepcopy(await token_store.get_user_data(token))
            if not new_access or not credentials:
                return None
            expires_in = int(data.get("expires_in") or 0)
            settings_dict = credentials.setdefault("settings", {})
            settings_dict["trakt_access_token"] = new_access
            settings_dict["trakt_refresh_token"] = data.get("refresh_token") or refresh_token
            settings_dict["trakt_token_expires_at"] = (
                int(data.get("created_at") or time.time()) + expires_in if expires_in else 0
            )
            await token_store.update_user_data(token, credentials)
            logger.info(f"[{redact_token(token)}] Trakt token refreshed.")
            return new_access
        finally:
            await redis_service.delete(lock_key)

    @staticmethod
    async def _stored_trakt_access_token(token: str, refresh_token: str) -> str | None:
        """The access token another request already stored, or None if nobody rotated yet."""
        stored = ((await token_store.get_user_data_fresh(token)) or {}).get("settings") or {}
        if stored.get("trakt_refresh_token") and stored.get("trakt_refresh_token") != refresh_token:
            return stored.get("trakt_access_token") or None
        return None

    async def _fetch_simkl_history(
        self, token: str | None, user_settings: UserSettings
    ) -> tuple[WatchHistory | None, bool]:
        """(history, revoked). A legacy token has no refresh token and is used as it is.

        An OAuth 2.0 token lasts a week, so it is renewed a day ahead and once more
        if Simkl rejects it. The stored tokens are cleared only when Simkl answers
        the refresh with invalid_grant, or rejects a legacy token.
        """
        client_id = settings.SIMKL_CLIENT_ID or ""
        refresh_token = user_settings.simkl_refresh_token if token else None
        access_token = user_settings.simkl_access_token or ""
        expires_at = user_settings.simkl_token_expires_at
        refreshed = False
        if refresh_token and expires_at and time.time() >= expires_at - 86400:
            access_token, revoked = await self._refresh_simkl_token(token, access_token, refresh_token)
            if not access_token:
                return None, revoked
            refreshed = True

        while True:
            try:
                return await simkl_service.get_history(access_token, client_id), False
            except httpx.HTTPStatusError as e:
                status = e.response.status_code
                if status not in (401, 403):
                    logger.error(f"Simkl history fetch failed (HTTP {status}). Falling back to Stremio library.")
                    return None, False
                if not refresh_token:
                    logger.error(f"Simkl token rejected (HTTP {status}). Clearing stored token.")
                    return None, True
                if refreshed:
                    # Not a revocation: the refresh token does not rotate, so a worker
                    # holding a stale account record can refresh again and revoke the
                    # token issued here a moment ago. The next fetch reads what it stored.
                    logger.warning(f"[{redact_token(token)}] Simkl rejected a token it just issued (HTTP {status}).")
                    return None, False
                access_token, revoked = await self._refresh_simkl_token(token, access_token, refresh_token)
                if not access_token:
                    return None, revoked
                refreshed = True
            except Exception as e:
                logger.error(f"Simkl history fetch failed ({type(e).__name__}). Falling back to Stremio library.")
                return None, False

    async def _refresh_simkl_token(self, token: str, access_token: str, refresh_token: str) -> tuple[str, bool]:
        """(new access token or "", whether Simkl revoked the grant), once per account.

        A refresh revokes the access token in use at once, so two requests that
        both refreshed would cut each other off. The lock holder refreshes and
        persists; the others wait and read what it stored.
        """
        lock_key = SIMKL_REFRESH_LOCK_KEY.format(token=token)
        if not await redis_service.set_nx(lock_key, "1", 30):
            for _ in range(40):
                await asyncio.sleep(0.25)
                if not await redis_service.exists(lock_key):
                    break
            return await self._stored_simkl_access_token(token, access_token), False

        try:
            if stored := await self._stored_simkl_access_token(token, access_token):
                return stored, False
            try:
                data = await simkl_service.refresh_token(
                    refresh_token, settings.SIMKL_CLIENT_ID or "", settings.SIMKL_CLIENT_SECRET or ""
                )
            except httpx.HTTPStatusError as e:
                # Only invalid_grant is about this user: the refresh token expired (180
                # days unused) or they removed the app. invalid_client is the server's
                # own app credentials, and clearing on it would disconnect everyone.
                revoked = '"invalid_grant"' in e.response.text
                logger.warning(f"[{redact_token(token)}] Simkl refresh rejected (HTTP {e.response.status_code}).")
                return "", revoked
            except Exception as e:
                logger.warning(f"[{redact_token(token)}] Simkl refresh failed ({type(e).__name__}).")
                return "", False

            new_access = data.get("access_token")
            credentials = copy.deepcopy(await token_store.get_user_data(token))
            if not new_access or not credentials:
                return "", False
            settings_dict = credentials.setdefault("settings", {})
            settings_dict["simkl_access_token"] = new_access
            settings_dict["simkl_refresh_token"] = data.get("refresh_token") or refresh_token
            settings_dict["simkl_token_expires_at"] = int(time.time()) + int(data.get("expires_in") or 604800)
            await token_store.update_user_data(token, credentials)
            logger.info(f"[{redact_token(token)}] Simkl token refreshed.")
            return new_access, False
        finally:
            await redis_service.delete(lock_key)

    @staticmethod
    async def _stored_simkl_access_token(token: str, access_token: str) -> str:
        """The access token another request already stored, or "" if nobody refreshed yet."""
        stored = ((await token_store.get_user_data_fresh(token)) or {}).get("settings") or {}
        current = stored.get("simkl_access_token") or ""
        return current if current != access_token else ""

    async def _fetch_nuvio_history(
        self, token: str | None, user_settings: UserSettings
    ) -> tuple[WatchHistory | None, bool]:
        """(history, revoked). Nuvio sessions last an hour, so most fetches start with a refresh.

        Tokens are cleared only when a session refreshed in this request is still
        rejected: a refresh that fails may have lost the race to another worker that
        already rotated the pair, and that is not a revocation.
        """
        can_refresh = bool(token and user_settings.nuvio_refresh_token)
        access_token, refreshed = await self.nuvio_access_token(token, user_settings)
        if not access_token:
            return None, False

        tmdb_service = get_tmdb_service(api_key=resolve_tmdb_api_key(user_settings))
        while True:
            try:
                history = await nuvio_service.get_history(access_token, user_settings.nuvio_profile_id, tmdb_service)
                return history, False
            except httpx.HTTPStatusError as e:
                status = e.response.status_code
                if status not in (401, 403):
                    logger.error(f"Nuvio history fetch failed (HTTP {status}). Falling back to Stremio library.")
                    return None, False
                if refreshed or not can_refresh:
                    logger.error(f"Nuvio session rejected (HTTP {status}). Clearing stored session.")
                    return None, True
                # A session that looked valid was rejected: refresh once and retry.
                access_token = await self._refresh_nuvio_token(token, user_settings.nuvio_refresh_token) or ""
                if not access_token:
                    logger.warning(f"[{redact_token(token)}] Nuvio refresh after 401 failed; keeping stored session.")
                    return None, False
                refreshed = True
            except Exception as e:
                logger.error(f"Nuvio history fetch failed ({type(e).__name__}). Falling back to Stremio library.")
                return None, False

    async def nuvio_access_token(self, token: str | None, user_settings: UserSettings) -> tuple[str, bool]:
        """(usable access token or "", whether it was refreshed just now).

        Empty means the stored session is at expiry and could not be renewed; the
        caller keeps the stored pair, since the failure may be a lost refresh race.
        """
        access_token = user_settings.nuvio_access_token or ""
        expiring = not user_settings.nuvio_expires_at or time.time() >= user_settings.nuvio_expires_at - 60
        if not (expiring and token and user_settings.nuvio_refresh_token):
            return access_token, False
        refreshed = await self._refresh_nuvio_token(token, user_settings.nuvio_refresh_token) or ""
        if not refreshed:
            logger.warning(f"[{redact_token(token)}] Nuvio refresh unavailable; keeping stored session.")
        return refreshed, bool(refreshed)

    async def _refresh_nuvio_token(self, token: str, refresh_token: str) -> str | None:
        """Rotate the Nuvio session once per account, however many rows ask at once.

        Supabase rotates refresh tokens, so concurrent refreshes with the same token
        would each fail after the first. The lock holder refreshes and persists; the
        others wait for it and read the pair it stored.
        """
        lock_key = NUVIO_REFRESH_LOCK_KEY.format(token=token)
        if not await redis_service.set_nx(lock_key, "1", 30):
            for _ in range(40):
                await asyncio.sleep(0.25)
                if not await redis_service.exists(lock_key):
                    break
            return await self._stored_nuvio_access_token(token, refresh_token)

        try:
            if stored := await self._stored_nuvio_access_token(token, refresh_token):
                return stored
            try:
                data = await nuvio_service.refresh(refresh_token)
            except httpx.HTTPStatusError as e:
                logger.warning(f"[{redact_token(token)}] Nuvio refresh rejected (HTTP {e.response.status_code}).")
                return None
            except Exception as e:
                logger.warning(f"[{redact_token(token)}] Nuvio refresh failed ({type(e).__name__}).")
                return None

            new_access = data.get("access_token")
            credentials = copy.deepcopy(await token_store.get_user_data(token))
            if not new_access or not credentials:
                return None
            settings_dict = credentials.setdefault("settings", {})
            settings_dict["nuvio_access_token"] = new_access
            settings_dict["nuvio_refresh_token"] = data.get("refresh_token") or refresh_token
            settings_dict["nuvio_expires_at"] = int(time.time()) + int(data.get("expires_in") or 3600)
            await token_store.update_user_data(token, credentials)
            logger.info(f"[{redact_token(token)}] Nuvio session refreshed.")
            return new_access
        finally:
            await redis_service.delete(lock_key)

    @staticmethod
    async def _stored_nuvio_access_token(token: str, refresh_token: str) -> str | None:
        """The access token another request already stored, or None if nobody rotated yet."""
        stored = ((await token_store.get_user_data(token)) or {}).get("settings") or {}
        if stored.get("nuvio_refresh_token") and stored.get("nuvio_refresh_token") != refresh_token:
            return stored.get("nuvio_access_token") or None
        return None

    async def _clear_revoked_token(self, token: str, source: str) -> None:
        """Wipe a revoked external-source token from stored credentials.

        Called when Trakt/Simkl returns 401/403 — keeps the user from looping
        on a dead token forever. Their /configure page will show the source
        as disconnected on next visit so they can reconnect.
        """
        try:
            credentials = await token_store.get_user_data(token)
            if not credentials:
                return
            settings_dict = credentials.get("settings") or {}
            mutated = False
            if source == "trakt":
                for field in ("trakt_access_token", "trakt_refresh_token"):
                    if settings_dict.get(field):
                        settings_dict[field] = None
                        mutated = True
            elif source == "simkl":
                for field in ("simkl_access_token", "simkl_refresh_token", "simkl_token_expires_at"):
                    if settings_dict.get(field):
                        settings_dict[field] = None
                        mutated = True
            elif source == "mdblist":
                if settings_dict.get("mdblist_api_key"):
                    settings_dict["mdblist_api_key"] = None
                    mutated = True
            elif source == "scrob":
                if settings_dict.get("scrob_api_key"):
                    settings_dict["scrob_api_key"] = None
                    mutated = True
            elif source == "nuvio":
                for field in ("nuvio_access_token", "nuvio_refresh_token", "nuvio_expires_at"):
                    if settings_dict.get(field):
                        settings_dict[field] = None
                        mutated = True
            if mutated:
                credentials["settings"] = settings_dict
                await token_store.update_user_data(token, credentials)
                logger.info(f"[{redact_token(token)}] Cleared revoked {source} credentials.")
        except Exception as e:
            logger.warning(f"[{redact_token(token)}] Failed to clear revoked {source} token: {e}")

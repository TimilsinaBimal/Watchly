import asyncio
import copy
from typing import Any

from loguru import logger

from app.core.config import settings
from app.core.constants import MANIFEST_UNTRANSLATED_TTL_SECONDS
from app.core.security import redact_token
from app.core.settings import UserSettings, resolve_tmdb_api_key
from app.core.version import __version__
from app.models.library import LibraryCollection
from app.services.catalog_definitions import DynamicCatalogService, sort_catalogs
from app.services.context import fetch_library_for_source, load_user_context
from app.services.profile.service import ProfileService
from app.services.stremio.service import StremioBundle
from app.services.translation import apply_catalog_translation
from app.services.user_cache import user_cache


class ManifestService:
    """Service for generating Stremio manifest files."""

    @staticmethod
    def get_base_manifest() -> dict[str, Any]:
        """Get the base manifest structure."""
        return {
            "id": settings.ADDON_ID,
            "version": __version__,
            "name": settings.ADDON_NAME,
            "description": "Movie and series recommendations based on your Stremio library.",
            "logo": ("https://raw.githubusercontent.com/TimilsinaBimal/Watchly" "/refs/heads/main/app/static/logo.png"),
            "background": (
                "https://raw.githubusercontent.com/TimilsinaBimal/Watchly" "/refs/heads/main/app/static/cover.png"
            ),
            "resources": ["catalog"],
            "types": ["movie", "series", "all"],
            "idPrefixes": ["tt"],
            "catalogs": [],
            "behaviorHints": {"configurable": True, "configurationRequired": False},
            "stremioAddonsConfig": {
                "issuer": "https://stremio-addons.net",
                "signature": (
                    "eyJhbGciOiJkaXIiLCJlbmMiOiJBMTI4Q0JDLUhTMjU2In0"
                    "..WSrhzzlj1TuDycD6QoVLuA"
                    ".Dzmxzr4y83uqQF15r4tC1bB9-vtZRh1Rvy4BqgDYxu91c2esiJuov9KnnI_cboQC"
                    "gZS7hjwnIqRSlQ-jEyGwXHHRerh9QklyfdxpXqNUyBgTWFzDOVdVvDYJeM_tGMmR"
                    ".sezAChlWGV7lNS-t9HWB6A"  # noqa
                ),
            },
        }

    async def cache_library_and_profiles(
        self,
        bundle: StremioBundle,
        auth_key: str | None,
        user_settings: UserSettings,
        token: str,
    ) -> LibraryCollection:
        """Fetch and cache library items and profiles for a user.

        Called during token creation to pre-cache data so manifest generation is fast,
        and by the scheduled catalog refresh to pick up what the user has watched since.
        """
        # Cache the library from the user's configured source (Trakt/Simkl/Stremio),
        # not always Stremio. Tagging the bootstrap cache as "stremio" for a Trakt/
        # Simkl user made load_user_context see a source mismatch and re-fetch the
        # whole external history on every manifest request (#144).
        source = user_settings.watch_history_source
        logger.info(f"[{redact_token(token)}] Fetching library items from '{source}' for caching")
        library_items = await fetch_library_for_source(source, user_settings, token, bundle, auth_key)
        if library_items is None or library_items.source != source:
            # A failed external fetch comes back as None, or as the Stremio library
            # when the account has a Stremio session. Caching either would replace the
            # user's real library and rebuild the profiles from the wrong history.
            logger.warning(f"[{redact_token(token)}] Library fetch from '{source}' failed; not caching it")
            return LibraryCollection()
        await user_cache.set_library_items(token, library_items)
        logger.debug(f"[{redact_token(token)}] Cached library items (source={library_items.source})")

        language = user_settings.language
        tmdb_key = resolve_tmdb_api_key(user_settings)
        profile_service = ProfileService(
            language=language, tmdb_api_key=tmdb_key, taste_memory=user_settings.taste_memory
        )

        async def build(content_type: str) -> None:
            try:
                logger.info(f"[{redact_token(token)}] Building and caching profile for {content_type}")
                await profile_service.build_and_cache_profile(
                    token, content_type, library_items, bundle, auth_key, user_settings=user_settings
                )
                logger.debug(f"[{redact_token(token)}] Cached profile and watched sets for {content_type}")
            except Exception as e:
                logger.warning(f"[{redact_token(token)}] Failed to build/cache profile for {content_type}: {e}")

        # Movie and series profiles are independent and write to separate cache
        # keys, so there is no reason to pay for them one after the other.
        await asyncio.gather(build("movie"), build("series"))

        return library_items

    async def get_manifest_for_token(self, token: str, force_rebuild: bool = False) -> dict[str, Any]:
        """Generate manifest for a given token, from cache when possible.

        Stremio and Nuvio fetch this the moment the addon is installed, and the
        dashboard fetches it too, so building it per request put row generation and
        its TMDB lookups on the critical path. `force_rebuild` is for callers whose
        whole job is producing a fresh catalog list — reading their own cache would
        make them no-ops.
        """
        if not force_rebuild:
            cached = await user_cache.get_manifest(token)
            if cached:
                logger.debug(f"[{redact_token(token)}] Serving cached manifest")
                return cached

        base_manifest = self.get_base_manifest()

        ctx = await load_user_context(token, require_auth=False)
        profile_name = ctx.user_settings.stremio_profile_name or ctx.user_settings.nuvio_profile_name
        if profile_name:
            base_manifest["name"] = self._profiled_addon_name(profile_name)
        fetched_catalogs: list[dict[str, Any]] = []
        rows_built = True
        try:
            # Trakt/Simkl-only accounts have no Stremio auth key but their
            # external library still drives the dynamic catalogs.
            if ctx.auth_key or ctx.user_settings.watch_history_source in (
                "trakt",
                "simkl",
                "mdblist",
                "nuvio",
                "scrob",
            ):
                tmdb_key = resolve_tmdb_api_key(ctx.user_settings)
                catalog_def_service = DynamicCatalogService(
                    language=ctx.user_settings.language,
                    tmdb_api_key=tmdb_key,
                    taste_memory=ctx.user_settings.taste_memory,
                )
                fetched_catalogs = await catalog_def_service.get_dynamic_catalogs(
                    ctx.library, ctx.user_settings, token=token
                )
        except Exception as e:
            logger.exception(f"[{redact_token(token)}] Dynamic catalog build failed: {e}")
            rows_built = False
        finally:
            await ctx.close()

        # deepcopy: catalogs contain nested dicts/lists (extra params, options) that
        # downstream code mutates (translation, sort). Shallow copies would mutate
        # shared inner objects across users.
        all_catalogs = [copy.deepcopy(c) for c in base_manifest["catalogs"]] + [
            copy.deepcopy(c) for c in fetched_catalogs
        ]

        language = ctx.user_settings.language
        translated = await self._translate_catalogs(all_catalogs, language)
        sorted_catalogs = sort_catalogs(all_catalogs, ctx.user_settings)

        if sorted_catalogs:
            base_manifest["catalogs"] = sorted_catalogs

        # A manifest missing its rows is served this once and built again next time;
        # cached, it would hide them for a day. One with untranslated names is kept
        # briefly instead.
        if not rows_built:
            logger.warning(f"[{redact_token(token)}] Manifest built without its rows; not caching it")
        elif translated:
            await user_cache.set_manifest(token, base_manifest)
        else:
            logger.warning(f"[{redact_token(token)}] Manifest has untranslated row names; caching it briefly")
            await user_cache.set_manifest(token, base_manifest, MANIFEST_UNTRANSLATED_TTL_SECONDS)
        return base_manifest

    @staticmethod
    def _profiled_addon_name(profile_name: str) -> str:
        return f"{settings.ADDON_NAME} - {profile_name.strip()}"[:64]

    async def _translate_catalogs(self, catalogs: list[dict[str, Any]], language: str | None) -> bool:
        """Translate catalog names in place. False when any of them failed."""
        if not language:
            return True

        # Concurrently: each uncached name is a blocking call to Google in a worker
        # thread, and a manifest carries 20-30 of them. Serially that is 20-30 round
        # trips on a cold cache, which is enough to time the manifest request out.
        # Each call mutates its own catalog dict, so there is nothing to collect.
        return all(await asyncio.gather(*(apply_catalog_translation(cat, language) for cat in catalogs)))


manifest_service = ManifestService()

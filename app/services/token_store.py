import base64
import copy
import json
import secrets
from functools import lru_cache
from typing import Any

import redis.asyncio as redis
from async_lru import alru_cache
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from fastapi import HTTPException
from loguru import logger

from app.core.config import settings
from app.core.constants import COWATCH_OPTOUT_KEY, USER_COUNT_FRESH_KEY, USER_COUNT_KEY, USER_COUNT_TTL_SECONDS
from app.core.security import _SECRET_NESTED_FIELDS, _SECRET_SETTINGS_FIELDS, redact_token
from app.services.redis_service import redis_service
from app.services.user_cache import user_cache

# Every Fernet token starts with this (version byte 0x80, base64).
FERNET_PREFIX = "gAAAAA"


@lru_cache(maxsize=1)
def _cipher_for(token_salt: str) -> Fernet:
    """Derived once per process: the KDF is tens of milliseconds of blocking CPU,
    and it used to run for every encrypted field of every record read."""
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=b"x7FDf9kypzQ1LmR32b8hWv49sKq2Pd8T",
        iterations=200_000,
    )
    return Fernet(base64.urlsafe_b64encode(kdf.derive(token_salt.encode("utf-8"))))


class TokenStore:
    """Redis-backed store for user credentials and auth tokens."""

    KEY_PREFIX = settings.REDIS_TOKEN_KEY
    # provider identity (stremio user id / trakt slug / simkl account id) -> account token
    IDENTITY_KEY_PREFIX = "watchly:identity:"
    # absorbed account token -> surviving account token (written on account merge)
    ALIAS_KEY_PREFIX = "watchly:token_alias:"

    def __init__(self) -> None:
        if not settings.TOKEN_SALT or settings.TOKEN_SALT == "change-me":
            logger.warning(
                "TOKEN_SALT is missing or using the default placeholder. Set a strong value to secure tokens."
            )

    def _ensure_secure_salt(self) -> None:
        if not settings.TOKEN_SALT or settings.TOKEN_SALT == "change-me":
            logger.error("TOKEN_SALT is unset or using the insecure default.")
            raise RuntimeError("TOKEN_SALT must be set to a non-default value before storing credentials.")

    def _get_cipher(self) -> Fernet:
        return _cipher_for(settings.TOKEN_SALT)

    def encrypt_token(self, token: str) -> str:
        cipher = self._get_cipher()
        return cipher.encrypt(token.encode("utf-8")).decode("utf-8")

    def decrypt_token(self, enc: str) -> str:
        cipher = self._get_cipher()
        return cipher.decrypt(enc.encode("utf-8")).decode("utf-8")

    def _encrypt_once(self, value: str) -> str:
        return value if value.startswith(FERNET_PREFIX) else self.encrypt_token(value)

    def _decrypt_if_encrypted(self, token: str, field: str, value: str) -> str | None:
        if not value.startswith(FERNET_PREFIX):
            return value
        try:
            return self.decrypt_token(value)
        except InvalidToken:
            logger.warning(f"[{redact_token(token)}] {field} did not decrypt; dropping it")
            return None

    def _format_key(self, token: str) -> str:
        """Format Redis key from token."""
        return f"{self.KEY_PREFIX}{token}"

    @staticmethod
    def mint_token() -> str:
        """Generate an opaque account token for the manifest URL."""
        return secrets.token_urlsafe(16)

    def _identity_key(self, provider: str, provider_user_id: str) -> str:
        return f"{self.IDENTITY_KEY_PREFIX}{provider}:{provider_user_id}"

    async def _set_with_token_ttl(self, key: str, value: str) -> None:
        # redis_service.set answers False on a connection error instead of raising.
        # These are account records, not caches that rebuild: a lost one is a
        # manifest URL that 401s, or an account the next configure visit duplicates.
        ttl = settings.TOKEN_TTL_SECONDS if settings.TOKEN_TTL_SECONDS > 0 else None
        if not await redis_service.set(key, value, ttl):
            raise HTTPException(status_code=503, detail="Could not save your account. Please try again.")

    async def get_token_for_identity(self, provider: str, provider_user_id: str) -> str | None:
        token = await redis_service.get(self._identity_key(provider, provider_user_id))
        return await self.resolve_alias(token) if token else None

    async def set_identity(self, provider: str, provider_user_id: str, token: str) -> None:
        await self._set_with_token_ttl(self._identity_key(provider, provider_user_id), token)

    async def delete_identity(self, provider: str, provider_user_id: str) -> None:
        await redis_service.delete(self._identity_key(provider, provider_user_id))

    async def resolve_alias(self, token: str) -> str:
        """Follow merge aliases to the surviving account token.

        Bounded walk: chains only grow when an already-merged account is merged
        again, so they stay short.
        """
        for _ in range(5):
            target = await redis_service.get(f"{self.ALIAS_KEY_PREFIX}{token}")
            if not target:
                break
            token = target
        return token

    async def merge_into(self, absorbed_token: str, surviving_token: str) -> None:
        """Merge an account into another, keeping the absorbed manifest URL working.

        The alias is written before the absorbed record is deleted so concurrent
        requests never hit a window where neither resolves. Identity index
        entries still pointing at the absorbed token resolve through the alias.
        """
        await self._set_with_token_ttl(f"{self.ALIAS_KEY_PREFIX}{absorbed_token}", surviving_token)
        await self.delete_token(absorbed_token)

    async def store_user_data(self, token: str, payload: dict[str, Any]) -> str:
        self._ensure_secure_salt()
        key = self._format_key(token)

        # Deep: the settings dict below is encrypted in place, and callers often pass
        # the shared dict get_user_data returned.
        storage_data = copy.deepcopy(payload)

        if storage_data.get("authKey"):
            storage_data["authKey"] = self.encrypt_token(storage_data["authKey"])
        if storage_data.get("password"):
            storage_data["password"] = self.encrypt_token(storage_data["password"])

        user_settings = storage_data.get("settings") or {}
        for field in _SECRET_SETTINGS_FIELDS:
            if user_settings.get(field):
                user_settings[field] = self._encrypt_once(user_settings[field])
        for field in _SECRET_NESTED_FIELDS:
            block = user_settings.get(field)
            if block and block.get("api_key"):
                block["api_key"] = self._encrypt_once(block["api_key"])

        # Before the record, and raising on failure: a saved "don't count me" that
        # never reached this set would be counted by the next co-watch build.
        optout_key = COWATCH_OPTOUT_KEY.format(token=token)
        if user_settings.get("cowatch_contribute", True):
            await redis_service.delete(optout_key)
        else:
            await self._set_with_token_ttl(optout_key, "1")

        await self._set_with_token_ttl(key, json.dumps(storage_data))

        # Settings changes alter the catalog list, so a cached manifest built from
        # the old settings must not survive the write.
        try:
            await user_cache.invalidate_manifest(token)
        except Exception as e:
            logger.warning(f"Failed to invalidate manifest for {redact_token(token)}: {e}")

        # Invalidate async LRU cache for fresh reads on subsequent requests
        try:
            self._get_user_data_cached.cache_invalidate(token)
        except KeyError:
            pass
        except Exception as e:
            logger.warning(f"Targeted cache invalidation failed: {e}. Falling back to clearing cache.")
            try:
                self._get_user_data_cached.cache_clear()
            except Exception as e_clear:
                logger.error(f"Error while clearing cache: {e_clear}")

        return token

    async def update_user_data(self, token: str, payload: dict[str, Any]) -> str:
        """Update user data by token. This is a convenience wrapper around store_user_data.

        Resolves merge aliases first so writes through an absorbed token land on
        the surviving account instead of resurrecting the absorbed one.
        """
        token = await self.resolve_alias(token)
        return await self.store_user_data(token, payload)

    async def _migrate_poster_rating_format_raw(self, token: str, redis_key: str, data: dict) -> dict | None:
        """Migrate old rpdb_key format to new poster_rating format in raw Redis data if needed."""
        if not data:
            return None

        settings_dict = data.get("settings")
        if not settings_dict or not isinstance(settings_dict, dict):
            return None

        rpdb_key = settings_dict.get("rpdb_key")
        poster_rating = settings_dict.get("poster_rating")
        needs_save = False

        # Case 1: Migrate rpdb_key to poster_rating if rpdb_key exists and poster_rating doesn't
        if rpdb_key and not poster_rating:
            logger.info(f"[MIGRATION] Migrating rpdb_key to poster_rating format for {redact_token(token)}")
            settings_dict["poster_rating"] = {
                "provider": "rpdb",
                "api_key": self.encrypt_token(rpdb_key),  # Encrypt the API key
            }
            needs_save = True

        # Case 2: Clean up deprecated rpdb_key field if it exists (even if empty/null)
        # Remove it since we've migrated to poster_rating or it's no longer needed.
        # Do not overwrite a valid migrated poster_rating payload.
        if "rpdb_key" in settings_dict:
            settings_dict.pop("rpdb_key")
            if not settings_dict.get("poster_rating"):
                settings_dict["poster_rating"] = {
                    "provider": "rpdb",
                    "api_key": None,
                }
            if not needs_save:  # Only log if we didn't already log migration
                logger.info(f"[MIGRATION] Removing deprecated rpdb_key field for {redact_token(token)}")
            needs_save = True

        # Save back to redis if any changes were made
        if needs_save:
            try:
                if settings.TOKEN_TTL_SECONDS and settings.TOKEN_TTL_SECONDS > 0:
                    await redis_service.set(redis_key, json.dumps(data), settings.TOKEN_TTL_SECONDS)
                else:
                    await redis_service.set(redis_key, json.dumps(data))

                # Invalidate cache so next read gets the migrated data
                try:
                    self._get_user_data_cached.cache_invalidate(token)
                except Exception:
                    pass

                logger.info(
                    "[MIGRATION] Successfully migrated and encrypted poster_rating " f"format for {redact_token(token)}"
                )
                return data
            except Exception as e:
                logger.warning(f"[MIGRATION] Failed to save migrated data for {redact_token(token)}: {e}")
                return None

        return None

    async def get_user_data(self, token: str) -> dict[str, Any] | None:
        data = await self._get_user_data_cached(token)
        if data is None:
            # Don't let a missing-token result get pinned in the per-process cache;
            # otherwise a token created on another worker would 401 here for hours.
            try:
                self._get_user_data_cached.cache_invalidate(token)
            except Exception:
                pass
        return data

    # 5-minute TTL: keeps reads cheap under bursty traffic but bounds the window
    # in which a deleted token can keep authenticating on a worker that didn't
    # observe the local cache invalidation (e.g. multi-worker deployments).
    async def get_user_data_fresh(self, token: str) -> dict[str, Any] | None:
        """Read past the per-process cache, which can hold a record for five minutes
        after another worker replaced a provider's tokens in it."""
        self._get_user_data_cached.cache_invalidate(token)
        return await self.get_user_data(token)

    @alru_cache(maxsize=2000, ttl=300)
    async def _get_user_data_cached(self, token: str) -> dict[str, Any] | None:
        logger.debug(f"[{redact_token(token)}] Credential cache miss, reading Redis")
        key = self._format_key(token)
        data_raw = await redis_service.get(key)

        if not data_raw:
            return None

        try:
            data = json.loads(data_raw)
        except json.JSONDecodeError:
            logger.error(f"[{redact_token(token)}] Stored account record is not valid JSON")
            return None

        updated_data = await self._migrate_poster_rating_format_raw(token, key, data)
        if updated_data:
            data = updated_data

        # Decrypt fields individually; do not fail the entire record on one bad field.
        if data.get("authKey"):
            try:
                data["authKey"] = self.decrypt_token(data["authKey"])
            except InvalidToken:
                # Legacy plaintext authKey from before encryption.
                logger.warning(f"[{redact_token(token)}] authKey did not decrypt; using it as stored")
        if data.get("password"):
            try:
                data["password"] = self.decrypt_token(data["password"])
            except InvalidToken:
                logger.warning(f"[{redact_token(token)}] password did not decrypt; a re-login is needed")
                data["password"] = None

        user_settings = data.get("settings") or {}
        for field in _SECRET_SETTINGS_FIELDS:
            if user_settings.get(field):
                user_settings[field] = self._decrypt_if_encrypted(token, field, user_settings[field])
        for field in _SECRET_NESTED_FIELDS:
            block = user_settings.get(field)
            if block and block.get("api_key"):
                block["api_key"] = self._decrypt_if_encrypted(token, f"{field}.api_key", block["api_key"])

        return data

    async def delete_token(self, token: str = None, key: str = None) -> None:
        if not token and not key:
            raise ValueError("Either token or key must be provided")
        if token:
            key = self._format_key(token)

        await redis_service.delete(key)
        # we also need to delete the cached library items, profiles and watched sets
        if token:
            await redis_service.delete(COWATCH_OPTOUT_KEY.format(token=token))
            try:
                await user_cache.invalidate_all_user_data(token)
            except Exception as e:
                logger.warning(f"Failed to invalidate all user data for {redact_token(token)}: {e}")

        # Invalidate async LRU cache so future reads reflect deletion
        try:
            if token:
                self._get_user_data_cached.cache_invalidate(token)
            else:
                # If only key is provided, clear cache entirely to be safe
                self._get_user_data_cached.cache_clear()
        except KeyError:
            pass
        except Exception as e:
            logger.warning(f"Failed to invalidate user data cache during token deletion: {e}")

    async def count_users(self) -> int:
        """Total users, recounted at most every 12 hours across all workers.

        The count is a scan of the whole keyspace and both callers are public pages,
        so the result is kept in Redis. The freshness marker doubles as the lock:
        whoever sets it recounts, and everyone else serves the last count meanwhile.
        """
        recount = await redis_service.set_nx(USER_COUNT_FRESH_KEY, "1", USER_COUNT_TTL_SECONDS)
        cached = await redis_service.get(USER_COUNT_KEY)
        if cached is not None and not recount:
            return int(cached)

        try:
            client = await redis_service.get_client()
        except (redis.RedisError, OSError) as exc:
            logger.warning(f"Cannot count users; Redis unavailable: {exc}")
            return 0

        pattern = f"{self.KEY_PREFIX}*"
        total = 0
        try:
            async for _ in client.scan_iter(match=pattern, count=500):
                total += 1
        except (redis.RedisError, OSError) as exc:
            logger.warning(f"Failed to scan for user count: {exc}")
            return 0
        await redis_service.set(USER_COUNT_KEY, total)
        return total


token_store = TokenStore()

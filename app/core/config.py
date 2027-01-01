from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="allow",
    )

    # Debug is deliberately noisy — per-item and per-cache-hit detail — so it is
    # opt-in rather than the default the app used to run on.
    LOG_LEVEL: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    TMDB_API_KEY: str | None = None
    PORT: int = 8000
    ADDON_ID: str = "com.bimal.watchly"
    ADDON_NAME: str = "Watchly"
    REDIS_URL: str = "redis://redis:6379/0"
    # Maximum number of connections Redis client will open per process
    # Set conservatively to avoid unbounded connection growth under high concurrency
    REDIS_MAX_CONNECTIONS: int = 20
    REDIS_TOKEN_KEY: str = "watchly:token:"
    TOKEN_SALT: str = "change-me"
    TOKEN_TTL_SECONDS: int = 0  # 0 = never expire
    ANNOUNCEMENT_HTML: str = ""
    ALLOW_SIGNUPS: bool = True
    AUTO_UPDATE_CATALOGS: bool = True
    CATALOG_REFRESH_INTERVAL_SECONDS: int = 86400  # 24 hours
    APP_ENV: Literal["development", "production", "vercel"] = "production"
    HOST_NAME: str = "https://1ccea4301587-watchly.baby-beamup.club"

    # How long a client may reuse a catalog response. Short on purpose: served ids
    # are stable slots now, so this header is the only thing telling Stremio a row's
    # content has moved. stale-while-revalidate keeps the UI instant past it.
    CATALOG_CACHE_TTL: int = 60
    CATALOG_STALE_TTL: int = 604800  # 7 days (soft expiration fallback)

    # Co-watch rows: recommendations counted across the accounts of this instance.
    COWATCH_ENABLED: bool = True
    # A pair of titles is only used once this many accounts hold both.
    COWATCH_MIN_USERS: int = Field(default=20, ge=2)

    # External history providers (OAuth app credentials)
    TRAKT_CLIENT_ID: str | None = None
    TRAKT_CLIENT_SECRET: str | None = None
    SIMKL_CLIENT_ID: str | None = None
    SIMKL_CLIENT_SECRET: str | None = None
    # int, not Literal[1, 2]: an env value arrives as a string, which a Literal of ints rejects.
    SIMKL_OAUTH_VERSION: int = Field(default=1, ge=1, le=2)

    # Nuvio history source: Nuvio's cloud API by default. Point both at a
    # self-hosted backend (https://github.com/NuvioMedia/self-host) to read
    # history from it; the key is that backend's publishable key.
    NUVIO_BASE_URL: str = "https://api.nuvio.tv"
    NUVIO_PUBLISHABLE_KEY: str = "sb_publishable_1Clq8rlTVACkdcZuqr6_AD__xUUC_EN"

    # Scrob instance URLs come from users and the server requests them. Off, only
    # public addresses are reachable. Turn it on only when every user of this
    # instance may reach its private network, e.g. Scrob running on the same LAN.
    SCROB_ALLOW_PRIVATE_HOSTS: bool = False


settings = Settings()

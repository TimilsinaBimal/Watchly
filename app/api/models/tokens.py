from typing import Literal

from pydantic import BaseModel, Field

from app.core.settings import (
    DEFAULT_YEAR_MIN,
    MAX_ORIGIN_COUNTRIES,
    CatalogConfig,
    CountryCode,
    LLMConfig,
    PosterRatingConfig,
    ScrobBaseUrl,
    TasteMemory,
)


class TokenRequest(BaseModel):
    authKey: str | None = Field(default=None, description="Stremio auth key")
    email: str | None = Field(default=None, description="Stremio account email")
    password: str | None = Field(default=None, description="Stremio account password")
    stremio_profile_id: str | None = Field(default=None, description="Verified Stremio profile ID")
    stremio_profile_name: str | None = Field(default=None, description="Verified Stremio profile name")
    catalogs: list[CatalogConfig] | None = Field(default=None, description="Catalog configuration")
    language: str = Field(default="en-US", description="Language for TMDB API")
    poster_rating: PosterRatingConfig | None = Field(default=None, description="Poster rating provider configuration")
    excluded_movie_genres: list[str] = Field(default_factory=list, description="List of movie genre IDs to exclude")
    excluded_series_genres: list[str] = Field(default_factory=list, description="List of series genre IDs to exclude")
    popularity: Literal["mainstream", "balanced", "gems", "all"] = Field(
        default="balanced", description="Popularity for TMDB API"
    )
    year_min: int = Field(default=DEFAULT_YEAR_MIN, description="Minimum release year for TMDB API")
    year_max: int | None = Field(default=None, description="Latest release year; omit for through today")
    sorting_order: Literal["default", "movies_first", "series_first", "combined"] = Field(
        default="default", description="Order of movies and series catalogs"
    )
    digital_release_only: bool = Field(
        default=False, description="Only include movies already released on digital/home media"
    )
    taste_memory: TasteMemory = Field(default="recent", description="How long a watch keeps shaping the profile")
    cowatch_contribute: bool = Field(default=True, description="Count this account in the co-watch index")
    origin_countries: list[CountryCode] = Field(
        default_factory=list, max_length=MAX_ORIGIN_COUNTRIES, description="Origin countries to recommend from"
    )
    simkl_api_key: str | None = Field(default=None, description="Simkl API Key for the user")
    llm: LLMConfig | None = Field(default=None, description="LLM provider configuration for AI features")
    gemini_api_key: str | None = Field(default=None, description="Legacy Gemini API key (superseded by llm)")
    tmdb_api_key: str | None = Field(default=None, description="TMDB API Key")
    trakt_access_token: str | None = Field(default=None, description="Trakt OAuth access token")
    trakt_refresh_token: str | None = Field(default=None, description="Trakt OAuth refresh token")
    trakt_token_expires_at: int | None = Field(
        default=None, description="Epoch seconds when the Trakt access token expires"
    )
    simkl_access_token: str | None = Field(default=None, description="Simkl OAuth access token")
    simkl_refresh_token: str | None = Field(default=None, description="Simkl OAuth 2.0 refresh token")
    simkl_token_expires_at: int | None = Field(
        default=None, description="Epoch seconds when the Simkl access token expires"
    )
    mdblist_api_key: str | None = Field(default=None, description="MDBList API key")
    scrob_base_url: ScrobBaseUrl | None = Field(default=None, description="Scrob instance URL")
    scrob_api_key: str | None = Field(default=None, description="Scrob per-user API key")
    nuvio_access_token: str | None = Field(default=None, description="Nuvio session access token")
    nuvio_refresh_token: str | None = Field(default=None, description="Nuvio session refresh token")
    nuvio_expires_at: int | None = Field(default=None, description="Epoch seconds when the Nuvio access token expires")
    nuvio_profile_id: int | None = Field(default=None, ge=1, le=6, description="Nuvio profile index")
    nuvio_profile_name: str | None = Field(default=None, description="Nuvio profile name")
    watch_history_source: Literal["stremio", "trakt", "simkl", "mdblist", "nuvio", "scrob"] = Field(
        default="stremio", description="Source for watch history"
    )


class TraktTokens(BaseModel):
    access_token: str
    refresh_token: str
    expires_at: int


class TokenResponse(BaseModel):
    token: str
    manifestUrl: str
    expiresInSeconds: int | None = Field(
        default=None,
        description="Number of seconds before the token expires (None means it does not expire)",
    )
    refreshedTrakt: TraktTokens | None = Field(
        default=None,
        description=(
            "Set when the submitted Trakt tokens were expired and refreshed. Trakt rotates refresh tokens, "
            "so the client must replace its copy or the next submit will present a spent refresh token."
        ),
    )

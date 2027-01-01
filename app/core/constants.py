DEFAULT_CATALOG_LIMIT: int = 20

MAX_CATALOG_ITEMS: int = 100

DEFAULT_CONCURRENCY_LIMIT: int = 30

DEFAULT_MINIMUM_RATING_FOR_THEME_BASED_MOVIE: float = 7.2
DEFAULT_MINIMUM_RATING_FOR_THEME_BASED_TV: float = 6.8


# Bumped whenever the scoring maths changes, so cached profiles built by older
# code get dropped on read instead of being served with stale numbers until TTL.
# Lives here rather than in profile/constants.py because user_cache reads it, and
# importing anything under app.services.profile pulls in ProfileService via that
# package's __init__ — a cycle.
# v2: Trakt/Simkl items are scored by ScoringService instead of a flat 50.0.
# v3: the sampler sorts by score, so a capped sample is the strongest items
#     rather than an arbitrary slice of the library, and its quota split favours
#     rated titles over watchlist entries.
# v4: Stremio profiles sample up to 200 items instead of 30.
# v5: external ratings below 7 weigh by their rating instead of as plain watches.
PROFILE_SCORING_VERSION: int = 5

# cache keys
LIBRARY_ITEMS_KEY: str = "watchly:library_items:{token}"
NUVIO_REFRESH_LOCK_KEY: str = "watchly:nuvio_refresh:{token}"
TRAKT_REFRESH_LOCK_KEY: str = "watchly:trakt_refresh:{token}"
SIMKL_REFRESH_LOCK_KEY: str = "watchly:simkl_refresh:{token}"
UPDATE_LOCK_KEY: str = "watchly:updatelock:{token}"
USER_COUNT_KEY: str = "watchly:user_count"
LIBRARY_BUCKETS_KEY: str = "watchly:library_buckets:v1:{token}:{content_type}"
# Co-watch: which titles the accounts of this instance hold together. The index
# holds titles and scores only, never an account.
COWATCH_INDEX_KEY: str = "watchly:cowatch:index:{kind}:{content_type}"
COWATCH_META_KEY: str = "watchly:cowatch:meta"
COWATCH_BUILD_LOCK_KEY: str = "watchly:cowatch:build"
# One key per account that asked not to be counted. A plain key, not a set, so
# it is written with the same redis_service calls as the account record.
COWATCH_OPTOUT_KEY: str = "watchly:cowatch:optout:{token}"
# Past a week without a successful build the index is dropped, not served stale.
COWATCH_INDEX_TTL_SECONDS: int = 7 * 24 * 60 * 60
USER_COUNT_FRESH_KEY: str = "watchly:user_count:fresh"
USER_COUNT_TTL_SECONDS: int = 12 * 60 * 60
# Longer than a refresh takes, and longer than the 300 s for which another worker
# can still read the account's old last_updated from its process cache.
UPDATE_LOCK_TTL_SECONDS: int = 900
PROFILE_KEY: str = "watchly:profile:{token}:{content_type}"
WATCHED_SETS_KEY: str = "watchly:watched_sets:{token}:{content_type}"
CATALOG_KEY: str = "watchly:catalog:{token}:{type}:{id}"
# Versioned because the manifest embeds the addon version: a deploy orphans the old
# entries rather than serving a stale version string until the TTL runs out.
MANIFEST_KEY: str = "watchly:manifest:{version}:{token}"

# The manifest is rebuilt on save and by the catalog updater, so this is only a
# backstop against an invalidation being missed.
MANIFEST_CACHE_TTL_SECONDS: int = 86400
# For a manifest whose row names could not all be translated. Not caching it at all
# would rebuild on every request while the translator is down, and each rebuild
# picks new rows and drops their cached catalogs.
MANIFEST_UNTRANSLATED_TTL_SECONDS: int = 600

# Bounded TTL for per-user caches (library items, profile, watched sets,
# library hash, last-build timestamp). Refreshed on every read so an active
# user's data effectively never expires, but a stale install gets cleaned up
# by Redis instead of growing forever. The user's main token key is NOT
# subject to this — that follows TOKEN_TTL_SECONDS.
USER_CACHE_TTL_SECONDS: int = 60 * 60 * 24 * 90  # 90 days


DISCOVER_ONLY_EXTRA: list[dict] = [{"name": "genre", "isRequired": True, "options": ["All"], "optionsLimit": 1}]


# Single source of truth for the "Discovery" preference. Every threshold is a
# TMDB /discover filter (vote_count/vote_average), so each mode is pushed into the
# query AND re-checked post-fetch with no contradiction. "Reach" is expressed via
# vote_count — a stable, queryable proxy — instead of TMDB's volatile, unfilterable
# popularity score: high floor = mainstream/widely-seen, low ceiling = hidden gem.
DISCOVERY_SETTINGS: dict = {
    "mainstream": {
        "vote_average.gte": 6.2,
        "vote_count.gte": 1500,
    },
    "balanced": {
        "vote_average.gte": 6.7,
        "vote_count.gte": 250,
    },
    "gems": {
        "vote_average.gte": 7.2,
        "vote_count.gte": 150,
        "vote_count.lte": 4000,
    },
    "all": {
        "vote_average.gte": 5.0,
        "vote_count.gte": 50,
    },
}

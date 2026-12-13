"""Drops movies that cannot be watched at home yet.

A row full of titles still stuck in cinemas promises hours of "not out yet", so
this filter keeps only movies that TMDB already lists as available off the big
screen: digital, disc or broadcast. It runs opt-in on a row's candidates and fails
open, so a missing or failed release-date lookup never hides a title for good.
Series are left alone: they air per episode, and TMDB home-release dates do not
apply to them the same way.
"""

import asyncio
from datetime import datetime, timezone
from typing import Any

from loguru import logger

from app.core.constants import DEFAULT_CONCURRENCY_LIMIT
from app.core.settings import UserSettings
from app.services.tmdb.service import TMDBService

# How long after any release a movie is assumed to be available at home without
# spending a release-date lookup on it. A year past its earliest premiere, a
# title without a home-edition date is treated as long out.
HOME_RELEASE_GRACE_DAYS = 365

# TMDB release-date types that mark a home release: 4 = digital, 5 = physical,
# 6 = tv broadcast. Types 1-3 are premieres and theatrical runs.
HOME_RELEASE_TYPES = frozenset({4, 5, 6})


def _parse_date(value: str) -> datetime | None:
    """Parse a TMDB date string (YYYY-MM-DD) as UTC, or None."""
    try:
        return datetime.strptime(value[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        # TMDB sends "" for a date it doesn't know.
        return None


def summarize_release_dates(payload: dict[str, Any]) -> tuple[datetime | None, datetime | None]:
    """Earliest release of any kind and earliest home release, across all countries."""
    earliest_any: datetime | None = None
    earliest_home: datetime | None = None

    for country in payload["results"]:
        for entry in country["release_dates"]:
            parsed = _parse_date(entry["release_date"])
            if parsed is None:
                continue
            if earliest_any is None or parsed < earliest_any:
                earliest_any = parsed
            if entry["type"] in HOME_RELEASE_TYPES and (earliest_home is None or parsed < earliest_home):
                earliest_home = parsed

    return earliest_any, earliest_home


def has_home_release(earliest_any: datetime | None, earliest_home: datetime | None, now: datetime) -> bool:
    """Decide availability from the two summary dates, failing open.

    - Theatrical release a year ago or longer: available, no lookup needed.
    - No release of any kind yet: hidden — the whole point of the filter.
    - Home release already past: available.
    - Anything else, i.e. a recent theatrical release with no (or only a
      future) home date: hidden until TMDB gains the date.
    - No usable data at all: available, so one broken lookup never guts a row.
    """
    if earliest_any is not None and (now - earliest_any).days >= HOME_RELEASE_GRACE_DAYS:
        return True
    if earliest_any is None and earliest_home is None:
        return True
    if earliest_any is not None and earliest_any > now:
        return False
    if earliest_home is not None and earliest_home <= now:
        return True
    return False


def _likely_long_released(item: dict[str, Any], now: datetime) -> bool:
    """A movie from two calendar years back is safely past any theatrical window,
    so no release-date lookup is needed for it."""
    try:
        return int(item["release_date"][:4]) <= now.year - 2
    except (KeyError, TypeError, ValueError):
        return False


async def drop_unreleased_movies(
    candidates: list[dict[str, Any]],
    tmdb_service: TMDBService,
    user_settings: UserSettings | None,
    content_type: str,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Drop movie candidates that are not out at home yet, when the user opted in.

    Runs on compact TMDB candidates before truncation and enrichment, so rows keep
    their visible length without over-fetching. Rewatch never calls it: those titles
    come from the user's own history.
    """
    if content_type != "movie" or user_settings is None or not user_settings.digital_release_only:
        return candidates

    now = now or datetime.now(timezone.utc)
    semaphore = asyncio.Semaphore(DEFAULT_CONCURRENCY_LIMIT)
    failed = 0

    async def keep(item: dict[str, Any]) -> bool:
        nonlocal failed
        if _likely_long_released(item, now):
            return True
        async with semaphore:
            try:
                payload = await tmdb_service.get_release_dates(item["id"])
            except Exception:
                failed += 1
                return True
        return has_home_release(*summarize_release_dates(payload), now)

    verdicts = await asyncio.gather(*(keep(item) for item in candidates))
    if failed:
        logger.warning(f"Release-date lookup failed for {failed} of {len(candidates)} movie candidates; keeping them")
    return [item for item, keep_it in zip(candidates, verdicts) if keep_it]

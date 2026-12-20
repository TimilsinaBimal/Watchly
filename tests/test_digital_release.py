import asyncio
from datetime import datetime, timezone

from app.core.settings import UserSettings
from app.services.recommendation.digital_release import (
    drop_unreleased_movies,
    has_home_release,
    summarize_release_dates,
)

NOW = datetime(2026, 11, 25, tzinfo=timezone.utc)


class FakeTMDB:
    """Serves only the release-date payloads it was given; anything else is empty."""

    def __init__(self, release_dates: dict[int, dict] | None = None, fail_for: set[int] | None = None):
        self.release_dates = release_dates or {}
        self.fail_for = fail_for or set()
        self.calls: list[int] = []

    async def get_release_dates(self, movie_id: int) -> dict:
        self.calls.append(movie_id)
        if movie_id in self.fail_for:
            raise RuntimeError("tmdb down")
        return self.release_dates.get(movie_id, {"id": movie_id, "results": []})


def release_payload(rows: list[list[tuple[int, str]]]) -> dict:
    """rows: one entry per country, each a list of (release type, date) pairs."""
    return {
        "results": [
            {"iso_3166_1": f"C{i}", "release_dates": [{"type": t, "release_date": d} for t, d in row]}
            for i, row in enumerate(rows)
        ]
    }


def movie(tmdb_id: int, release_date: str = "2026-02-01") -> dict:
    return {"id": tmdb_id, "title": f"Movie {tmdb_id}", "release_date": release_date}


ON = UserSettings(catalogs=[], digital_release_only=True)


def run(items, tmdb, settings=ON, content_type="movie"):
    return asyncio.run(drop_unreleased_movies(items, tmdb, settings, content_type, now=NOW))


def test_summarize_picks_earliest_dates():
    payload = release_payload([[(3, "2026-02-01"), (4, "2026-12-01")], [(3, "2026-01-01"), (6, "2026-11-01")]])

    earliest_any, earliest_home = summarize_release_dates(payload)

    assert earliest_any == datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert earliest_home == datetime(2026, 11, 1, tzinfo=timezone.utc)


def test_has_home_release_decisions():
    past = datetime(2026, 6, 1, tzinfo=timezone.utc)
    future = datetime(2026, 12, 1, tzinfo=timezone.utc)
    old = datetime(2024, 1, 1, tzinfo=timezone.utc)

    assert has_home_release(past, past, NOW)  # home release already happened
    assert not has_home_release(past, future, NOW)  # only cinemas so far, home date announced
    assert not has_home_release(past, None, NOW)  # theatres only, no home date known
    assert not has_home_release(future, None, NOW)  # not released anywhere yet
    assert has_home_release(old, None, NOW)  # long out; assume available
    assert has_home_release(old, future, NOW)  # long out beats a stray future home date
    assert has_home_release(None, None, NOW)  # no data fails open


def test_filter_hides_recent_cinema_only_movies():
    tmdb = FakeTMDB(
        release_dates={
            1: release_payload([[(3, "2026-02-01"), (4, "2026-06-01")]]),  # digital since June
            2: release_payload([[(3, "2026-02-01"), (4, "2026-12-01")]]),  # digital in December
            3: release_payload([[(3, "2026-12-24")]]),  # premiere still ahead
        }
    )

    kept = run([movie(1), movie(2), movie(3)], tmdb)

    assert [m["id"] for m in kept] == [1]
    assert tmdb.calls == [1, 2, 3]


def test_filter_fails_open_on_missing_data_and_errors(caplog):
    empty = FakeTMDB()  # TMDB returns no release rows at all
    broken = FakeTMDB(fail_for={5})

    assert run([movie(4)], empty) == [movie(4)]
    assert run([movie(5)], broken) == [movie(5)]


def test_failed_lookups_are_logged_once_per_call():
    from loguru import logger

    messages: list[str] = []
    sink = logger.add(lambda m: messages.append(m.record["message"]), level="WARNING")
    try:
        run([movie(5), movie(6), movie(7)], FakeTMDB(fail_for={5, 6}))
    finally:
        logger.remove(sink)

    assert len(messages) == 1
    assert "2 of 3" in messages[0]


def test_old_movies_skip_the_lookup_entirely():
    tmdb = FakeTMDB()
    items = [movie(6, "1984-05-01"), movie(7, "2025-03-01"), movie(8, "")]

    kept = run(items, tmdb)

    assert kept == items
    # 2025 may still be inside the theatrical window, and "" is not a year, so
    # both go through the lookup, which finds nothing and keeps the movie.
    assert tmdb.calls == [7, 8]


def test_order_is_preserved():
    tmdb = FakeTMDB(
        release_dates={
            1: release_payload([[(3, "2026-02-01"), (4, "2026-06-01")]]),
            2: release_payload([[(3, "2026-02-01"), (4, "2026-06-01")]]),
            3: release_payload([[(3, "2026-02-01"), (4, "2026-12-01")]]),
        }
    )

    kept = run([movie(3), movie(1), movie(2)], tmdb)

    assert [m["id"] for m in kept] == [1, 2]


def test_filter_needs_the_setting_and_a_movie_row():
    cinema_only = FakeTMDB(release_dates={1: release_payload([[(3, "2026-12-24")]])})
    items = [movie(1)]

    assert run(items, cinema_only, settings=ON) == []
    assert run(items, cinema_only, settings=UserSettings(catalogs=[])) == items
    assert run(items, cinema_only, settings=None) == items
    assert run(items, cinema_only, content_type="series") == items
    assert run(items, cinema_only, content_type="all") == items

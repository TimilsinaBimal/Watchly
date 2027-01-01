import asyncio
import fnmatch
import json

import pytest

from app.core.constants import COWATCH_INDEX_KEY, COWATCH_OPTOUT_KEY, LIBRARY_BUCKETS_KEY
from app.services import cowatch


class FakeRedisClient:
    """The handful of commands the build uses, over plain dicts."""

    def __init__(self):
        self.strings: dict[str, str] = {}
        self.hashes: dict[str, dict[str, str]] = {}

    async def scan_iter(self, match, count=None):
        for key in list(self.strings):
            if fnmatch.fnmatchcase(key, match):
                yield key

    async def mget(self, keys):
        return [self.strings.get(key) for key in keys]

    async def get(self, key):
        return self.strings.get(key)

    async def set(self, key, value, ex=None):
        self.strings[key] = value

    async def delete(self, key):
        self.strings.pop(key, None)
        self.hashes.pop(key, None)

    async def hset(self, key, mapping):
        self.hashes.setdefault(key, {}).update(mapping)

    async def expire(self, key, ttl):
        return True

    async def rename(self, source, target):
        self.hashes[target] = self.hashes.pop(source)

    async def hmget(self, key, fields):
        return [self.hashes.get(key, {}).get(field) for field in fields]


@pytest.fixture
def redis(monkeypatch):
    client = FakeRedisClient()

    async def get_client():
        return client

    monkeypatch.setattr("app.services.cowatch.redis_service.get_client", get_client)
    monkeypatch.setattr("app.services.cowatch.settings.COWATCH_MIN_USERS", 3)
    return client


def add_account(client: FakeRedisClient, token: str, buckets: dict[str, str], content_type: str = "movie") -> None:
    client.strings[f"watchly:token:{token}"] = "{}"
    client.strings[LIBRARY_BUCKETS_KEY.format(token=token, content_type=content_type)] = json.dumps(buckets)


def index(client: FakeRedisClient, kind: str, content_type: str = "movie") -> dict[str, list]:
    stored = client.hashes.get(COWATCH_INDEX_KEY.format(kind=kind, content_type=content_type), {})
    return {title: json.loads(pairs) for title, pairs in stored.items()}


def test_loved_takes_liked_and_loved_and_watched_leaves_out_what_was_rated_low_or_only_saved():
    buckets = {"tt1": "l", "tt2": "k8", "tt3": "w", "tt4": "w3", "tt5": "a", "tt6": "l9.5", "tt7": "w7"}

    assert cowatch.titles_for("loved", buckets, "tok") == ["tt1", "tt2", "tt6"]
    assert cowatch.titles_for("watched", buckets, "tok") == ["tt1", "tt2", "tt3", "tt6", "tt7"]


def test_a_large_library_contributes_the_same_bounded_sample_every_day():
    buckets = {f"tt{n}": "w" for n in range(500)}

    first = cowatch.titles_for("watched", buckets, "tok_a")

    assert len(first) == cowatch.MAX_TITLES_PER_ACCOUNT
    assert cowatch.titles_for("watched", buckets, "tok_a") == first
    assert cowatch.titles_for("watched", buckets, "tok_b") != first


def test_a_title_held_by_too_few_accounts_is_not_kept():
    libraries = [["a", "b", "rare"], ["a", "b", "rare"], ["a", "b"], ["a", "b"]]

    neighbours = cowatch.count_neighbours(libraries, min_users=3)

    assert [title for title, _ in neighbours["a"]] == ["b"]
    assert "rare" not in neighbours


def test_two_common_titles_are_not_linked_when_too_few_accounts_hold_both():
    """Each title clears the threshold alone; the pair is what would describe two people."""
    libraries = [["x", "y"], ["x", "y"], ["x", "a"], ["x", "a"], ["y", "a"], ["y", "a"], ["x", "a"], ["y", "a"]]

    neighbours = cowatch.count_neighbours(libraries, min_users=3)

    assert [title for title, _ in neighbours["x"]] == ["a"]
    assert [title for title, _ in neighbours["y"]] == ["a"]


def test_a_title_everyone_has_does_not_outrank_a_specific_neighbour():
    # One fan skipped the companion, so by raw count the blockbuster is ahead 6 to 5.
    fans = [["niche", "companion", "blockbuster"]] * 5 + [["niche", "blockbuster"]]
    everyone_else = [["blockbuster", f"filler{n}"] for n in range(45)]

    neighbours = cowatch.count_neighbours(fans + everyone_else, min_users=3)

    assert [title for title, _ in neighbours["niche"]] == ["companion", "blockbuster"]


def test_the_build_counts_contributors_only_and_stores_no_account(redis):
    for n in range(4):
        add_account(redis, f"tok_{n}", {"tt1": "l", "tt2": "l", "tt3": "w"})
    for n in range(4):
        add_account(redis, f"tok_private_{n}", {"tt1": "l", "tt9": "l"})
        redis.strings[COWATCH_OPTOUT_KEY.format(token=f"tok_private_{n}")] = "1"

    asyncio.run(cowatch.build())

    assert [title for title, _ in index(redis, "loved")["tt1"]] == ["tt2"]
    assert {title for title, _ in index(redis, "watched")["tt1"]} == {"tt2", "tt3"}
    built = json.dumps(redis.hashes) + redis.strings["watchly:cowatch:meta"]
    assert "tok_" not in built and "tt9" not in built


def test_a_library_left_behind_by_a_deleted_account_is_not_counted(redis):
    for n in range(4):
        add_account(redis, f"tok_{n}", {"tt1": "l", "tt2": "l"})
    for n in range(4):
        add_account(redis, f"tok_gone_{n}", {"tt1": "l", "tt9": "l"})
        del redis.strings[f"watchly:token:tok_gone_{n}"]

    asyncio.run(cowatch.build())

    assert [title for title, _ in index(redis, "loved")["tt1"]] == ["tt2"]


def test_one_damaged_library_is_skipped_and_the_rest_still_build(redis):
    for n in range(4):
        add_account(redis, f"tok_{n}", {"tt1": "l", "tt2": "l"})
    add_account(redis, "tok_truncated", {})
    redis.strings[LIBRARY_BUCKETS_KEY.format(token="tok_truncated", content_type="movie")] = '{"tt1": "l", "tt'
    add_account(redis, "tok_bad_rating", {"tt1": "wx"})

    asyncio.run(cowatch.build())

    assert [title for title, _ in index(redis, "loved")["tt1"]] == ["tt2"]


def test_a_scan_that_lost_most_accounts_keeps_the_previous_index(redis):
    for n in range(6):
        add_account(redis, f"tok_{n}", {"tt1": "l", "tt2": "l"})
    asyncio.run(cowatch.build())
    before = index(redis, "loved")
    for n in range(2, 6):
        del redis.strings[LIBRARY_BUCKETS_KEY.format(token=f"tok_{n}", content_type="movie")]

    asyncio.run(cowatch.build())

    assert index(redis, "loved") == before != {}


def test_an_unreadable_opt_out_list_fails_the_build_instead_of_counting_everyone(redis):
    for n in range(4):
        add_account(redis, f"tok_{n}", {"tt1": "l", "tt2": "l"})

    def unreachable(match, count=None):
        raise ConnectionError("redis down")

    redis.scan_iter = unreachable

    with pytest.raises(ConnectionError):
        asyncio.run(cowatch.build())
    assert index(redis, "loved") == {}


def test_neighbours_add_up_across_seeds_and_never_return_a_seed(redis):
    redis.hashes[COWATCH_INDEX_KEY.format(kind="loved", content_type="movie")] = {
        "tt1": json.dumps([["tt2", 0.5], ["tt3", 0.4]]),
        "tt2": json.dumps([["tt3", 0.4], ["tt1", 0.5]]),
    }

    found = asyncio.run(cowatch.neighbours("loved", "movie", ["tt1", "tt2", "tt-unknown"]))

    assert found == {"tt3": 0.8}


def test_nothing_is_recommended_from_an_old_index_once_the_feature_is_off(monkeypatch, redis):
    redis.hashes[COWATCH_INDEX_KEY.format(kind="loved", content_type="movie")] = {"tt1": json.dumps([["tt2", 0.5]])}
    monkeypatch.setattr("app.services.cowatch.settings.COWATCH_ENABLED", False)

    assert asyncio.run(cowatch.neighbours("loved", "movie", ["tt1"])) == {}


def test_only_one_build_starts_while_one_is_running(monkeypatch, redis):
    started = []
    locks: dict[str, str] = {}

    async def set_nx(key, value, ttl=None):
        return locks.setdefault(key, value) is value and len(started) == 0

    async def fake_build():
        started.append(1)

    monkeypatch.setattr("app.services.cowatch.redis_service.set_nx", set_nx)
    monkeypatch.setattr("app.services.cowatch.build", fake_build)

    async def two_processes():
        for _ in range(2):
            monkeypatch.setattr("app.services.cowatch._next_trigger_check", 0.0)
            await cowatch.ensure_fresh()
            await cowatch._build_task

    asyncio.run(two_processes())

    assert started == [1]
    assert redis.strings["watchly:cowatch:build"] == "done"

import asyncio
import json
import math
import random
import sys
import time
from collections import Counter, defaultdict

from loguru import logger

from app.core.config import settings
from app.core.constants import (
    COWATCH_BUILD_LOCK_KEY,
    COWATCH_INDEX_KEY,
    COWATCH_INDEX_TTL_SECONDS,
    COWATCH_META_KEY,
    COWATCH_OPTOUT_KEY,
    LIBRARY_BUCKETS_KEY,
)
from app.services import cache_codec
from app.services.redis_service import redis_service
from app.services.token_store import token_store

KINDS = ("loved", "watched")
CONTENT_TYPES = ("movie", "series")

# One huge library must not outvote everyone else, and the counting cost grows
# with the square of this: 40k accounts at 100 titles is about 16 s per index.
MAX_TITLES_PER_ACCOUNT = 100
NEIGHBOURS_PER_TITLE = 30
BUILD_INTERVAL_SECONDS = 24 * 60 * 60
BUILD_LOCK_SECONDS = 15 * 60
# A process asks Redis whether a build is due at most this often.
TRIGGER_CHECK_SECONDS = 10 * 60
READ_BATCH = 500

_next_trigger_check = 0.0
_build_task: asyncio.Task | None = None


def counted(kind: str, bucket: str) -> bool:
    """Whether a title in this rating bucket counts towards an index.

    A bucket is a letter (a added, w watched, k liked, l loved) followed by the
    explicit rating when there is one. "loved" takes liked and loved titles.
    "watched" takes every watched title except one the user rated below 7, which
    says the opposite of "people like you watched this". Watchlist entries count
    for neither: they were not watched. The rows pick their seeds with this same
    rule, so what a user is matched on is what they were counted for.
    """
    if bucket[:1] not in ("kl" if kind == "loved" else "wkl"):
        return False
    return not (kind == "watched" and bucket[1:] and float(bucket[1:]) < 7)


def titles_for(kind: str, buckets: dict[str, str], token: str) -> list[str]:
    """The titles of one account that count towards one index."""
    titles = sorted(title for title, bucket in buckets.items() if counted(kind, bucket))
    if len(titles) <= MAX_TITLES_PER_ACCOUNT:
        return titles
    # Seeded by the account so the same titles are drawn every day: an unseeded
    # sample would reshuffle the whole index on each build.
    return random.Random(token).sample(titles, MAX_TITLES_PER_ACCOUNT)


def count_neighbours(libraries: list[list[str]], min_users: int) -> dict[str, list[tuple[str, float]]]:
    """For each title, the titles most often found alongside it, strongest first.

    A pair is kept only when at least `min_users` accounts hold both, so a
    neighbour can never describe a handful of people. The score is the cosine of
    the two titles' audiences, which stops a title everybody has watched from
    being everyone's nearest neighbour.
    """
    holders: dict[str, list[int]] = defaultdict(list)
    for account, titles in enumerate(libraries):
        for title in titles:
            holders[title].append(account)
    kept = {title for title, accounts in holders.items() if len(accounts) >= min_users}
    libraries = [[title for title in titles if title in kept] for titles in libraries]

    index: dict[str, list[tuple[str, float]]] = {}
    for title in kept:
        together: Counter[str] = Counter()
        for account in holders[title]:
            together.update(libraries[account])
        scored = [
            (other, count / math.sqrt(len(holders[title]) * len(holders[other])))
            for other, count in together.items()
            if count >= min_users and other != title
        ]
        if scored:
            scored.sort(key=lambda pair: pair[1], reverse=True)
            index[title] = [(other, round(score, 4)) for other, score in scored[:NEIGHBOURS_PER_TITLE]]
    return index


def _reduce(tokens: list[str], raws: list[str | None]) -> tuple[dict[str, list[list[str]]], int]:
    """Stored bucket maps reduced to the counted titles per index kind, and how many could not be read.

    Runs in a worker thread. Reducing straight away matters: the full maps of
    every account at once run to gigabytes, while the counted titles, interned so
    a title shared by thousands of accounts is one string, fit in tens of megabytes.
    """
    libraries: dict[str, list[list[str]]] = {kind: [] for kind in KINDS}
    unreadable = 0
    for token, raw in zip(tokens, raws):
        try:
            # A key that expired between the scan and the read is an account with no titles.
            buckets = json.loads(cache_codec.decode(raw)) if raw else {}
            titles = {kind: [sys.intern(title) for title in titles_for(kind, buckets, token)] for kind in KINDS}
        except ValueError:
            # One damaged record must not stop the index for everyone else.
            unreadable += 1
            continue
        for kind in KINDS:
            libraries[kind].append(titles[kind])
    return libraries, unreadable


async def _tokens(client, prefix: str, suffix: str = "") -> list[str]:
    return [
        key[len(prefix) : len(key) - len(suffix)]
        async for key in client.scan_iter(match=f"{prefix}*{suffix}", count=1000)
    ]


async def build() -> None:
    """Rebuild every co-watch index from the accounts that contribute.

    Uses the client directly, not redis_service.get: that one answers a connection
    error with None, and a build that mistook an outage for "nobody opted out" or
    "no accounts" would publish an index it must not.
    """
    client = await redis_service.get_client()
    previous = json.loads(await client.get(COWATCH_META_KEY) or "{}")
    # Only accounts that still exist: a library can outlive its account for up to
    # 90 days when the cleanup on delete fails, and a deleted account is not counted.
    contributors = set(await _tokens(client, token_store.KEY_PREFIX))
    contributors -= set(await _tokens(client, COWATCH_OPTOUT_KEY.format(token="")))
    accounts: dict[str, int] = {}

    for content_type in CONTENT_TYPES:
        prefix, suffix = LIBRARY_BUCKETS_KEY.format(token="\0", content_type=content_type).split("\0")
        tokens = [token for token in await _tokens(client, prefix, suffix) if token in contributors]
        accounts[content_type] = len(tokens)
        # A scan that came back far shorter than yesterday's is more likely a
        # Redis problem than half the users leaving; keep the index we have.
        if len(tokens) < previous.get(content_type, 0) / 2:
            logger.error(
                f"Co-watch build for {content_type} saw {len(tokens)} accounts, down from "
                f"{previous[content_type]}; keeping the previous index."
            )
            accounts[content_type] = previous[content_type]
            continue

        libraries: dict[str, list[list[str]]] = {kind: [] for kind in KINDS}
        unreadable = 0
        for start in range(0, len(tokens), READ_BATCH):
            batch = tokens[start : start + READ_BATCH]
            raws = await client.mget([f"{prefix}{token}{suffix}" for token in batch])
            reduced, skipped = await asyncio.to_thread(_reduce, batch, raws)
            unreadable += skipped
            for kind in KINDS:
                libraries[kind] += reduced[kind]
        if unreadable:
            logger.warning(f"Co-watch build skipped {unreadable} unreadable {content_type} libraries")

        for kind in KINDS:
            index = await asyncio.to_thread(count_neighbours, libraries[kind], settings.COWATCH_MIN_USERS)
            key = COWATCH_INDEX_KEY.format(kind=kind, content_type=content_type)
            if not index:
                await client.delete(key)
                continue
            # Built beside the live index and swapped in, so a reader never sees half of one.
            staging = f"{key}:staging"
            await client.delete(staging)
            fields = list(index.items())
            for start in range(0, len(fields), READ_BATCH):
                chunk = {title: json.dumps(pairs) for title, pairs in fields[start : start + READ_BATCH]}
                await client.hset(staging, mapping=chunk)
            await client.expire(staging, COWATCH_INDEX_TTL_SECONDS)
            await client.rename(staging, key)
            logger.info(f"Co-watch index {kind}/{content_type}: {len(index)} titles from {len(tokens)} accounts")

    # Expires with the index, so the account-count guard above cannot outlive the
    # index it protects and block every later build.
    await client.set(COWATCH_META_KEY, json.dumps(accounts), ex=COWATCH_INDEX_TTL_SECONDS)


async def _build_and_mark() -> None:
    client = await redis_service.get_client()
    try:
        await build()
    except Exception as e:
        # The lock is left to expire, which spaces retries 15 minutes apart.
        logger.error(f"Co-watch build failed ({type(e).__name__}); retrying when the lock expires.")
        return
    await client.set(COWATCH_BUILD_LOCK_KEY, "done", ex=BUILD_INTERVAL_SECONDS)


async def ensure_fresh() -> None:
    """Start the daily build if it is due and no other worker has it.

    Called from the catalog path, so it costs one Redis command per process every
    ten minutes and never waits for the build.
    """
    global _next_trigger_check, _build_task
    if not settings.COWATCH_ENABLED or time.monotonic() < _next_trigger_check:
        return
    _next_trigger_check = time.monotonic() + TRIGGER_CHECK_SECONDS
    if await redis_service.set_nx(COWATCH_BUILD_LOCK_KEY, "running", BUILD_LOCK_SECONDS):
        # Kept in a module global: the loop holds tasks weakly, and an
        # unreferenced one can be collected mid-build.
        _build_task = asyncio.create_task(_build_and_mark())


async def neighbours(kind: str, content_type: str, seeds: list[str]) -> dict[str, float]:
    """Titles found alongside the seeds, scored by the summed strength of every seed that points at them."""
    # Checked here too: an operator who turns the feature off should not have the
    # last index served for the week it takes to expire.
    if not seeds or not settings.COWATCH_ENABLED:
        return {}
    client = await redis_service.get_client()
    rows = await client.hmget(COWATCH_INDEX_KEY.format(kind=kind, content_type=content_type), seeds)
    support: dict[str, float] = defaultdict(float)
    for row in rows:
        for title, score in json.loads(row) if row else ():
            support[title] += score
    for seed in seeds:
        support.pop(seed, None)
    return dict(support)

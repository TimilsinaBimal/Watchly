import asyncio
import math
from datetime import datetime, timedelta, timezone

import pytest

from app.core.settings import UserSettings
from app.models.history import WatchHistory, WatchHistoryItem
from app.services.profile.service import ProfileService
from app.services.stremio.library import watch_history_to_library_collection

TOKEN = "tok_taste_memory"
OLD_GENRE, NEW_GENRE = 18, 28


class FakeRedis:
    def __init__(self):
        self.data: dict[str, str] = {}

    async def get(self, key: str):
        return self.data.get(key)

    async def set(self, key: str, value, ttl=None):
        self.data[key] = value
        return True

    async def delete(self, key: str):
        self.data.pop(key, None)

    async def expire(self, key: str, ttl: int):
        return True


@pytest.fixture
def fake_redis(monkeypatch):
    fake = FakeRedis()
    for name in ("get", "set", "delete", "expire"):
        monkeypatch.setattr(f"app.services.user_cache.redis_service.{name}", getattr(fake, name))
    return fake


class OneGenreVectorizer:
    """The old title is the only one in OLD_GENRE, so that score is its weight alone."""

    async def extract_features(self, scored):
        return {"genres": [OLD_GENRE if scored.item.id == "tt0000001" else NEW_GENRE]}


def watched(imdb_id: str, days_ago: int) -> WatchHistoryItem:
    return WatchHistoryItem(
        imdb_id=imdb_id,
        type="movie",
        name=imdb_id,
        watch_count=1,
        completion=1.0,
        last_watched=datetime.now(timezone.utc) - timedelta(days=days_ago),
        source="trakt",
    )


def old_to_new_ratio(taste_memory: str, days_old: int) -> float:
    library = watch_history_to_library_collection(
        WatchHistory(items=[watched("tt0000001", days_old), watched("tt0000002", 0)], source="trakt")
    )
    settings = UserSettings(catalogs=[], watch_history_source="trakt", taste_memory=taste_memory)
    service = ProfileService(taste_memory=settings.taste_memory)
    service.builder.vectorizer = OneGenreVectorizer()

    profile, _, _ = asyncio.run(service.build_and_cache_profile(TOKEN, "movie", library, user_settings=settings))
    return profile.genre_scores[OLD_GENRE] / profile.genre_scores[NEW_GENRE]


@pytest.mark.parametrize(("taste_memory", "days"), [("recent", 30), ("balanced", 180), ("long", 365)])
def test_each_setting_decays_a_watch_at_its_own_rate(fake_redis, taste_memory, days):
    assert old_to_new_ratio(taste_memory, days_old=45) == pytest.approx(math.exp(-45 / days))


def test_a_watch_never_fades_below_a_tenth(fake_redis):
    assert old_to_new_ratio("recent", days_old=400) == pytest.approx(0.1)

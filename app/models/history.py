from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


def parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


class WatchHistoryItem(BaseModel):
    """Unified watch history item from any source (Stremio, Trakt, Simkl, MDBList, Nuvio, Scrob)."""

    imdb_id: str  # tt1234567
    type: str  # "movie" | "series"
    name: str
    rating: float | None = None  # 1-10 explicit rating (None = unrated)
    watch_count: int = 1
    completion: float = 1.0  # 0.0-1.0 (fraction of content watched)
    last_watched: datetime | None = None
    source: Literal["stremio", "trakt", "simkl", "mdblist", "nuvio", "scrob"] = "stremio"


class WatchHistory(BaseModel):
    """Collection of watch history items from a single source."""

    items: list[WatchHistoryItem] = Field(default_factory=list)
    source: Literal["stremio", "trakt", "simkl", "mdblist", "nuvio", "scrob"] = "stremio"

    def imdb_ids(self) -> set[str]:
        return {i.imdb_id for i in self.items}

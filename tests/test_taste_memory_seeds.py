from datetime import datetime, timedelta, timezone

import pytest

from app.models.library import LibraryCollection, StremioLibraryItem, StremioState
from app.services.profile.sampling import sample_items
from app.services.profile.scoring import ScoringService


def watched(item_id: str, days_ago: int, times: int) -> StremioLibraryItem:
    return StremioLibraryItem(
        _id=item_id,
        type="movie",
        name=item_id,
        temp=False,
        removed=False,
        state=StremioState(
            duration=6000,
            timeWatched=6000,
            overallTimeWatched=6000 * times,
            timesWatched=times,
            lastWatched=datetime.now(timezone.utc) - timedelta(days=days_ago),
        ),
    )


@pytest.mark.parametrize(("taste_memory", "strongest"), [("recent", "seen-last-week"), ("long", "old-favourite")])
def test_the_strongest_title_follows_taste_memory(taste_memory, strongest):
    """A film watched three times 200 days ago against one watched once last week."""
    library = LibraryCollection(watched=[watched("seen-last-week", 5, 1), watched("old-favourite", 200, 3)])

    [top] = sample_items(library, "movie", ScoringService(taste_memory), max_items=1)

    assert top.item.id == strongest


def test_recent_keeps_the_scores_it_always_gave():
    item = watched("tt1", 60, 1)

    assert ScoringService().process_item(item).score == ScoringService("recent").process_item(item).score
    assert ScoringService("balanced").process_item(item).score > ScoringService("recent").process_item(item).score

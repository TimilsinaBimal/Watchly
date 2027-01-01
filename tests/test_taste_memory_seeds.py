import random
from datetime import datetime, timedelta, timezone

import pytest

from app.core.settings import get_default_settings
from app.models.library import LibraryCollection, StremioLibraryItem, StremioState
from app.services.profile.sampling import sample_items
from app.services.profile.scoring import ScoringService
from app.services.recommendation.candidate_sources import CandidateFetcher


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


def unrated_library(titles: int) -> LibraryCollection:
    """What Nuvio hands over: no ratings, each title watched once, one every three days."""
    return LibraryCollection(watched=[watched(f"tt{n}", n * 3, 1) for n in range(titles)], source="nuvio")


def seeds(taste_memory: str, library: LibraryCollection) -> list[int]:
    settings = get_default_settings()
    settings.taste_memory = taste_memory
    fetcher = CandidateFetcher(None, settings, ScoringService(taste_memory))
    return [int(scored.item.id[2:]) for scored in fetcher.seed_items(library, "movie")]


def test_recent_seeds_are_the_strongest_titles_as_before():
    assert sorted(seeds("recent", unrated_library(400))) == list(range(15))


def test_a_long_memory_seeds_from_older_titles_of_an_unrated_library():
    random.seed(240)
    library = unrated_library(400)

    picked = [n for _ in range(200) for n in seeds("long", library)]

    assert len(seeds("long", library)) == 15
    older_than_the_recent_fifteen = sum(n >= 15 for n in picked) / len(picked)
    assert older_than_the_recent_fifteen > 0.5
    # Still a memory, not a shuffle: the newest hundred are drawn more than the oldest hundred.
    assert sum(n < 100 for n in picked) > 1.5 * sum(n >= 300 for n in picked)

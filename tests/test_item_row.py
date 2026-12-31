import asyncio

from app.core.settings import get_default_settings
from app.services.recommendation.item_based import ItemBasedService

SEED = 100


class FakeTMDB:
    """Three pages of twenty recommendations for the seed, and details for any id."""

    def __init__(self):
        self.detail_calls = 0

    async def find_by_imdb_id(self, imdb_id: str):
        return SEED, "movie"

    async def get_recommendations(self, tmdb_id: int, media_type: str, page: int = 1):
        first = 1000 + (page - 1) * 20
        return {
            "results": [
                {"id": n, "genre_ids": [18], "vote_average": 8.0, "vote_count": 900, "release_date": "2015-01-01"}
                for n in range(first, first + 20)
            ]
        }

    async def get_similar(self, tmdb_id: int, media_type: str, page: int = 1):
        return {"results": []}

    async def get_release_dates(self, movie_id: int):
        return {"results": []}

    async def get_movie_details(self, tmdb_id: int):
        self.detail_calls += 1
        return {
            "id": tmdb_id,
            "title": str(tmdb_id),
            "genres": [],
            "vote_average": 8.0,
            "vote_count": 900,
            "external_ids": {"imdb_id": f"tt{tmdb_id}"},
        }

    async def get_images_for_title(self, media_type: str, tmdb_id: int, language: str):
        return {}


def test_item_row_is_a_full_row_of_unwatched_titles_for_a_bounded_number_of_lookups():
    tmdb = FakeTMDB()
    service = ItemBasedService(tmdb, get_default_settings())

    row = asyncio.run(
        service.get_recommendations_for_item(
            "tt0000100", "movie", watched_tmdb={1001}, watched_imdb={"tt1000", "tt1002"}, limit=20
        )
    )

    ids = [meta["id"] for meta in row]
    assert len(ids) == 20
    # 1001 is watched by TMDB id, 1000 and 1002 by IMDb id, and the seed is never its own answer.
    assert not {"tt1000", "tt1001", "tt1002", f"tt{SEED}"} & set(ids)
    # Sixty candidates came back; a row of twenty costs two batches, not sixty lookups.
    assert tmdb.detail_calls == 40

import pytest

from app.core.settings import CatalogConfig, UserSettings
from app.services.recommendation.catalog_utils import shuffle_data_if_needed


def orders(catalog_id: str, shuffle: bool) -> int:
    config_id = {"watchly.item.2": "watchly.item", "watchly.theme.1": "watchly.theme"}.get(catalog_id, catalog_id)
    user_settings = UserSettings(catalogs=[CatalogConfig(id=config_id, shuffle=shuffle)])
    return len(
        {
            tuple(m["id"] for m in shuffle_data_if_needed(user_settings, catalog_id, [{"id": n} for n in range(20)]))
            for _ in range(6)
        }
    )


@pytest.mark.parametrize("catalog_id", ["watchly.rec", "watchly.item.2", "watchly.theme.1", "watchly.cowatch.loved"])
def test_shuffle_applies_to_a_row_served_under_a_slot_id(catalog_id):
    """Item and theme rows are served as watchly.item.<slot> and watchly.theme.<slot>
    while their settings are stored under the bare id."""
    assert orders(catalog_id, shuffle=True) > 1
    assert orders(catalog_id, shuffle=False) == 1

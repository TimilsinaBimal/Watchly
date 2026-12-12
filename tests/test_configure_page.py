import importlib

from fastapi.testclient import TestClient

from app.core.app import app

client = TestClient(app)
app_module = importlib.import_module("app.core.app")


def test_configure_page_bootstraps_current_year_and_year_defaults(monkeypatch):
    async def fake_fetch_languages_list():
        return [{"iso_639_1": "en-US", "language": "English", "country": "US"}]

    async def fake_count_users():
        return 7

    monkeypatch.setattr(app_module, "fetch_languages_list", fake_fetch_languages_list)
    monkeypatch.setattr(app_module.token_store, "count_users", fake_count_users)

    response = client.get("/configure")

    assert response.status_code == 200
    html = response.text
    assert 'window.YEAR_RANGE_DEFAULTS = {"min": 1970, "max": ' in html
    assert "window.MAX_ITEM_ROWS = 3;" in html
    assert '"rows": 1' in html
    assert 'id="imdbRatingMin" type="number" min="0" max="10" step="0.1"' in html
    assert 'id="yearMin" min="1900" max="' in html
    assert 'id="yearMax" min="1900"' in html
    assert 'value="1970" step="1" aria-label="Earliest release year"' in html


def test_changelog_page_renders_markdown():
    response = client.get("/changelog")

    assert response.status_code == 200
    assert "<h2>1.14.0" in response.text


def test_self_host_page_links_the_vercel_deploy_flow():
    response = client.get("/self-host")

    assert response.status_code == 200
    assert (
        'href="https://vercel.com/new/clone?repository-url=https%3A%2F%2Fgithub.com%2FTimilsinaBimal%2FWatchly&amp;'
        in response.text
    )
    assert "integrationSlug%22%3A%22redis" in response.text


def test_static_files_require_revalidation():
    # A cached stale ES module against a newer backend broke saves (#167);
    # no-cache makes browsers revalidate each module against its ETag.
    response = client.get("/app/static/js/main.js")

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-cache"
    assert "etag" in response.headers


def test_user_counts_are_shown_compactly():
    compact = importlib.import_module("app.core.app").compact_number

    assert [compact(n) for n in (999, 1000, 1234, 10_100, 2_500_000)] == ["999", "1K", "1.2K", "10.1K", "2.5M"]

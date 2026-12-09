"""Tests for the FastAPI + HTMX web dashboard (web/app.py).

Tests all routes, HTMX partials, API endpoint, template helpers, and query helpers.
Uses FastAPI TestClient against the real database (no DB-layer mocks).

Each test runs against a private, pristine database provided by the
``fresh_db`` fixture (conftest.py): the canonical countries + 20 BG cities
seed is present, the mutable tables start empty, and the database is dropped
on teardown.  Tests seed their own websites / discovery_log rows and query
actual city IDs instead of hard-coding primary keys; no manual cleanup is
needed and exact-count assertions are safe.
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import asyncpg
import httpx
import pytest
from fastapi.testclient import TestClient

from agency_audit.config import settings
from agency_audit.phorge import ConduitError, PhorgeTask
from agency_audit.places import Place, record_place, refresh_places
from agency_audit.sources import store_failure, store_refresh
from agency_audit.web.app import WebsitesPage, _population, _score_color, _status_badge, app
from tests.db_helpers import insert_city, link_city

# ──────────────────────────────────────────────────────────────────────
# Client fixture — the FastAPI app runs against the per-test database
# ──────────────────────────────────────────────────────────────────────


@pytest.fixture
def client(fresh_db: asyncpg.Connection) -> TestClient:
    """TestClient wired to the per-test database.

    Depending on ``fresh_db`` redirects ``get_pool()`` onto this test's
    private database and drops it (with its pool) afterwards, so the app
    reads and writes an isolated, pristine dataset.

    A test that sends more than one request sends them inside ``with client:``:
    outside it, each request runs on a new event loop, and the app's pool stays
    bound to the loop of the first request.
    """
    return TestClient(app)


# ──────────────────────────────────────────────────────────────────────
# Seeding helpers — write on fresh_db's connection (committed, autocommit)
# so the web app's own pool sees the rows.
# ──────────────────────────────────────────────────────────────────────


@pytest.fixture
async def sofia_city_id(fresh_db: asyncpg.Connection) -> int:
    """Sofia's primary key in this test's database."""
    sid: int | None = await fresh_db.fetchval(
        "SELECT id FROM cities WHERE country = 'BG' AND slug = 'sofia'"
    )
    assert sid is not None, "Sofia must exist in the seeded database"
    return sid


@pytest.fixture
async def _test_website(fresh_db: asyncpg.Connection) -> int:
    """Insert a test website and return its id."""
    row = await fresh_db.fetchrow(
        """\
        INSERT INTO websites (url, url_key, label, score, audit_data, audit_status)
        VALUES ('https://test-website.example.com', 'test-website.example.com', 'Test Agency', 75,
                '{"score":75,"modules":{}}', 'audited')
        RETURNING id\
        """
    )
    website_id: int = row["id"]
    return website_id


@pytest.fixture
async def _test_website_with_listing_fields(
    fresh_db: asyncpg.Connection, sofia_city_id: int
) -> int:
    """Insert a test website with listings_have_prices and listings_have_locations
    set to true in audit_data, and link it to Sofia."""
    audit_data = {
        "score": 80,
        "listings_have_prices": True,
        "listings_have_locations": True,
        "listings_have_images": False,
    }
    row = await fresh_db.fetchrow(
        """\
        INSERT INTO websites (url, url_key, label, score, audit_data, audit_status)
        VALUES ($1, $2, $3, $4, $5, 'audited')
        RETURNING id\
        """,
        "https://price-location-test.example.com",
        "price-location-test.example.com",
        "Price & Location Agency",
        80,
        json.dumps(audit_data),
    )
    website_id: int = row["id"]
    await link_city(fresh_db, website_id, sofia_city_id)
    return website_id


async def _bg_city_id(conn: asyncpg.Connection, slug: str) -> int:
    """The id of the seeded BG city with this slug."""
    city_id: int = await conn.fetchval(
        "SELECT id FROM cities WHERE country = 'BG' AND slug = $1", slug
    )
    return city_id


@pytest.fixture
async def _seed_bg_website(fresh_db: asyncpg.Connection) -> int:
    """Insert a test website linked to Sofia and return its id."""
    city_id = await fresh_db.fetchval(
        "SELECT id FROM cities WHERE country = 'BG' AND slug = 'sofia'"
    )
    assert city_id is not None, "Sofia must exist in the seeded database"
    row = await fresh_db.fetchrow(
        """\
        INSERT INTO websites (url, url_key, label, score, audit_status)
        VALUES ('https://test-bg.example.com', 'test-bg.example.com',
            'Example BG Agency', 42, 'audited')
        RETURNING id\
        """
    )
    website_id: int = row["id"]
    await link_city(fresh_db, website_id, city_id)
    return website_id


@pytest.fixture
async def _test_brussels_city(fresh_db: asyncpg.Connection) -> int:
    """Insert a test Brussels (BE) city and return its id."""
    return await insert_city(
        fresh_db, "test-brussels", 1000000, country="BE", label="Brussels (test)"
    )


@pytest.fixture
async def _test_city_in_progress(fresh_db: asyncpg.Connection, _test_brussels_city: int) -> int:
    """Set the test Brussels city to 'in_progress'."""
    await fresh_db.execute(
        "UPDATE cities SET discovery_status = 'in_progress' WHERE id = $1",
        _test_brussels_city,
    )
    return _test_brussels_city


@pytest.fixture
async def _test_city_done(fresh_db: asyncpg.Connection, _test_brussels_city: int) -> int:
    """Set the test Brussels city to 'done'."""
    await fresh_db.execute(
        "UPDATE cities SET discovery_status = 'done' WHERE id = $1",
        _test_brussels_city,
    )
    return _test_brussels_city


# ──────────────────────────────────────────────────────────────────────
# Template helpers (no database needed)
# ──────────────────────────────────────────────────────────────────────


def test_score_color_success() -> None:
    assert _score_color(50) == "text-success"
    assert _score_color(80) == "text-success"
    assert _score_color(100) == "text-success"


def test_score_color_warning() -> None:
    assert _score_color(20) == "text-warning"
    assert _score_color(49) == "text-warning"


def test_score_color_secondary() -> None:
    assert _score_color(0) == "text-secondary"
    assert _score_color(19) == "text-secondary"


def test_score_color_danger() -> None:
    assert _score_color(-10) == "text-danger"
    assert _score_color(-1) == "text-danger"


def test_population_filter() -> None:
    assert _population(1286383) == "1,286,383"
    assert _population(None) == "—"


def test_status_badge_known() -> None:
    result = str(_status_badge("pending"))
    assert "bg-secondary" in result
    assert "Pending" in result

    result = str(_status_badge("audited"))
    assert "bg-success" in result
    assert "Audited" in result

    result = str(_status_badge("failed"))
    assert "bg-danger" in result
    assert "Failed" in result

    result = str(_status_badge("skipped"))
    assert "bg-warning" in result
    assert "Skipped" in result

    result = str(_status_badge("in_progress"))
    assert "bg-info" in result
    assert "In Progress" in result

    result = str(_status_badge("found"))
    assert "bg-primary" in result
    assert "Found" in result

    result = str(_status_badge("searched"))
    assert "bg-secondary" in result
    assert "Searched" in result


def test_status_badge_unknown() -> None:
    result = str(_status_badge("unknown_status"))
    assert "bg-secondary" in result
    assert "Unknown Status" in result


# ──────────────────────────────────────────────────────────────────────
# Route: / (overview)
# ──────────────────────────────────────────────────────────────────────


def test_overview_route_templates_exist(client: TestClient) -> None:
    """Sanity check: the overview page renders with real (seeded) data."""
    response = client.get("/")
    assert response.status_code == 200
    assert "<html" in response.text.lower() or "DOCTYPE" in response.text


# ──────────────────────────────────────────────────────────────────────
# Route: /countries
# ──────────────────────────────────────────────────────────────────────


def test_countries_route(client: TestClient) -> None:
    """Countries page renders with seeded active countries."""
    response = client.get("/countries")
    assert response.status_code == 200


async def test_countries_show_the_refresh_of_each_source(
    client: TestClient, fresh_db: asyncpg.Connection
) -> None:
    """A country shows its last refresh, and the attempt that failed since."""
    no_cities = "RS has no cities: import them first with agency-audit import-cities"
    long_error = "IO Error: " + "x" * 200
    await store_refresh(fresh_db, "overture", "ES", "2026-11-18.0", 50115)
    await store_refresh(fresh_db, "overture", "BG", "2026-10-21.0", 900)
    await store_failure(fresh_db, "overture", "BG", "2026-11-18.0", long_error)
    await store_failure(fresh_db, "overture", "RS", "2026-11-18.0", no_cities)

    with client:
        countries = client.get("/countries").text
        bg = client.get("/country/BG").text
        be = client.get("/country/BE").text

    date = r"\d{4}-\d{2}-\d{2}"
    assert "<th>Places refreshed</th>" in countries
    assert re.search(rf"{date}, Overture Maps 2026-11-18\.0\s", countries)
    assert re.search(rf"{date}, Overture Maps 2026-10-21\.0\s", countries)
    assert re.search(
        rf"Failed {date}, Overture Maps 2026-11-18\.0: RS has no cities: import", countries
    )
    assert "Not refreshed yet" in countries
    # A long error is cut in the table and whole on the page of the country.
    assert long_error not in re.sub(r'title="[^"]*"', "", countries)
    assert re.search(
        rf"Failed {date}, Overture Maps 2026-11-18\.0: IO Error: x+\.\.\.\s", countries
    )
    assert re.search(
        rf"Places last refreshed on {date} from Overture Maps release 2026-10-21\.0\.", bg
    )
    assert re.search(
        rf"The refresh from Overture Maps release 2026-11-18\.0 failed on {date}:"
        r" IO Error: x{200}\s",
        bg,
    )
    assert "refreshed" not in be
    assert "failed" not in be


def test_countries_rows_link_to_country(client: TestClient) -> None:
    """Each country row has a real link to its detail page, not a script handler."""
    response = client.get("/countries")
    assert '<a href="/country/BG"' in response.text
    assert "onclick" not in response.text


# ──────────────────────────────────────────────────────────────────────
# Route: /country/{iso}
# ──────────────────────────────────────────────────────────────────────


def test_country_detail_route_found(client: TestClient) -> None:
    """Country detail page for a seeded country (BG)."""
    response = client.get("/country/BG")
    assert response.status_code == 200
    assert 'hx-get="/htmx/country/BG/websites?page=1"' in response.text


def test_country_detail_route_not_found(client: TestClient) -> None:
    """Non-existent country returns 404."""
    response = client.get("/country/XX")
    assert response.status_code == 404


def test_country_detail_cities_link_to_city_page(client: TestClient) -> None:
    """The city name in the Cities table links to the city page."""
    response = client.get("/country/BG")
    assert '<a href="/country/BG/sofia"' in response.text


# ──────────────────────────────────────────────────────────────────────
# Route: /country/{iso}/{city_slug}
# ──────────────────────────────────────────────────────────────────────


@pytest.fixture
async def _seed_plovdiv_website(fresh_db: asyncpg.Connection) -> int:
    """Insert a test website linked to Plovdiv and return its id."""
    website_id: int = await fresh_db.fetchval(
        """\
        INSERT INTO websites (url, url_key, label, score, audit_status)
        VALUES ('https://test-plovdiv.example.com', 'test-plovdiv.example.com',
            'Example Plovdiv Agency', 30, 'audited')
        RETURNING id\
        """
    )
    await link_city(fresh_db, website_id, await _bg_city_id(fresh_db, "plovdiv"))
    return website_id


def test_city_page_lists_only_its_websites(
    client: TestClient, _seed_bg_website: int, _seed_plovdiv_website: int
) -> None:
    """The city page shows the city's websites, not those of other cities of the country."""
    response = client.get("/country/BG/sofia")
    assert response.status_code == 200
    assert "Sofia" in response.text
    assert 'href="/country/BG"' in response.text
    assert f'href="/website/{_seed_bg_website}"' in response.text
    assert f'href="/website/{_seed_plovdiv_website}"' not in response.text
    assert 'hx-get="/htmx/country/BG/sofia/websites?page=1"' in response.text
    assert f"/htmx/country/BG/websites/{_seed_bg_website}/audit" in response.text


async def test_city_page_shows_website_of_several_cities_on_each(
    client: TestClient, fresh_db: asyncpg.Connection, _seed_bg_website: int
) -> None:
    """A website linked to two cities shows on the page of each."""
    await link_city(fresh_db, _seed_bg_website, await _bg_city_id(fresh_db, "plovdiv"))
    # One event loop for both requests: the app's pool is bound to the loop it was created on.
    with client:
        for slug in ("sofia", "plovdiv"):
            response = client.get(f"/country/BG/{slug}")
            assert response.status_code == 200
            assert response.text.count(f'href="/website/{_seed_bg_website}"') == 1


@pytest.mark.parametrize(
    "path",
    [
        "/country/BG/no-such-city",
        "/country/XX/sofia",
        "/country/BG/test-brussels",
        "/htmx/country/BG/no-such-city/websites",
        "/htmx/country/BG/test-brussels/websites",
    ],
)
def test_city_page_and_partial_unknown_city_404(
    client: TestClient, _test_brussels_city: int, path: str
) -> None:
    """An unknown country, an unknown slug or the slug of another country's city is 404."""
    assert client.get(path).status_code == 404


def test_htmx_city_websites_lists_only_its_websites(
    client: TestClient, _seed_bg_website: int, _seed_plovdiv_website: int
) -> None:
    """The city partial returns the city's Websites table with its own refresh URL."""
    response = client.get("/htmx/country/BG/plovdiv/websites")
    assert response.status_code == 200
    assert 'id="websites-table"' in response.text
    assert 'hx-get="/htmx/country/BG/plovdiv/websites?page=1"' in response.text
    assert f'href="/website/{_seed_plovdiv_website}"' in response.text
    assert f'href="/website/{_seed_bg_website}"' not in response.text


# ──────────────────────────────────────────────────────────────────────
# Route: /website/{website_id}
# ──────────────────────────────────────────────────────────────────────


def test_website_detail_route_found(client: TestClient, _test_website: int) -> None:
    """Website detail page for an existing website."""
    response = client.get(f"/website/{_test_website}")
    assert response.status_code == 200


async def _add_places_to_bg_website(conn: asyncpg.Connection) -> None:
    """Give the website of ``_seed_bg_website`` two Overture places and an OSM place."""
    await conn.execute(
        """\
        INSERT INTO places (source, source_id, url, url_key, name, address, phone, confidence)
        VALUES ('overture', 'ov-retiro', 'https://test-bg.example.com/retiro',
                'test-bg.example.com', 'Agencia Retiro', 'Calle Retiro 1', '+34 91 000', 0.8),
               ('overture', 'ov-low', 'https://test-bg.example.com/low',
                'test-bg.example.com', 'Low Name', NULL, '+34 low', 0.2),
               ('osm', 'node/42', 'https://test-bg.example.com', 'test-bg.example.com',
                'OSM Name', NULL, '+34 osm', 1.0)\
        """
    )


async def test_website_page_shows_name_and_phone_of_most_confident_place(
    client: TestClient, fresh_db: asyncpg.Connection, _seed_bg_website: int
) -> None:
    """The name, phone and address come from the place with the highest confidence, OSM
    records last; every place of the website is listed."""
    await _add_places_to_bg_website(fresh_db)

    html = client.get(f"/website/{_seed_bg_website}").text

    assert '<h2 class="mb-0">🌐 Agencia Retiro</h2>' in html
    assert "<td>+34 91 000</td>" in html
    assert "<td>Calle Retiro 1</td>" in html
    for listed in ("OSM Name", "node/42", "Low Name", "Example BG Agency"):
        assert listed in html, listed
    assert "<td>+34 osm</td>" not in html
    assert "No longer found by any source" not in html


async def test_website_page_of_a_website_without_places_says_no_source_finds_it(
    client: TestClient, fresh_db: asyncpg.Connection
) -> None:
    """A website with a Phorge task stays when its places are gone."""
    website_id = await fresh_db.fetchval(
        "INSERT INTO websites (url, url_key, label, phorge_task_id)"
        " VALUES ('https://gone-test.example.com/', 'gone-test.example.com', 'Gone', 12)"
        " RETURNING id"
    )

    html = client.get(f"/website/{website_id}").text

    assert "No longer found by any source" in html


async def test_website_with_a_phorge_task_stays_in_its_lists_when_no_source_finds_it(
    client: TestClient, fresh_db: asyncpg.Connection
) -> None:
    """The refresh keeps the place that lists the website; its page says it was not found."""

    async def refresh(*ids: str) -> None:
        places = [
            Place(
                "overture",
                id,
                f"https://{id}-test.bg/",
                f"Agency {id}",
                lat=42.6977,
                lng=23.3219,
                country="BG",
            )
            for id in ids
        ]
        async with fresh_db.transaction():
            await refresh_places(fresh_db, "overture", "BG", places)
            await store_refresh(fresh_db, "overture", "BG", "2026-11-18.0", len(places))

    await refresh("linked", "other")
    linked = await fresh_db.fetchval(
        "UPDATE websites SET phorge_task_id = 12 WHERE url_key = 'linked-test.bg' RETURNING id"
    )
    other = await fresh_db.fetchval("SELECT id FROM websites WHERE url_key = 'other-test.bg'")

    await refresh("other")

    with client:
        country = client.get("/htmx/country/BG/websites").text
        city = client.get("/htmx/country/BG/sofia/websites").text
        linked_page = client.get(f"/website/{linked}").text
        other_page = client.get(f"/website/{other}").text

    assert f'href="/website/{linked}"' in country
    assert f'href="/website/{linked}"' in city
    assert ">Agency linked</a>" in city
    assert "No longer found by any source. This website is kept because a scraper" in linked_page
    assert "Not in the latest Overture Maps data. Last seen on 20" in linked_page
    assert "No longer found" not in other_page
    assert "Not in the latest" not in other_page


async def test_country_websites_list_a_website_whose_place_has_no_city(
    client: TestClient, fresh_db: asyncpg.Connection
) -> None:
    """A place outside every city is a place of its country."""
    website_id = await fresh_db.fetchval(
        "INSERT INTO websites (url, url_key, label)"
        " VALUES ('https://rural-test.example.com/', 'rural-test.example.com', 'Rural')"
        " RETURNING id"
    )
    await fresh_db.execute(
        "INSERT INTO places (source, source_id, url, url_key, name, country)"
        " VALUES ('overture', 'ov-rural', 'https://rural-test.example.com/',"
        " 'rural-test.example.com', 'Rural Agency', 'BG')"
    )

    with client:
        bg = client.get("/htmx/country/BG/websites").text
        be = client.get("/htmx/country/BE/websites").text

    assert f'href="/website/{website_id}"' in bg
    assert f'href="/website/{website_id}"' not in be


async def test_websites_table_shows_name_of_most_confident_place(
    client: TestClient, fresh_db: asyncpg.Connection, _seed_bg_website: int
) -> None:
    await _add_places_to_bg_website(fresh_db)

    html = client.get("/htmx/country/BG/websites").text

    assert ">Agencia Retiro</a>" in html
    assert "Example BG Agency" not in html


async def test_website_page_lists_cities_with_sources(
    client: TestClient, fresh_db: asyncpg.Connection, _seed_bg_website: int
) -> None:
    """A city is listed once, with the sources of the active places of the website there."""
    await fresh_db.execute(
        "INSERT INTO places (source, source_id, url_key, city_id) "
        "VALUES ('osm', 'node/7', 'test-bg.example.com', $1)",
        await _bg_city_id(fresh_db, "sofia"),
    )

    html = client.get(f"/website/{_seed_bg_website}").text

    assert html.count("<strong>Sofia</strong>") == 1
    assert "<small>google, osm</small>" in html


def test_website_detail_route_not_found(client: TestClient) -> None:
    """Non-existent website returns 404."""
    response = client.get("/website/99999")
    assert response.status_code == 404


def test_website_detail_listings_price_location_yes(
    client: TestClient, _test_website_with_listing_fields: int
) -> None:
    """The detail page renders '✓ Yes' for Price and Location when
    listings_have_prices and listings_have_locations are true in audit_data."""
    response = client.get(f"/website/{_test_website_with_listing_fields}")
    assert response.status_code == 200
    html = response.text
    assert "Listings Have Price" in html
    assert "Listings Have Location" in html
    # Confirm Yes appears within the same row as each label (anchored to
    # the next row label so the match cannot cross a </tr> boundary).
    assert re.search(r"Listings Have Price.*?✓ Yes.*?Listings Have Location", html, re.DOTALL)
    assert re.search(r"Listings Have Location.*?✓ Yes.*?Listings Have Images", html, re.DOTALL)


# ──────────────────────────────────────────────────────────────────────
# Route: /discovery
# ──────────────────────────────────────────────────────────────────────


def test_discovery_route(client: TestClient) -> None:
    """Discovery queue page renders with seeded data."""
    response = client.get("/discovery")
    assert response.status_code == 200


# ──────────────────────────────────────────────────────────────────────
# HTMX partials
# ──────────────────────────────────────────────────────────────────────


def test_htmx_stats(client: TestClient) -> None:
    response = client.get("/htmx/stats")
    assert response.status_code == 200


def test_htmx_discovery_queue(client: TestClient) -> None:
    response = client.get("/htmx/discovery/queue")
    assert response.status_code == 200


def test_htmx_rediscover_city_is_gone(client: TestClient, sofia_city_id: int) -> None:
    """Discovery is a refresh per country; a city is not rediscovered."""
    with client:
        response = client.post(f"/htmx/discovery/rediscover/{sofia_city_id}")
        queue = client.get("/htmx/discovery/queue").text

    assert response.status_code in (404, 405)
    assert "rediscover" not in queue


# ──────────────────────────────────────────────────────────────────────
# HTMX discover-city tests (keep non-DB mocks: settings, _run_city_discovery)
# ──────────────────────────────────────────────────────────────────────


def test_htmx_discover_city_triggers_background(
    client: TestClient, _test_brussels_city: int
) -> None:
    with (
        patch("agency_audit.web.app.settings") as mock_settings,
        patch("agency_audit.web.app._run_city_discovery", new=AsyncMock()) as mock_run,
    ):
        mock_settings.google_maps_api_key = "test-key"

        response = client.post(f"/htmx/country/BE/cities/{_test_brussels_city}/discover")

    assert response.status_code == 200
    mock_run.assert_called_once()
    assert "every 3s" in response.text
    assert "spinner-border" in response.text


def test_htmx_discover_city_idempotent_when_already_running(
    client: TestClient, _test_city_in_progress: int
) -> None:
    """A second click while in_progress re-renders the row but enqueues nothing."""
    with (
        patch("agency_audit.web.app.settings") as mock_settings,
        patch("agency_audit.web.app._run_city_discovery", new=AsyncMock()) as mock_run,
    ):
        mock_settings.google_maps_api_key = "test-key"

        response = client.post(f"/htmx/country/BE/cities/{_test_city_in_progress}/discover")

    assert response.status_code == 200
    mock_run.assert_not_called()
    assert "every 3s" in response.text
    assert "spinner-border" in response.text


def test_htmx_discover_city_country_mismatch_404(
    client: TestClient, _test_brussels_city: int
) -> None:
    """A city that doesn't belong to the URL's country returns 404."""
    with (
        patch("agency_audit.web.app.settings") as mock_settings,
        patch("agency_audit.web.app._run_city_discovery", new=AsyncMock()) as mock_run,
    ):
        mock_settings.google_maps_api_key = "test-key"

        # City is in BE, not BG -> 404
        response = client.post(f"/htmx/country/BG/cities/{_test_brussels_city}/discover")

    assert response.status_code == 404
    mock_run.assert_not_called()


def test_htmx_discover_city_requires_api_key(client: TestClient, _test_brussels_city: int) -> None:
    with patch("agency_audit.web.app.settings") as mock_settings:
        mock_settings.google_maps_api_key = ""

        response = client.post(f"/htmx/country/BE/cities/{_test_brussels_city}/discover")

    assert response.status_code == 200
    assert "No Google Maps API key configured" in response.text

    # City status must remain 'pending' — the guard rejected the request
    # before it could transition to 'in_progress'.  fresh_db redirected
    # settings.dsn onto this test's database.
    async def _status() -> str | None:
        conn = await asyncpg.connect(dsn=settings.dsn)
        try:
            return await conn.fetchval(
                "SELECT discovery_status FROM cities WHERE id = $1", _test_brussels_city
            )
        finally:
            await conn.close()

    assert asyncio.run(_status()) == "pending"


# ──────────────────────────────────────────────────────────────────────
# HTMX city row
# ──────────────────────────────────────────────────────────────────────


def test_htmx_city_row(client: TestClient, _test_brussels_city: int) -> None:
    response = client.get(f"/htmx/country/BE/cities/{_test_brussels_city}/row")
    assert response.status_code == 200
    # City is pending -> shows refresh button, no polling spinner.
    assert "Refresh discovery" in response.text
    # Pending (not in_progress) triggers website table refresh.
    assert response.headers.get("HX-Trigger") == "discoveryComplete"


def test_htmx_city_row_done_triggers_refresh(client: TestClient, _test_city_done: int) -> None:
    """When city is 'done', polling stops and HX-Trigger fires."""
    response = client.get(f"/htmx/country/BE/cities/{_test_city_done}/row")
    assert response.status_code == 200
    assert "every 3s" not in response.text
    assert "Refresh discovery" in response.text
    assert response.headers.get("HX-Trigger") == "discoveryComplete"


def test_htmx_city_row_in_progress_no_trigger(
    client: TestClient, _test_city_in_progress: int
) -> None:
    """When city is 'in_progress', row polls but does NOT fire HX-Trigger.

    The in_progress row re-renders with hx-trigger=\"every 3s\" so the
    browser keeps polling.  It must NOT emit discoveryComplete because
    discovery hasn't finished yet — firing it early would refresh the
    websites table with stale data.
    """
    response = client.get(f"/htmx/country/BE/cities/{_test_city_in_progress}/row")
    assert response.status_code == 200
    assert "every 3s" in response.text
    assert "spinner-border" in response.text
    assert "HX-Trigger" not in response.headers


# ──────────────────────────────────────────────────────────────────────
# HTMX country websites
# ──────────────────────────────────────────────────────────────────────


def test_htmx_country_websites(client: TestClient, _seed_bg_website: int) -> None:
    response = client.get("/htmx/country/BG/websites")
    assert response.status_code == 200
    assert 'id="websites-table"' in response.text
    assert 'hx-get="/htmx/country/BG/websites?page=1"' in response.text
    assert "discoveryComplete from:body" in response.text
    assert "Example BG Agency" in response.text
    assert "Actions</th>" in response.text
    assert f"/htmx/country/BG/websites/{_seed_bg_website}/audit" in response.text
    assert f'<a href="/website/{_seed_bg_website}"' in response.text
    assert "onclick" not in response.text


async def test_htmx_country_websites_lists_multi_city_website_once(
    client: TestClient, fresh_db: asyncpg.Connection, _seed_bg_website: int
) -> None:
    """A website linked to two cities of one country is one row, not one per city."""
    await link_city(fresh_db, _seed_bg_website, await _bg_city_id(fresh_db, "plovdiv"))
    response = client.get("/htmx/country/BG/websites")
    assert response.status_code == 200
    assert response.text.count(f'href="/website/{_seed_bg_website}"') == 1


# ──────────────────────────────────────────────────────────────────────
# Websites table pager
# ──────────────────────────────────────────────────────────────────────


@pytest.fixture
async def _seed_120_sofia_websites(fresh_db: asyncpg.Connection) -> None:
    """Insert 120 websites linked to Sofia, labelled Agency 001 to Agency 120, all with
    score 50, so the table orders them by label: three pages of 50, 50 and 20."""
    await fresh_db.execute(
        """\
        WITH new AS (
            INSERT INTO websites (url, url_key, label, score, audit_status)
            SELECT 'https://agency-' || n || '.example.com', 'agency-' || n || '.example.com',
                   'Agency ' || lpad(n::text, 3, '0'), 50, 'audited'
            FROM generate_series(1, 120) AS n
            RETURNING id, url, url_key, label
        )
        INSERT INTO places (source, source_id, url, url_key, name, city_id)
        SELECT 'google', 'test-' || new.id, new.url, new.url_key, new.label, ci.id
        FROM new, cities ci WHERE ci.country = 'BG' AND ci.slug = 'sofia'\
        """
    )


def _agencies(html: str) -> list[str]:
    """The labels of the website rows in a Websites table."""
    return re.findall(r">(Agency \d{3})</a>", html)


def _pager_links(html: str) -> list[str]:
    """The href of every link in the pager."""
    nav = re.search(r'<nav [^>]*aria-label="Websites pages".*?</nav>', html, re.S)
    assert nav is not None, "the pager must be rendered"
    return re.findall(r'<a class="page-link" href="([^"]*)"', nav.group(0))


def test_websites_table_first_page(client: TestClient, _seed_120_sofia_websites: None) -> None:
    """Page 1 shows the first 50 websites, the total and links to the other pages."""
    response = client.get("/country/BG")
    assert response.status_code == 200
    agencies = _agencies(response.text)
    assert agencies == [f"Agency {n:03d}" for n in range(1, 51)]
    assert "120 websites</caption>" in response.text
    assert _pager_links(response.text) == [
        "/country/BG?page=2",
        "/country/BG?page=3",
        "/country/BG?page=2",
    ]
    assert '<li class="page-item active" aria-current="page"><span class="page-link">1</span>' in (
        response.text
    )
    assert 'hx-get="/htmx/country/BG/websites?page=1"' in response.text


def test_websites_table_last_page(client: TestClient, _seed_120_sofia_websites: None) -> None:
    """The last page shows the remaining websites; page 1 links to the page URL without page."""
    response = client.get("/country/BG?page=3")
    assert response.status_code == 200
    assert _agencies(response.text) == [f"Agency {n:03d}" for n in range(101, 121)]
    assert _pager_links(response.text) == [
        "/country/BG?page=2",
        "/country/BG",
        "/country/BG?page=2",
    ]
    assert 'hx-get="/htmx/country/BG/websites?page=3"' in response.text


def test_websites_table_partial_keeps_page(
    client: TestClient, _seed_120_sofia_websites: None
) -> None:
    """The HTMX partial serves the requested page, refreshes that page, and its pager links
    to the page that shows the table, not to the partial."""
    response = client.get("/htmx/country/BG/websites?page=2")
    assert response.status_code == 200
    assert _agencies(response.text) == [f"Agency {n:03d}" for n in range(51, 101)]
    assert 'hx-get="/htmx/country/BG/websites?page=2"' in response.text
    assert _pager_links(response.text) == [
        "/country/BG",
        "/country/BG",
        "/country/BG?page=3",
        "/country/BG?page=3",
    ]


def test_city_websites_table_pages(client: TestClient, _seed_120_sofia_websites: None) -> None:
    """The city page and its partial page the table with the city's own URLs."""
    with client:
        page = client.get("/country/BG/sofia?page=3")
        partial = client.get("/htmx/country/BG/sofia/websites?page=3")
    for response in (page, partial):
        assert response.status_code == 200
        assert _agencies(response.text) == [f"Agency {n:03d}" for n in range(101, 121)]
        assert 'hx-get="/htmx/country/BG/sofia/websites?page=3"' in response.text
        assert _pager_links(response.text)[0] == "/country/BG/sofia?page=2"


@pytest.mark.parametrize(
    ("path", "first", "page"),
    [
        ("/country/BG?page=0", 1, 1),
        ("/country/BG?page=-4", 1, 1),
        ("/country/BG?page=4", 101, 3),
        ("/htmx/country/BG/websites?page=0", 1, 1),
        ("/htmx/country/BG/websites?page=99", 101, 3),
        ("/htmx/country/BG/sofia/websites?page=99", 101, 3),
    ],
)
def test_websites_table_page_out_of_range(
    client: TestClient, _seed_120_sofia_websites: None, path: str, first: int, page: int
) -> None:
    """A page below 1 shows the first page, a page past the last shows the last page."""
    response = client.get(path)
    assert response.status_code == 200
    assert _agencies(response.text)[0] == f"Agency {first:03d}"
    assert f'websites?page={page}"' in response.text


def test_websites_table_one_page_has_no_pager(client: TestClient, _seed_bg_website: int) -> None:
    """With one page of websites the pager is hidden."""
    response = client.get("/country/BG")
    assert response.status_code == 200
    assert "1 website</caption>" in response.text
    assert "pagination" not in response.text


@pytest.mark.parametrize(
    ("page", "last_page", "links"),
    [
        (1, 1, [1]),
        (1, 3, [1, 2, 3]),
        (1, 10, [1, 2, 3, None, 10]),
        (5, 10, [1, 2, 3, 4, 5, 6, 7, None, 10]),
        (6, 10, [1, None, 4, 5, 6, 7, 8, 9, 10]),
        (10, 10, [1, None, 8, 9, 10]),
    ],
)
def test_websites_page_links(page: int, last_page: int, links: list[int | None]) -> None:
    """The pager shows the first, the last and two pages on each side of the current one;
    a gap of one page shows that page instead of an ellipsis."""
    assert WebsitesPage([], 0, page, last_page).links == links


# ──────────────────────────────────────────────────────────────────────
# HTMX per-website audit button
# ──────────────────────────────────────────────────────────────────────


def _fake_audit_result(score: int) -> MagicMock:
    result = MagicMock()
    result.score = score
    result.to_dict.return_value = {"score": score, "modules": {}}
    return result


async def _fetch_website(website_id: int) -> asyncpg.Record:
    """Read a website row on a fresh connection (sync tests run their own loop)."""
    conn = await asyncpg.connect(dsn=settings.dsn)
    try:
        row = await conn.fetchrow("SELECT * FROM websites WHERE id = $1", website_id)
    finally:
        await conn.close()
    assert row is not None
    return row


async def _set_audit_status(website_id: int, status: str) -> None:
    conn = await asyncpg.connect(dsn=settings.dsn)
    try:
        await conn.execute(
            "UPDATE websites SET audit_status = $1 WHERE id = $2", status, website_id
        )
    finally:
        await conn.close()


def test_htmx_audit_website_success(client: TestClient, _seed_bg_website: int) -> None:
    """Clicking the button returns an 'auditing' row; the audit then stores the score."""
    # One event loop for both requests: the app's pool is bound to the loop it was created on.
    with client:
        with patch(
            "agency_audit.loop.orchestrator.retry",
            new_callable=AsyncMock,
            return_value=_fake_audit_result(77),
        ) as mock_retry:
            response = client.post(f"/htmx/country/BG/websites/{_seed_bg_website}/audit")

        assert response.status_code == 200
        assert "Auditing" in response.text
        assert 'hx-trigger="every 3s"' in response.text
        mock_retry.assert_awaited_once()
        assert mock_retry.await_args is not None
        assert mock_retry.await_args.args[1] == "https://test-bg.example.com"

        # Polling the row after the audit shows the new score and stops polling.
        row_response = client.get(f"/htmx/country/BG/websites/{_seed_bg_website}/row")
        assert row_response.status_code == 200
        assert ">77<" in row_response.text
        assert "every 3s" not in row_response.text
        assert f"/htmx/country/BG/websites/{_seed_bg_website}/audit" in row_response.text

    row = asyncio.run(_fetch_website(_seed_bg_website))
    assert row["audit_status"] == "audited"
    assert row["score"] == 77
    assert row["last_audited_at"] is not None


def test_htmx_audit_website_failure_marks_failed(client: TestClient, _seed_bg_website: int) -> None:
    """An audit that fails after retries marks the row 'failed' with the error."""
    with patch(
        "agency_audit.loop.orchestrator.retry",
        new_callable=AsyncMock,
        side_effect=RuntimeError("Server disconnected"),
    ):
        response = client.post(f"/htmx/country/BG/websites/{_seed_bg_website}/audit")
    assert response.status_code == 200

    row = asyncio.run(_fetch_website(_seed_bg_website))
    assert row["audit_status"] == "failed"
    assert row["audit_last_error"] == "Server disconnected"
    assert row["audit_attempts"] == 1
    assert row["score"] == 42  # previous score is kept


def test_htmx_audit_website_unexpected_error_does_not_leave_row_auditing(
    client: TestClient, _seed_bg_website: int
) -> None:
    """If storing the result itself blows up, the row is still marked 'failed'."""
    with patch(
        "agency_audit.loop.orchestrator.audit_and_store_website",
        new_callable=AsyncMock,
        side_effect=RuntimeError("db gone"),
    ):
        client.post(f"/htmx/country/BG/websites/{_seed_bg_website}/audit")

    row = asyncio.run(_fetch_website(_seed_bg_website))
    assert row["audit_status"] == "failed"
    assert row["audit_last_error"] == "db gone"


def test_htmx_audit_website_already_auditing_does_not_start_second_audit(
    client: TestClient, _seed_bg_website: int
) -> None:
    asyncio.run(_set_audit_status(_seed_bg_website, "auditing"))
    with patch("agency_audit.loop.orchestrator.retry", new_callable=AsyncMock) as mock_retry:
        response = client.post(f"/htmx/country/BG/websites/{_seed_bg_website}/audit")
    assert response.status_code == 200
    assert "Auditing" in response.text
    mock_retry.assert_not_awaited()


def test_htmx_audit_website_wrong_country_or_missing_is_404(
    client: TestClient, _seed_bg_website: int
) -> None:
    with (
        client,
        patch("agency_audit.loop.orchestrator.retry", new_callable=AsyncMock) as mock_retry,
    ):
        assert client.post(f"/htmx/country/BE/websites/{_seed_bg_website}/audit").status_code == 404
        assert client.post("/htmx/country/BG/websites/999999/audit").status_code == 404
        assert client.get(f"/htmx/country/BE/websites/{_seed_bg_website}/row").status_code == 404
    mock_retry.assert_not_awaited()


def test_htmx_website_row_polls_while_auditing(client: TestClient, _seed_bg_website: int) -> None:
    asyncio.run(_set_audit_status(_seed_bg_website, "auditing"))
    response = client.get(f"/htmx/country/BG/websites/{_seed_bg_website}/row")
    assert response.status_code == 200
    assert 'hx-trigger="every 3s"' in response.text
    assert "spinner-border" in response.text
    assert "/audit" not in response.text


# ──────────────────────────────────────────────────────────────────────
# HTMX recent activity
# ──────────────────────────────────────────────────────────────────────


def test_htmx_recent_activity(client: TestClient) -> None:
    """Recent activity renders (empty) with seeded data."""
    response = client.get("/htmx/recent-activity")
    assert response.status_code == 200


# ──────────────────────────────────────────────────────────────────────
# API endpoint
# ──────────────────────────────────────────────────────────────────────


def test_api_stats(client: TestClient) -> None:
    """JSON stats endpoint returns expected keys with real (seeded) data."""
    response = client.get("/api/stats")
    assert response.status_code == 200
    data = response.json()
    assert "countries" in data
    assert "cities_total" in data
    assert "websites_total" in data
    assert "avg_score" in data


# ──────────────────────────────────────────────────────────────────────
# Query helper integration tests — async, against the real database
# ──────────────────────────────────────────────────────────────────────


@pytest.fixture
async def _app_pool(fresh_db: asyncpg.Connection) -> asyncpg.Pool:
    """Pool for the web app's query helpers, bound to the per-test database.

    ``fresh_db`` has already redirected ``get_pool()`` onto this test's
    private database, so the pool the app builds here is isolated.
    """
    from agency_audit.db import get_pool

    return await get_pool()


# ── Helper: read baseline counts from the seeded database ─────────────


async def _baseline(pool: asyncpg.Pool) -> dict[str, int]:
    """Return counts of the baseline seed data so tests can compute deltas."""
    async with pool.acquire() as conn:
        return {
            "active_countries": await conn.fetchval("SELECT COUNT(*) FROM countries WHERE active"),
            # Cities that discovery claims: at or above the threshold.
            "total_cities": await conn.fetchval(
                "SELECT COUNT(*) FROM cities WHERE population >= $1",
                settings.city_min_population,
            ),
            "total_websites": await conn.fetchval("SELECT COUNT(*) FROM websites"),
            "audited_websites": await conn.fetchval(
                "SELECT COUNT(*) FROM websites WHERE audit_status = 'audited'"
            ),
            # Pending cities that discovery claims: at or above the threshold.
            "pending_cities": await conn.fetchval(
                "SELECT COUNT(*) FROM cities WHERE discovery_status = 'pending'"
                " AND population >= $1",
                settings.city_min_population,
            ),
            "total_discovery_log": await conn.fetchval("SELECT COUNT(*) FROM discovery_log"),
        }


@pytest.mark.asyncio
async def test_overview_stats(_app_pool: asyncpg.Pool) -> None:
    from agency_audit.web.app import _overview_stats

    base = await _baseline(_app_pool)

    # Seed test websites with known scores for distribution testing.
    async with _app_pool.acquire() as conn:
        await conn.execute(
            """\
            INSERT INTO websites (url, url_key, label, score, audit_status) VALUES
                ('https://test-high.example.com', 'test-high.example.com', 'High', 80, 'audited'),
                ('https://test-mid.example.com', 'test-mid.example.com', 'Mid', 30, 'audited'),
                ('https://test-low.example.com', 'test-low.example.com', 'Low', 10, 'audited'),
                ('https://test-neg.example.com', 'test-neg.example.com', 'Neg', -5, 'audited'),
                ('https://test-pending.example.com', 'test-pending.example.com',
                    'Pend', 0, 'pending')\
            """
        )

    stats = await _overview_stats(_app_pool)

    # Assert against the baseline + our inserts.
    assert stats["countries"] == base["active_countries"]
    assert stats["cities_total"] == base["total_cities"]
    # 4 audited websites added + existing audited
    assert stats["websites_audited"] == base["audited_websites"] + 4
    # 5 total websites (4 audited + 1 pending) + existing
    assert stats["websites_total"] == base["total_websites"] + 5

    # Score distribution — the database is pristine, so the buckets hold
    # exactly our four audited inserts.
    buckets = {b["bucket"]: b["cnt"] for b in stats["score_distribution"]}
    assert buckets["50+"] == 1  # 80
    assert buckets["20-49"] == 1  # 30
    assert buckets["0-19"] == 1  # 10
    assert buckets["negative"] == 1  # -5


@pytest.mark.asyncio
async def test_country_list(_app_pool: asyncpg.Pool) -> None:
    from agency_audit.web.app import _country_list

    base = await _baseline(_app_pool)
    result = await _country_list(_app_pool)

    # Should have exactly the seeded active countries.
    assert len(result) == base["active_countries"]
    isos = {r["iso"] for r in result}
    assert isos == {"BE", "BG", "ES", "RS"}

    # BG has the 20 seeded cities, 18 of them at or above the threshold.
    bg = [r for r in result if r["iso"] == "BG"][0]
    assert bg["city_count"] == base["total_cities"]
    assert bg["websites_discovered"] == 0  # no websites yet


@pytest.mark.asyncio
async def test_country_list_with_websites(_app_pool: asyncpg.Pool) -> None:
    """Country list with websites reflecting real JOIN aggregates."""
    from agency_audit.web.app import _country_list

    async with _app_pool.acquire() as conn:
        # Resolve Sofia's actual ID.
        sofia_id = await conn.fetchval(
            "SELECT id FROM cities WHERE country = 'BG' AND slug = 'sofia'"
        )
        assert sofia_id is not None

        row = await conn.fetchrow(
            """\
            INSERT INTO websites (url, url_key, label, score, audit_status)
            VALUES ('https://test-list.example.com', 'test-list.example.com',
                'List Agency', 60, 'audited')
            RETURNING id\
            """
        )
        website_id = row["id"]
        await link_city(conn, website_id, sofia_id)

    result = await _country_list(_app_pool)
    bg = [r for r in result if r["iso"] == "BG"][0]
    assert bg["websites_discovered"] == 1
    assert bg["websites_audited"] == 1
    assert float(bg["avg_score"]) == 60.0


@pytest.mark.asyncio
async def test_country_detail(_app_pool: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch) -> None:
    from agency_audit.web.app import _country_detail

    monkeypatch.setattr(settings, "city_min_population", 50_000)
    base = await _baseline(_app_pool)
    result = await _country_detail(_app_pool, "BG")
    assert result is not None
    assert result["country"]["iso"] == "BG"
    assert "cities" in result
    # Vidin (48,071) and Kardzhali (43,880) are below the population threshold.
    assert len(result["cities"]) == base["total_cities"]
    assert {c["slug"] for c in result["cities"]}.isdisjoint({"vidin", "kardzhali"})
    assert result["min_population"] == 50000


@pytest.mark.asyncio
async def test_country_detail_lists_the_cities_above_the_threshold(
    _app_pool: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agency_audit.web.app import _country_detail

    monkeypatch.setattr(settings, "city_min_population", 300_000)

    result = await _country_detail(_app_pool, "BG")

    assert result is not None
    assert [c["slug"] for c in result["cities"]] == ["sofia", "plovdiv", "varna"]


@pytest.mark.asyncio
async def test_country_detail_none(_app_pool: asyncpg.Pool) -> None:
    from agency_audit.web.app import _country_detail

    result = await _country_detail(_app_pool, "XX")
    assert result is None


@pytest.mark.asyncio
async def test_website_detail(_app_pool: asyncpg.Pool) -> None:
    from agency_audit.web.app import _website_detail

    async with _app_pool.acquire() as conn:
        # Resolve Sofia's actual ID.
        sofia_id = await conn.fetchval(
            "SELECT id FROM cities WHERE country = 'BG' AND slug = 'sofia'"
        )
        assert sofia_id is not None

        row = await conn.fetchrow(
            """\
            INSERT INTO websites (url, url_key, label, score, audit_data, audit_status)
            VALUES ('https://test-detail.example.com', 'test-detail.example.com', 'Test Detail', 80,
                    '{"score":80,"modules":{"robots":true}}', 'audited')
            RETURNING id\
            """
        )
        website_id = row["id"]
        await link_city(conn, website_id, sofia_id)

    result = await _website_detail(_app_pool, website_id)
    assert result is not None
    assert result["website"]["url"] == "https://test-detail.example.com"
    assert result["website"]["score"] == 80
    assert result["website"]["audit_status"] == "audited"
    assert isinstance(result["website"]["audit_data"], dict)
    assert result["website"]["audit_data"]["modules"]["robots"] is True
    assert "cities" in result
    assert len(result["cities"]) == 1
    assert result["cities"][0]["label"] == "Sofia"
    assert result["cities"][0]["sources"] == "google"
    assert "discovery_logs" in result


@pytest.mark.asyncio
async def test_website_detail_none(_app_pool: asyncpg.Pool) -> None:
    from agency_audit.web.app import _website_detail

    result = await _website_detail(_app_pool, 99999)
    assert result is None


@pytest.mark.asyncio
async def test_discovery_queue(_app_pool: asyncpg.Pool) -> None:
    from agency_audit.web.app import _discovery_queue

    base = await _baseline(_app_pool)
    result = await _discovery_queue(_app_pool)
    assert result["counts"]["total"] == base["total_cities"]
    assert result["counts"]["pending"] == base["pending_cities"]
    assert result["counts"]["done"] == 0
    assert result["counts"]["in_progress"] == 0
    assert result["counts"]["skipped"] == 0
    # Pending queue should have all cities (LIMIT 50).
    assert len(result["pending"]) == base["pending_cities"]


@pytest.mark.asyncio
async def test_pending_cities_below_threshold_are_not_discovery_work(
    _app_pool: asyncpg.Pool,
) -> None:
    """A city below the threshold, or without population, is never claimed.

    It is neither in the discovery queue nor in a count of discovery progress: not
    pending, not done and not in the total that progress divides by.
    """
    from agency_audit.loop.tracking import get_progress
    from agency_audit.web.app import _country_list, _discovery_queue, _overview_stats

    base = await _baseline(_app_pool)
    async with _app_pool.acquire() as conn:
        await insert_city(conn, "tiny-village", settings.city_min_population - 1)
        await insert_city(conn, "no-population", None)
        await insert_city(
            conn, "done-village", settings.city_min_population - 1, discovery_status="done"
        )

    queue = await _discovery_queue(_app_pool)
    slugs = {c["slug"] for c in queue["pending"]}
    assert not slugs & {"tiny-village", "no-population"}
    assert queue["counts"]["pending"] == base["pending_cities"]
    assert queue["counts"]["total"] == base["total_cities"]

    stats = await _overview_stats(_app_pool)
    assert stats["cities_pending"] == base["pending_cities"]
    assert stats["cities_total"] == base["total_cities"]
    assert stats["cities_done"] == 0

    bg = next(r for r in await _country_list(_app_pool) if r["iso"] == "BG")
    assert bg["cities_pending"] == base["pending_cities"]
    assert bg["city_count"] == base["total_cities"]
    assert bg["cities_done"] == 0

    progress = await get_progress()
    assert progress["overview"]["cities_total"] == base["total_cities"]
    assert progress["overview"]["cities_done"] == 0
    bg_progress = next(c for c in progress["per_country"] if c["iso"] == "BG")
    assert bg_progress["total_cities"] == base["total_cities"]
    assert bg_progress["cities_done"] == 0


@pytest.mark.asyncio
async def test_recent_activity_empty(_app_pool: asyncpg.Pool) -> None:
    from agency_audit.web.app import _recent_activity

    result = await _recent_activity(_app_pool)
    # Pristine database: no discovery_log rows exist yet.
    assert result == []


@pytest.mark.asyncio
async def test_recent_activity_with_data(_app_pool: asyncpg.Pool) -> None:
    from agency_audit.web.app import _recent_activity

    async with _app_pool.acquire() as conn:
        # Resolve Sofia's actual ID.
        sofia_id = await conn.fetchval(
            "SELECT id FROM cities WHERE country = 'BG' AND slug = 'sofia'"
        )
        assert sofia_id is not None

        row = await conn.fetchrow(
            """\
            INSERT INTO websites (url, url_key, label, score, audit_status)
            VALUES ('https://test-activity.example.com', 'test-activity.example.com',
                'Test Activity', 0, 'pending')
            RETURNING id\
            """
        )
        website_id = row["id"]
        await conn.execute(
            """\
            INSERT INTO discovery_log (city_id, website_id, agent, search_query, status)
            VALUES ($1, $2, 'google_maps', 'test query sofia', 'found')\
            """,
            sofia_id,
            website_id,
        )

    result = await _recent_activity(_app_pool, limit=50)
    # Pristine database: our single insert is the only activity row.
    assert len(result) == 1
    entry = result[0]
    assert entry["search_query"] == "test query sofia"
    assert entry["website_label"] == "Test Activity"
    assert entry["agent"] == "google_maps"
    assert entry["status"] == "found"
    assert entry["city_label"] == "Sofia"
    assert entry["website_url"] == "https://test-activity.example.com"


# ──────────────────────────────────────────────────────────────────────
# _run_city_discovery error handling (keep DiscoveryPipeline mock)
# ──────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_run_city_discovery_marks_failed_on_error(fresh_db: asyncpg.Connection) -> None:
    """A failing background discovery marks the city 'failed' so polling stops.

    'failed' must be a status the DB CHECK constraint accepts (migration 004),
    otherwise this UPDATE would itself raise and leave the row stuck
    'in_progress'.  ``fresh_db`` has redirected ``get_pool()`` at this test's
    private database, so ``_run_city_discovery``'s internal pool connects here.
    """
    sofia_id = await fresh_db.fetchval(
        "SELECT id FROM cities WHERE country = 'BG' AND slug = 'sofia'"
    )
    assert sofia_id is not None, "Sofia must exist in the seeded database"

    from agency_audit.discovery import DiscoveryPipeline

    with (
        patch.object(
            DiscoveryPipeline, "discover_city", AsyncMock(side_effect=RuntimeError("boom"))
        ) as discover_city,
        patch.object(DiscoveryPipeline, "close", AsyncMock()) as close,
    ):
        from agency_audit.web.app import _run_city_discovery

        await _run_city_discovery(sofia_id, "BG")

        # Discovery uses the city's stored country, not a caller-supplied ISO.
        city = discover_city.call_args.args[0]
        assert city["country"] == "BG"
        # The bounding box of the city area bounds the search.
        assert (city["bbox_xmin"], city["bbox_ymax"]) == (23.2719, 42.7477)

        # Verify the city was marked 'failed' with error stored.
        from agency_audit.db import get_pool

        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT discovery_status, discovery_error FROM cities WHERE id = $1",
                sofia_id,
            )
        assert row["discovery_status"] == "failed"
        assert row["discovery_error"] == "boom"

        close.assert_awaited_once()


# ──────────────────────────────────────────────────────────────────────
# HTMX: rendered row shows discovery error for failed cities
# ──────────────────────────────────────────────────────────────────────


def test_htmx_city_row_shows_discovery_error(
    client: TestClient,
    sofia_city_id: int,
) -> None:
    """When a city failed with a stored error, the row HTML shows the message."""
    import asyncio

    # Write the failed state directly so the web app's pool sees it.
    async def _seed() -> None:
        conn = await asyncpg.connect(dsn=settings.dsn)
        try:
            await conn.execute(
                "UPDATE cities SET discovery_status = 'failed', "
                "discovery_error = 'Places API not enabled' WHERE id = $1",
                sofia_city_id,
            )
        finally:
            await conn.close()

    asyncio.run(_seed())

    response = client.get(f"/htmx/country/BG/cities/{sofia_city_id}/row")
    assert response.status_code == 200
    assert "Places API not enabled" in response.text
    assert "Failed" in response.text  # status badge


# ──────────────────────────────────────────────────────────────────────
# Health endpoint
# ──────────────────────────────────────────────────────────────────────


def test_health_healthy(client: TestClient) -> None:
    """Health endpoint returns 200 when database is reachable."""
    response = client.get("/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "healthy"
    assert data["db"] == "connected"


def test_health_unhealthy() -> None:
    """Health endpoint returns 503 when database is unreachable."""
    with patch("agency_audit.web.app.get_pool") as mock_get_pool:  # db-mock-check: ignore
        mock_get_pool.side_effect = RuntimeError("connection refused")

        response = TestClient(app).get("/health")
    assert response.status_code == 503
    data = response.json()
    assert data["status"] == "unhealthy"
    assert data["db"] == "disconnected"
    assert "connection refused" in data["detail"]


# ──────────────────────────────────────────────────────────────────────
# Migration 004 verification (no database needed)
# ──────────────────────────────────────────────────────────────────────


def test_migration_004_allows_failed_status() -> None:
    """The 'failed' status the failure path writes must be in the CHECK constraint."""
    from pathlib import Path

    import agency_audit.migrations as migrations_pkg

    sql = (Path(migrations_pkg.__file__).parent / "004_add_failed_discovery_status.sql").read_text(
        encoding="utf-8"
    )
    assert "'failed'" in sql
    assert "cities_discovery_status_check" in sql


# ──────────────────────────────────────────────────────────────────────
# Phorge scraping task: /website/{id} button and /htmx/website/{id}/phorge-task
# ──────────────────────────────────────────────────────────────────────


@pytest.fixture
def phorge_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "phorge_api_token", "set")


@pytest.fixture
def conduit() -> MagicMock:
    """The Conduit client the route gets; no request leaves the test."""
    client = MagicMock()
    client.maniphest_search = AsyncMock(return_value=[])
    client.maniphest_edit = AsyncMock(return_value=PhorgeTask(1500, "PHID-TASK-new"))
    with patch("agency_audit.phorge.conduit_client", return_value=client):
        yield client


async def _phorge_task(fresh_db: asyncpg.Connection, website_id: int) -> tuple[Any, Any]:
    row = await fresh_db.fetchrow(
        "SELECT phorge_task_id, phorge_task_phid FROM websites WHERE id = $1", website_id
    )
    return row["phorge_task_id"], row["phorge_task_phid"]


def _hit(task_id: int, name: str) -> dict[str, Any]:
    return {"id": task_id, "phid": f"PHID-TASK-{task_id}", "fields": {"name": name}}


def test_website_page_shows_phorge_button(
    client: TestClient, _seed_bg_website: int, phorge_token: None
) -> None:
    html = client.get(f"/website/{_seed_bg_website}").text
    assert f'hx-post="/htmx/website/{_seed_bg_website}/phorge-task"' in html
    assert "Create Phorge ticket" in html


async def test_website_page_shows_phorge_link(
    client: TestClient, fresh_db: asyncpg.Connection, _seed_bg_website: int, phorge_token: None
) -> None:
    await fresh_db.execute(
        "UPDATE websites SET phorge_task_id = 1426, phorge_task_phid = 'PHID-TASK-x' WHERE id = $1",
        _seed_bg_website,
    )
    html = client.get(f"/website/{_seed_bg_website}").text
    assert f'href="{settings.phorge_url}/T1426"' in html
    assert "Create Phorge ticket" not in html


async def test_website_page_hides_phorge_when_not_audited(
    client: TestClient, fresh_db: asyncpg.Connection, _seed_bg_website: int, phorge_token: None
) -> None:
    await fresh_db.execute(
        "UPDATE websites SET audit_status = 'pending' WHERE id = $1", _seed_bg_website
    )
    html = client.get(f"/website/{_seed_bg_website}").text
    assert "Phorge" not in html


def test_website_page_hides_phorge_without_token(
    client: TestClient, _seed_bg_website: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "phorge_api_token", "")
    html = client.get(f"/website/{_seed_bg_website}").text
    assert "Phorge" not in html


async def test_phorge_task_one_match_is_stored(
    client: TestClient,
    fresh_db: asyncpg.Connection,
    _seed_bg_website: int,
    phorge_token: None,
    conduit: MagicMock,
) -> None:
    conduit.maniphest_search.return_value = [_hit(1426, "Scrape https://test-bg.example.com")]

    response = client.post(f"/htmx/website/{_seed_bg_website}/phorge-task")

    assert f'href="{settings.phorge_url}/T1426"' in response.text
    conduit.maniphest_search.assert_awaited_once_with(
        {"projects": [settings.phorge_project_phid], "query": "test-bg.example.com"}
    )
    conduit.maniphest_edit.assert_not_awaited()
    assert await _phorge_task(fresh_db, _seed_bg_website) == (1426, "PHID-TASK-1426")


async def test_phorge_task_on_a_branch_subdomain_finds_the_domain_task(
    client: TestClient,
    fresh_db: asyncpg.Connection,
    _seed_bg_website: int,
    phorge_token: None,
    conduit: MagicMock,
) -> None:
    await fresh_db.execute(
        "UPDATE websites SET url = 'https://madrid68.tecnocasa.es/', url_key = 'tecnocasa.es' "
        "WHERE id = $1",
        _seed_bg_website,
    )
    conduit.maniphest_search.return_value = [_hit(1426, "Scrape tecnocasa.es")]

    response = client.post(f"/htmx/website/{_seed_bg_website}/phorge-task")

    assert f'href="{settings.phorge_url}/T1426"' in response.text
    conduit.maniphest_search.assert_awaited_once_with(
        {"projects": [settings.phorge_project_phid], "query": "tecnocasa.es"}
    )
    conduit.maniphest_edit.assert_not_awaited()
    assert await _phorge_task(fresh_db, _seed_bg_website) == (1426, "PHID-TASK-1426")


async def test_phorge_task_several_matches_store_and_create_nothing(
    client: TestClient,
    fresh_db: asyncpg.Connection,
    _seed_bg_website: int,
    phorge_token: None,
    conduit: MagicMock,
) -> None:
    conduit.maniphest_search.return_value = [
        _hit(1426, "Scrape test-bg.example.com"),
        _hit(1427, "Scrape https://www.test-bg.example.com/en"),
    ]

    response = client.post(f"/htmx/website/{_seed_bg_website}/phorge-task")

    assert f'href="{settings.phorge_url}/T1426"' in response.text
    assert f'href="{settings.phorge_url}/T1427"' in response.text
    conduit.maniphest_edit.assert_not_awaited()
    assert await _phorge_task(fresh_db, _seed_bg_website) == (None, None)


async def test_phorge_task_no_match_creates_task(
    client: TestClient,
    fresh_db: asyncpg.Connection,
    _seed_bg_website: int,
    phorge_token: None,
    conduit: MagicMock,
) -> None:
    conduit.maniphest_search.return_value = [_hit(1426, "Scrape other.example.com")]

    response = client.post(f"/htmx/website/{_seed_bg_website}/phorge-task")

    assert f'href="{settings.phorge_url}/T1500"' in response.text
    conduit.maniphest_edit.assert_awaited_once()
    (transactions,) = conduit.maniphest_edit.await_args.args
    assert [t["type"] for t in transactions] == [
        "title",
        "description",
        "projects.add",
        "custom.repository",
    ]
    assert transactions[0]["value"] == "Scrape Example BG Agency (Sofia, Bulgaria)"
    assert f"/website/{_seed_bg_website}" in transactions[1]["value"]
    assert transactions[2]["value"] == [settings.phorge_project_phid]
    assert transactions[3]["value"] == settings.phorge_repository
    assert await _phorge_task(fresh_db, _seed_bg_website) == (1500, "PHID-TASK-new")


async def test_phorge_task_already_linked_makes_no_conduit_call(
    client: TestClient,
    fresh_db: asyncpg.Connection,
    _seed_bg_website: int,
    phorge_token: None,
    conduit: MagicMock,
) -> None:
    await fresh_db.execute(
        "UPDATE websites SET phorge_task_id = 1426, phorge_task_phid = 'PHID-TASK-x' WHERE id = $1",
        _seed_bg_website,
    )

    response = client.post(f"/htmx/website/{_seed_bg_website}/phorge-task")

    assert f'href="{settings.phorge_url}/T1426"' in response.text
    conduit.maniphest_search.assert_not_awaited()
    conduit.maniphest_edit.assert_not_awaited()


@pytest.mark.parametrize(
    "error",
    [
        ConduitError("maniphest.edit", "ERR-CONDUIT-CORE", "Invalid transaction"),
        httpx.ReadTimeout("timed out"),
    ],
)
async def test_phorge_task_conduit_error_stores_nothing(
    client: TestClient,
    fresh_db: asyncpg.Connection,
    _seed_bg_website: int,
    phorge_token: None,
    conduit: MagicMock,
    error: Exception,
) -> None:
    conduit.maniphest_edit.side_effect = error

    response = client.post(f"/htmx/website/{_seed_bg_website}/phorge-task")

    assert response.status_code == 200
    assert "text-danger" in response.text
    assert "Create Phorge ticket" not in response.text
    assert await _phorge_task(fresh_db, _seed_bg_website) == (None, None)


async def test_phorge_task_of_a_website_rebuilt_meanwhile_is_not_reported_as_linked(
    client: TestClient,
    fresh_db: asyncpg.Connection,
    _seed_bg_website: int,
    phorge_token: None,
    conduit: MagicMock,
) -> None:
    async def create_while_a_rebuild_deletes_the_website(*args: Any) -> PhorgeTask:
        conn = await asyncpg.connect(dsn=settings.dsn)
        try:
            await conn.execute("DELETE FROM websites WHERE id = $1", _seed_bg_website)
        finally:
            await conn.close()
        return PhorgeTask(1500, "PHID-TASK-new")

    conduit.maniphest_edit.side_effect = create_while_a_rebuild_deletes_the_website

    response = client.post(f"/htmx/website/{_seed_bg_website}/phorge-task")

    assert response.status_code == 200
    assert "T1500 is in Phorge, but the website was rebuilt meanwhile" in response.text
    assert f'href="{settings.phorge_url}/T1500"' not in response.text


# ──────────────────────────────────────────────────────────────────────
# Website identity overrides
# ──────────────────────────────────────────────────────────────────────


def test_identity_page_lists_the_overrides(client: TestClient) -> None:
    response = client.get("/identity")

    assert response.status_code == 200
    assert 'href="/identity"' in response.text
    for heading in ("Excluded domains", "Split by subdomain", "Split by country"):
        assert heading in response.text
    for domain in ("idealista.com", "webnode.es", "engelvoelkers.com"):
        assert f"<span>{domain}</span>" in response.text


async def test_adding_a_split_by_country_domain_on_the_dashboard_splits_its_websites(
    client: TestClient, fresh_db: asyncpg.Connection, sofia_city_id: int
) -> None:
    madrid = await insert_city(fresh_db, "madrid", 3000000, country="ES", label="Madrid")
    for source_id, city_id in [("s-bg", sofia_city_id), ("s-es", madrid)]:
        await record_place(
            fresh_db,
            Place("overture", source_id, "https://www.sothebysrealty.com/", city_id=city_id),
        )

    response = client.post(
        "/htmx/identity/add", data={"rule": "split_by_country", "domain": "sothebysrealty.com"}
    )

    assert response.status_code == 200
    assert "Added sothebysrealty.com to split_by_country" in response.text
    assert "2 created" in response.text
    assert "<span>sothebysrealty.com</span>" in response.text
    keys = await fresh_db.fetch("SELECT url_key FROM websites ORDER BY url_key")
    assert [k["url_key"] for k in keys] == ["sothebysrealty.com|BG", "sothebysrealty.com|ES"]


async def test_removing_an_override_on_the_dashboard(
    client: TestClient, fresh_db: asyncpg.Connection
) -> None:
    response = client.post(
        "/htmx/identity/remove", data={"rule": "excluded_domains", "domain": "linktr.ee"}
    )

    assert response.status_code == 200
    assert "Removed linktr.ee from excluded_domains" in response.text
    assert "Its places return with the next discovery." in response.text
    assert "<span>linktr.ee</span>" not in response.text
    assert not await fresh_db.fetchval(
        "SELECT EXISTS (SELECT 1 FROM website_identity_overrides WHERE domain = 'linktr.ee')"
    )


def test_adding_a_domain_listed_in_another_rule_is_refused(client: TestClient) -> None:
    response = client.post(
        "/htmx/identity/add", data={"rule": "split_by_country", "domain": "webnode.es"}
    )

    assert response.status_code == 200
    assert "alert-danger" in response.text
    assert "webnode.es is already listed in split_by_subdomain" in response.text


def test_the_forms_ask_for_confirmation(client: TestClient) -> None:
    response = client.get("/identity")

    assert 'hx-confirm="Add this domain? The websites are rebuilt;' in response.text
    assert (
        'hx-confirm="Remove linktr.ee from Excluded domains?'
        ' Its places return with the next discovery."' in response.text
    )
    assert 'hx-confirm="Remove webnode.es from Split by subdomain? The websites are rebuilt."' in (
        response.text
    )


async def test_excluding_the_domain_of_a_phorge_task_website_is_refused(
    client: TestClient, fresh_db: asyncpg.Connection, sofia_city_id: int
) -> None:
    """The exclusion would delete the places that keep the website in its lists."""
    await record_place(
        fresh_db,
        Place(
            "overture",
            "portal",
            "https://www.portal-test.es/x",
            "Portal Test",
            city_id=sofia_city_id,
        ),
    )
    await fresh_db.execute("UPDATE websites SET phorge_task_id = 7")

    response = client.post(
        "/htmx/identity/add", data={"rule": "excluded_domains", "domain": "portal-test.es"}
    )

    assert response.status_code == 200
    text = " ".join(response.text.split())
    website_id = await fresh_db.fetchval("SELECT id FROM websites")
    assert (
        "portal-test.es cannot be excluded: a scraper exists or is planned for its website"
        f' <a href="/website/{website_id}" class="alert-link">Portal Test</a>.'
        " Excluding the domain would remove that website from the lists of its cities."
    ) in text
    assert "Added portal-test.es" not in text
    assert "<span>portal-test.es</span>" not in text
    assert await fresh_db.fetchval("SELECT count(*) FROM places") == 1
    assert await fresh_db.fetchval("SELECT phorge_task_id FROM websites") == 7


@pytest.mark.parametrize(
    ("path", "data", "notice"),
    [
        (
            "/htmx/identity/add",
            {"rule": "split_by_subdomain", "domain": "https://www.webnode.es/"},
            "webnode.es is already listed in split_by_subdomain: nothing changed.",
        ),
        (
            "/htmx/identity/remove",
            {"rule": "split_by_country", "domain": "unlisted-test.es"},
            "unlisted-test.es is not listed in split_by_country: nothing changed.",
        ),
    ],
)
async def test_an_override_change_that_changes_nothing_says_so(
    client: TestClient,
    fresh_db: asyncpg.Connection,
    path: str,
    data: dict[str, str],
    notice: str,
) -> None:
    before = await fresh_db.fetch("SELECT rule, domain FROM website_identity_overrides")

    response = client.post(path, data=data)

    assert response.status_code == 200
    assert notice in response.text
    assert "alert-success" not in response.text
    assert await fresh_db.fetch("SELECT rule, domain FROM website_identity_overrides") == before


@pytest.mark.parametrize(
    ("path", "data", "error"),
    [
        ("/htmx/identity/add", {"rule": "excluded_domains", "domain": " "}, "not a domain"),
        (
            "/htmx/identity/add",
            {"rule": "split_by_subdomain", "domain": "wixsite.com"},
            "not a registrable domain",
        ),
        ("/htmx/identity/add", {"rule": "split_by_city", "domain": "x.es"}, "unknown identity"),
        ("/htmx/identity/remove", {"rule": "split_by_city", "domain": "x.es"}, "unknown identity"),
    ],
)
async def test_an_invalid_override_change_shows_an_error(
    client: TestClient,
    fresh_db: asyncpg.Connection,
    path: str,
    data: dict[str, str],
    error: str,
) -> None:
    before = await fresh_db.fetchval("SELECT count(*) FROM website_identity_overrides")

    response = client.post(path, data=data)

    assert response.status_code == 200
    assert "alert-danger" in response.text
    assert error in response.text
    assert await fresh_db.fetchval("SELECT count(*) FROM website_identity_overrides") == before

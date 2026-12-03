"""Tests for the browser-scrape discovery helper.

All tests run against a live PostgreSQL database.  ``list_pending`` opens
its own connection via ``get_pool()``, so it requires the ``fresh_db``
fixture (private database with pool redirection) rather than ``db_conn``.
"""

from __future__ import annotations

import importlib
import os

import asyncpg
import pytest

from agency_audit.config import settings
from agency_audit.scripts.discovery_helper import list_pending
from tests.db_helpers import insert_city


async def test_list_pending_by_country(fresh_db: asyncpg.Connection) -> None:
    """Fetch pending cities for a specific country — only BG has seeded cities."""
    results = await list_pending(country_iso="BG", limit=3)
    assert len(results) == 3
    for r in results:
        assert r["country"] == "BG"
        assert "id" in r
        assert "label" in r
        assert "population" in r
        # latitude / longitude must NOT be exposed
        assert "latitude" not in r
        assert "longitude" not in r

    # Should be ordered by population DESC
    assert results[0]["population"] >= results[1]["population"]
    assert results[1]["population"] >= results[2]["population"]


async def test_list_pending_no_country(fresh_db: asyncpg.Connection) -> None:
    """Without a country filter, return top pending cities across all countries."""
    results = await list_pending(limit=5)
    assert len(results) == 5
    for r in results:
        assert "id" in r
        assert "label" in r
        assert "country" in r
        assert "population" in r
        assert "latitude" not in r
        assert "longitude" not in r

    # Should be ordered by population DESC
    for i in range(len(results) - 1):
        assert results[i]["population"] >= results[i + 1]["population"]


async def test_list_pending_country_no_pending(fresh_db: asyncpg.Connection) -> None:
    """A country with no pending cities returns an empty list."""
    results = await list_pending(country_iso="ZZ", limit=5)
    assert results == []


async def test_list_pending_leaves_out_cities_below_the_threshold(
    fresh_db: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cities below the threshold, or without population, are not handed to discovery."""
    # 18 of the 20 seeded BG cities are at or above 50,000.
    monkeypatch.setattr(settings, "city_min_population", 50_000)
    await insert_city(fresh_db, "tiny-village", settings.city_min_population - 1)
    await insert_city(fresh_db, "no-population", None)

    for results in (
        await list_pending(country_iso="BG", limit=50),
        await list_pending(limit=50),
    ):
        assert len(results) == 18
        assert all(r["population"] >= settings.city_min_population for r in results)


async def test_import_preserves_cwd(fresh_db: asyncpg.Connection) -> None:
    """Importing discovery_helper must not change the caller's working directory."""
    import agency_audit.scripts.discovery_helper as dh

    cwd_before = os.getcwd()
    importlib.reload(dh)
    cwd_after = os.getcwd()

    assert cwd_before == cwd_after, (
        f"cwd changed from {cwd_before!r} to {cwd_after!r} — import must not mutate cwd"
    )


async def test_insert_agency_records_google_place(fresh_db: asyncpg.Connection) -> None:
    """An agency found on Google Maps is a google place of its website, in its city."""
    from agency_audit.scripts.discovery_helper import batch_insert, insert_agency

    sofia = await fresh_db.fetchval("SELECT id FROM cities WHERE slug = 'sofia'")
    website_id, created = await insert_agency(
        sofia, "Helper Agency", "https://helper.example.com", "+359 1", "Street 1", "ChIJhelper"
    )
    assert created is True
    count = await batch_insert(
        sofia,
        "agencies sofia",
        [
            {"name": "Helper Agency", "website": "https://www.helper.example.com/?utm_x=1"},
            {"name": "", "website": ""},
        ],
    )
    assert count == 1

    places = await fresh_db.fetch(
        "SELECT source, source_id, phone, city_id FROM places ORDER BY id"
    )
    assert [tuple(p) for p in places] == [
        ("google", "ChIJhelper", "+359 1", sofia),
        ("google", f"https://www.helper.example.com/?utm_x=1#city-{sofia}", None, sofia),
    ]
    assert await fresh_db.fetchval("SELECT count(*) FROM websites") == 1
    assert (
        await fresh_db.fetchval(
            "SELECT count(*) FROM discovery_log WHERE website_id = $1 AND status = 'found'",
            website_id,
        )
        == 2
    )


async def test_helper_leaves_out_excluded_domains(fresh_db: asyncpg.Connection) -> None:
    from agency_audit.scripts.discovery_helper import batch_insert, insert_agency

    sofia = await fresh_db.fetchval("SELECT id FROM cities WHERE slug = 'sofia'")
    assert await insert_agency(sofia, "Portal", "https://www.idealista.com/pro/x/") == (
        None,
        False,
    )
    agencies = [
        {"name": "Social", "website": "https://www.instagram.com/agency/"},
        {"name": "Agency", "website": "https://agency-example.com/"},
    ]
    assert await batch_insert(sofia, "agencies sofia", agencies) == 1
    assert await fresh_db.fetchval("SELECT count(*) FROM places") == 1
    assert [r["url_key"] for r in await fresh_db.fetch("SELECT url_key FROM websites")] == [
        "agency-example.com"
    ]


async def test_batch_insert_same_url_in_two_cities(fresh_db: asyncpg.Connection) -> None:
    """A website found without a place ID in two cities keeps both cities."""
    from agency_audit.scripts.discovery_helper import batch_insert

    sofia = await fresh_db.fetchval("SELECT id FROM cities WHERE slug = 'sofia'")
    plovdiv = await fresh_db.fetchval("SELECT id FROM cities WHERE slug = 'plovdiv'")
    agency = {"name": "Chain Agency", "website": "https://chain.example.com"}
    assert await batch_insert(sofia, "agencies sofia", [agency]) == 1
    assert await batch_insert(plovdiv, "agencies plovdiv", [agency]) == 1

    website_id = await fresh_db.fetchval("SELECT id FROM websites")
    cities = await fresh_db.fetch(
        "SELECT city_id FROM website_cities WHERE website_id = $1 ORDER BY city_id", website_id
    )
    assert sorted(c["city_id"] for c in cities) == sorted([sofia, plovdiv])

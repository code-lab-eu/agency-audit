"""Tests for the agency-audit MCP server tools.

All tests run against a live PostgreSQL database.

Each test runs in a transaction that the ``pool_conn`` fixture (conftest.py)
rolls back at teardown, seeded with the canonical reference data (44 countries
+ 20 BG cities).  No manual cleanup is required, and exact-count assertions are
safe because the mutable tables start empty.

The MCP tools (``get_unaudited_website``, ``report_website``, ``submit_audit``,
``get_stats``) all open their own connections via ``get_pool()``, which the
transaction of the shared ``db_conn`` fixture cannot reach; ``pool_conn``
makes ``get_pool()`` return a pool over the test's connection.  The test of
the claim of a locked row needs a second connection and uses ``fresh_db``, a
private database.
"""

from __future__ import annotations

import asyncio
import json

import asyncpg
import pytest

from agency_audit.mcp_server import (
    get_stats,
    get_unaudited_website,
    report_website,
    submit_audit,
)

# ---------------------------------------------------------------------------
# report_website
# ---------------------------------------------------------------------------


async def test_report_website_creates_new(pool_conn: asyncpg.Connection) -> None:
    result = await report_website(
        url="https://test-agency-example.com/sofia?utm_source=gmb",
        name="Test Agency",
        city="sofia",
        source="overture",
        source_id="08f1e6b0-overture",
        address="123 Test St",
        phone="+359 2 123 4567",
        lat=42.69,
        lng=23.32,
        confidence=0.9,
    )
    assert result["created"] is True
    assert "website_id" in result
    assert "city_id" in result

    row = await pool_conn.fetchrow(
        "SELECT url, url_key, label FROM websites WHERE id = $1", result["website_id"]
    )
    assert row["url"] == "https://test-agency-example.com/"
    assert row["url_key"] == "test-agency-example.com"
    assert row["label"] == "Test Agency"

    place = await pool_conn.fetchrow("SELECT * FROM places WHERE id = $1", result["place_id"])
    assert place["source"] == "overture"
    assert place["source_id"] == "08f1e6b0-overture"
    assert place["url"] == "https://test-agency-example.com/sofia?utm_source=gmb"
    assert place["url_key"] == row["url_key"]
    assert place["name"] == "Test Agency"
    assert place["address"] == "123 Test St"
    assert place["phone"] == "+359 2 123 4567"
    assert (place["lat"], place["lng"], place["confidence"]) == (42.69, 23.32, 0.9)
    assert place["city_id"] == result["city_id"]
    assert json.loads(place["raw"])["name"] == "Test Agency"

    link = await pool_conn.fetchrow(
        "SELECT * FROM website_cities WHERE website_id = $1 AND city_id = $2",
        result["website_id"],
        result["city_id"],
    )
    assert link is not None

    log = await pool_conn.fetchrow(
        "SELECT agent, place_id, status FROM discovery_log WHERE website_id = $1",
        result["website_id"],
    )
    assert tuple(log) == ("overture", result["place_id"], "found")


async def test_report_website_same_place_twice(pool_conn: asyncpg.Connection) -> None:
    """A place reported twice is one place and one website, updated by the second report."""
    r1 = await report_website(
        url="https://test-dup-example.com",
        name="Dup Agency",
        city="sofia",
        source="osm",
        source_id="node/1",
    )
    r2 = await report_website(
        url="https://test-dup-example.com",
        name="Dup Agency Renamed",
        city="plovdiv",
        source="osm",
        source_id="node/1",
        phone="+359 32 000 000",
    )
    assert r1["website_id"] == r2["website_id"]
    assert r1["place_id"] == r2["place_id"]
    assert r1["created"] is True
    assert r2["created"] is False

    place = await pool_conn.fetchrow(
        "SELECT name, phone, city_id FROM places WHERE id = $1", r1["place_id"]
    )
    assert place["name"] == "Dup Agency Renamed"
    assert place["phone"] == "+359 32 000 000"
    assert place["city_id"] == r1["city_id"], "a place keeps the city it was first reported in"


async def test_report_website_rejects_excluded_domain(pool_conn: asyncpg.Connection) -> None:
    result = await report_website(
        url="https://www.facebook.com/test-agency",
        name="Test Agency",
        city="sofia",
        source="overture",
        source_id="fb-overture",
    )
    assert "excluded domain" in result["error"]
    assert await pool_conn.fetchval("SELECT count(*) FROM places") == 0
    assert await pool_conn.fetchval("SELECT count(*) FROM websites") == 0
    assert await pool_conn.fetchval("SELECT count(*) FROM discovery_log") == 0


async def test_report_website_ignores_tracking_parameters(pool_conn: asyncpg.Connection) -> None:
    """Places whose links differ only by tracking parameters share one website."""
    r1 = await report_website(
        url="https://www.test-track-example.com/?utm_campaign=gmb+sofia",
        name="Track Agency",
        city="sofia",
        source="overture",
        source_id="track-sofia",
    )
    r2 = await report_website(
        url="http://test-track-example.com/?utm_campaign=gmb+plovdiv&gclid=x",
        name="Track Agency",
        city="plovdiv",
        source="overture",
        source_id="track-plovdiv",
    )
    assert r1["website_id"] == r2["website_id"]
    assert r1["place_id"] != r2["place_id"]
    assert r2["created"] is False
    row = await pool_conn.fetchrow(
        "SELECT url, url_key FROM websites WHERE id = $1", r1["website_id"]
    )
    assert row["url"] == "https://www.test-track-example.com/"
    assert row["url_key"] == "test-track-example.com"
    cities = await pool_conn.fetch(
        "SELECT city_id FROM website_cities WHERE website_id = $1 ORDER BY city_id",
        r1["website_id"],
    )
    assert [c["city_id"] for c in cities] == sorted([r1["city_id"], r2["city_id"]])


async def test_report_website_unknown_city(pool_conn: asyncpg.Connection) -> None:
    result = await report_website(
        url="https://test-unknown-example.com",
        name="Unknown City Agency",
        city="nonexistent-city-slug",
        source="overture",
        source_id="unknown-city",
    )
    assert "error" in result


async def test_report_website_unknown_source(pool_conn: asyncpg.Connection) -> None:
    result = await report_website(
        url="https://test-source-example.com",
        name="Source Agency",
        city="sofia",
        source="google_maps",
        source_id="ChIJ1234",
    )
    assert "unknown source" in result["error"]
    assert await pool_conn.fetchval("SELECT count(*) FROM websites") == 0


async def test_report_website_refuses_google_places(pool_conn: asyncpg.Connection) -> None:
    """Google Maps content may not be stored: the source "google" is gone."""
    result = await report_website(
        url="https://test-source-example.com",
        name="Source Agency",
        city="sofia",
        source="google",
        source_id="ChIJ1234",
    )
    assert result["error"] == "unknown source: google (one of overture, osm)"
    assert await pool_conn.fetchval("SELECT count(*) FROM places") == 0


async def test_report_website_empty_source_id(pool_conn: asyncpg.Connection) -> None:
    result = await report_website(
        url="https://test-source-example.com",
        name="Source Agency",
        city="sofia",
        source="osm",
        source_id="",
    )
    assert "error" in result
    assert await pool_conn.fetchval("SELECT count(*) FROM places") == 0


@pytest.mark.parametrize("confidence", [90.0, -0.1, float("nan")])
async def test_report_website_confidence_out_of_range(
    pool_conn: asyncpg.Connection, confidence: float
) -> None:
    result = await report_website(
        url="https://test-confidence-example.com",
        name="Confidence Agency",
        city="sofia",
        source="overture",
        source_id="confidence",
        confidence=confidence,
    )
    assert "confidence" in result["error"]
    assert await pool_conn.fetchval("SELECT count(*) FROM places") == 0


async def test_report_website_city_by_id(pool_conn: asyncpg.Connection) -> None:
    """Report website using numeric city ID."""
    city_id = await pool_conn.fetchval("SELECT id FROM cities LIMIT 1")
    result = await report_website(
        url="https://test-byid-example.com",
        name="ByID Agency",
        city=str(city_id),
        source="overture",
        source_id="by-id",
    )
    assert result["city_id"] == city_id


# ---------------------------------------------------------------------------
# get_unaudited_website
# ---------------------------------------------------------------------------


async def test_get_unaudited_website_returns_pending(pool_conn: asyncpg.Connection) -> None:
    # First report a website (must be visible to the pool's connections)
    await report_website(
        url="https://test-unaudited-example.com",
        name="Unaudited Agency",
        source="overture",
        source_id="test-1",
        city="sofia",
    )
    result = await get_unaudited_website()
    assert "error" not in result
    assert "id" in result
    assert "url" in result
    assert "cities" in result
    assert result["url"] == "https://test-unaudited-example.com"
    assert result["name"] == "Unaudited Agency"
    assert [c["slug"] for c in result["cities"]] == ["sofia"]

    # Verify it was marked as auditing
    status = await pool_conn.fetchval(
        "SELECT audit_status FROM websites WHERE id = $1", result["id"]
    )
    assert status == "auditing"


async def test_get_unaudited_website_none_pending(pool_conn: asyncpg.Connection) -> None:
    """When no pending websites exist, return error.

    The pristine database has zero websites, so there are no unaudited
    ones — the tool must return the expected error immediately.
    """
    result = await get_unaudited_website()
    assert result == {"error": "no pending websites"}


# ---------------------------------------------------------------------------
# submit_audit
# ---------------------------------------------------------------------------


async def test_submit_audit_stores_results(pool_conn: asyncpg.Connection) -> None:
    # Create a website to audit
    ws = await report_website(
        url="https://test-audit-example.com",
        name="Audit Test Agency",
        source="overture",
        source_id="test-2",
        city="sofia",
    )
    website_id = ws["website_id"]

    result = await submit_audit(
        website_id=website_id,
        robots_txt_ok=True,
        anti_scraping_detected=False,
        api_detected=True,
        property_count=500,
        listing_quality_score=0.8,
        tech_stack=["WordPress", "Elementor"],
        overall_score=65,
        notes="Good site, clean structure",
    )
    assert result["status"] == "audited"
    assert result["website_id"] == website_id

    # Verify stored data
    row = await pool_conn.fetchrow(
        "SELECT audit_data, score, audit_status, last_audited_at FROM websites WHERE id = $1",
        website_id,
    )
    assert row["audit_status"] == "audited"
    assert row["score"] == 65
    assert row["last_audited_at"] is not None

    audit = json.loads(row["audit_data"])
    assert audit["robots_txt_allows"] is True
    assert audit["has_anti_scraping"] is False
    assert audit["has_api"] is True
    assert audit["property_count"] == 500
    assert audit["listing_quality_score"] == 0.8
    assert audit["technology_stack"] == ["WordPress", "Elementor"]
    assert audit["notes"] == "Good site, clean structure"


async def test_submit_audit_ends_a_run_of_failed_audits(pool_conn: asyncpg.Connection) -> None:
    """A website that 3 failed audits marked failed comes back audited, attempts 0, no error."""
    ws = await report_website(
        url="https://test-failed-example.com",
        name="Failed Agency",
        source="overture",
        source_id="test-failed",
        city="sofia",
    )
    await pool_conn.execute(
        "UPDATE websites SET audit_status = 'failed', score = 40, last_audited_at = now(),"
        " audit_attempts = 3, audit_last_error = 'timeout' WHERE id = $1",
        ws["website_id"],
    )

    result = await submit_audit(
        website_id=ws["website_id"],
        robots_txt_ok=True,
        anti_scraping_detected=False,
        api_detected=False,
        property_count=10,
        listing_quality_score=0.5,
        overall_score=55,
    )

    assert result["status"] == "audited"
    row = await pool_conn.fetchrow(
        "SELECT audit_status, score, audit_attempts, audit_last_error FROM websites WHERE id = $1",
        ws["website_id"],
    )
    assert tuple(row) == ("audited", 55, 0, None)


async def test_submit_audit_nonexistent_website(pool_conn: asyncpg.Connection) -> None:
    result = await submit_audit(
        website_id=999999,
        robots_txt_ok=True,
        anti_scraping_detected=False,
        api_detected=False,
        property_count=0,
        listing_quality_score=0.0,
        overall_score=0,
    )
    assert "error" in result


async def test_submit_audit_negative_score(pool_conn: asyncpg.Connection) -> None:
    """Score can be negative for unsuitable sites."""
    ws = await report_website(
        url="https://test-negative-example.com",
        name="Bad Site Agency",
        source="overture",
        source_id="test-3",
        city="sofia",
    )
    result = await submit_audit(
        website_id=ws["website_id"],
        robots_txt_ok=False,
        anti_scraping_detected=True,
        api_detected=False,
        property_count=0,
        listing_quality_score=0.0,
        overall_score=-50,
    )
    assert result["status"] == "audited"

    score = await pool_conn.fetchval("SELECT score FROM websites WHERE id = $1", ws["website_id"])
    assert score == -50


# ---------------------------------------------------------------------------
# get_stats
# ---------------------------------------------------------------------------


async def test_get_stats_returns_all_fields(pool_conn: asyncpg.Connection) -> None:
    """Stats on a pristine seed: no website."""
    result = await get_stats()
    assert result == {
        "websites_discovered": 0,
        "websites_audited": 0,
        "websites_pending": 0,
        "average_score": 0.0,
    }


async def test_get_stats_reflects_audit(pool_conn: asyncpg.Connection) -> None:
    # Report and audit a website
    ws = await report_website(
        url="https://test-stats-example.com",
        name="Stats Agency",
        source="overture",
        source_id="test-4",
        city="sofia",
    )
    await submit_audit(
        website_id=ws["website_id"],
        robots_txt_ok=True,
        anti_scraping_detected=False,
        api_detected=True,
        property_count=100,
        listing_quality_score=0.9,
        overall_score=42,
    )

    stats = await get_stats()
    assert stats["websites_discovered"] == 1
    assert stats["websites_audited"] == 1
    assert stats["average_score"] == 42.0


# ---------------------------------------------------------------------------
# Full pipeline integration test
# ---------------------------------------------------------------------------


async def test_full_pipeline(pool_conn: asyncpg.Connection) -> None:
    """Test the full discovery → audit pipeline flow."""
    # 1. Report a website for a city
    ws = await report_website(
        url="https://test-pipeline-example.com",
        name="Pipeline Agency",
        city="sofia",
        source="overture",
        source_id="pipeline",
    )
    assert ws["created"] is True

    # 2. Get unaudited website
    unaudited = await get_unaudited_website()
    assert unaudited["url"] == "https://test-pipeline-example.com"

    # 3. Submit audit
    audit = await submit_audit(
        website_id=unaudited["id"],
        robots_txt_ok=True,
        anti_scraping_detected=False,
        api_detected=True,
        property_count=250,
        listing_quality_score=0.75,
        tech_stack=["React", "Node.js"],
        overall_score=55,
    )
    assert audit["status"] == "audited"

    # 4. Check stats reflect the work
    stats = await get_stats()
    assert stats["websites_discovered"] == 1
    assert stats["websites_audited"] == 1


# ---------------------------------------------------------------------------
# Atomic claim tests (real DB — concurrent FOR UPDATE SKIP LOCKED)
# ---------------------------------------------------------------------------


async def test_get_unaudited_website_skips_locked_row(
    fresh_db: asyncpg.Connection,
) -> None:
    """FOR UPDATE SKIP LOCKED skips a website row locked by another transaction.

    Seeds two pending websites via ``report_website()`` (committed, visible
    to all connections), then locks the earlier-created one in a separate
    ``fresh_db`` transaction.  ``get_unaudited_website()`` opens its own
    connection where ``FOR UPDATE SKIP LOCKED`` must skip the locked row
    and return the other website — promptly, without blocking.
    """
    # Seed two pending websites.
    a = await report_website(
        url="https://test-claim-a-example.com",
        name="Claim A",
        source="overture",
        source_id="test-6",
        city="sofia",
    )
    b = await report_website(
        url="https://test-claim-b-example.com",
        name="Claim B",
        source="overture",
        source_id="test-7",
        city="sofia",
    )
    assert a["website_id"] != b["website_id"]

    # Lock the earlier-created website (ORDER BY created_at would pick it first).
    async with fresh_db.transaction():
        await fresh_db.execute("SELECT id FROM websites WHERE id = $1 FOR UPDATE", a["website_id"])
        result = await asyncio.wait_for(get_unaudited_website(), timeout=5.0)
        assert result["id"] == b["website_id"], (
            f"Expected website {b['website_id']} (skipped locked row), got {result['id']}"
        )

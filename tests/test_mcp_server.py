"""Tests for the agency-audit MCP server tools.

All tests run against a live PostgreSQL database.

Each test runs in a transaction that the ``pool_conn`` fixture (conftest.py)
rolls back at teardown, seeded with the canonical reference data (44 countries
+ 20 BG cities).  No manual cleanup is required, and exact-count assertions are
safe because the mutable tables start empty.

The MCP tools open their own connections via ``get_pool()``, which the
transaction of the shared ``db_conn`` fixture cannot reach; ``pool_conn``
makes ``get_pool()`` return a pool over the test's connection.
"""

from __future__ import annotations

from typing import Any

import asyncpg

from agency_audit.mcp_server import get_country_progress, get_stats
from tests.db_helpers import link_city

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
    await pool_conn.execute(
        """
        INSERT INTO websites (url, url_key, label, score, audit_status, last_audited_at)
        VALUES ('https://test-stats-example.com/', 'test-stats-example.com', 'Stats Agency',
                42, 'audited', now()),
               ('https://test-pending-example.com/', 'test-pending-example.com',
                'Pending Agency', 0, 'pending', NULL)
        """
    )

    stats = await get_stats()
    assert stats == {
        "websites_discovered": 2,
        "websites_audited": 1,
        "websites_pending": 1,
        "average_score": 42.0,
    }


# ---------------------------------------------------------------------------
# get_country_progress
# ---------------------------------------------------------------------------


async def _website(
    conn: asyncpg.Connection, key: str, status: str, *, score: int = 0, attempts: int = 0
) -> int:
    """Insert a website in audit state *status*; an audited one has a date and *score*."""
    website_id: int = await conn.fetchval(
        """
        INSERT INTO websites (url, url_key, label, score, audit_status, audit_attempts,
                              last_audited_at)
        VALUES ('https://' || $1 || '/', $1, $1, $2, $3, $4,
                CASE WHEN $3 = 'audited' THEN now() END)
        RETURNING id
        """,
        key,
        score,
        status,
        attempts,
    )
    return website_id


async def _place_without_city(conn: asyncpg.Connection, website_id: int, country: str) -> None:
    """Give the website a place in *country* that has no city."""
    await conn.execute(
        """
        INSERT INTO places (source, source_id, url, url_key, name, country)
        SELECT 'overture', 'test-' || w.id || '-' || $2, w.url, w.url_key, w.label, $2
        FROM websites w
        WHERE w.id = $1
        """,
        website_id,
        country,
    )


def _counts(country: dict[str, Any]) -> dict[str, Any]:
    return {
        key: country[key]
        for key in (
            "websites_total",
            "websites_pending",
            "websites_pending_exhausted",
            "websites_auditing",
            "websites_audited",
            "websites_failed",
            "avg_score",
        )
    }


async def test_get_country_progress_counts_the_websites_of_each_country_by_audit_state(
    pool_conn: asyncpg.Connection,
) -> None:
    """Each website counts once in each country where it has a place, with or without a city."""
    city = {
        slug: await pool_conn.fetchval(
            "SELECT id FROM cities WHERE country = 'BG' AND slug = $1", slug
        )
        for slug in ("sofia", "plovdiv")
    }
    # Bulgaria: places in its cities and without a city.
    pending = await _website(pool_conn, "pending.example.com", "pending")
    await link_city(pool_conn, pending, city["sofia"])
    exhausted = await _website(pool_conn, "exhausted.example.com", "pending", attempts=3)
    await _place_without_city(pool_conn, exhausted, "BG")
    auditing = await _website(pool_conn, "auditing.example.com", "auditing")
    await link_city(pool_conn, auditing, city["sofia"])
    await link_city(pool_conn, auditing, city["plovdiv"])
    audited = await _website(pool_conn, "audited.example.com", "audited", score=80)
    await link_city(pool_conn, audited, city["plovdiv"])
    failed = await _website(pool_conn, "failed.example.com", "failed", attempts=3)
    await _place_without_city(pool_conn, failed, "BG")
    # Spain, which has no city: a website with a place there and one in Sofia,
    # and a failed one.
    both = await _website(pool_conn, "both.example.com", "audited", score=40)
    await _place_without_city(pool_conn, both, "ES")
    await link_city(pool_conn, both, city["sofia"])
    es_failed = await _website(pool_conn, "es-failed.example.com", "failed", attempts=3)
    await _place_without_city(pool_conn, es_failed, "ES")
    # Germany is not active.
    de_pending = await _website(pool_conn, "de-pending.example.com", "pending")
    await _place_without_city(pool_conn, de_pending, "DE")

    active = await get_country_progress()

    assert [c["iso"] for c in active] == ["ES", "BE", "BG", "RS"]
    by_iso = {c["iso"]: c for c in active}
    assert _counts(by_iso["BG"]) == {
        "websites_total": 6,
        "websites_pending": 2,
        "websites_pending_exhausted": 1,
        "websites_auditing": 1,
        "websites_audited": 2,
        "websites_failed": 1,
        "avg_score": 60.0,
    }
    assert _counts(by_iso["ES"]) == {
        "websites_total": 2,
        "websites_pending": 0,
        "websites_pending_exhausted": 0,
        "websites_auditing": 0,
        "websites_audited": 1,
        "websites_failed": 1,
        "avg_score": 40.0,
    }
    assert by_iso["BG"]["cities"] == 20
    assert by_iso["ES"]["cities"] == 0
    assert by_iso["ES"]["coverage"] is None
    assert by_iso["BE"]["websites_total"] == 0

    every = {c["iso"]: c for c in await get_country_progress(active_only=False)}
    assert len(every) == 44
    assert every["DE"]["active"] is False
    assert every["DE"]["websites_pending"] == 1

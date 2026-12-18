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

import json
from typing import Any

import asyncpg

from agency_audit.mcp_server import get_stats, get_tick_runs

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
# get_tick_runs
# ---------------------------------------------------------------------------


async def _insert_tick(
    conn: asyncpg.Connection,
    finished_at: str,
    duration_seconds: float,
    summary: dict[str, Any],
    *,
    country: str | None = None,
    error: str | None = None,
) -> None:
    """Insert a tick row as ``log_tick_run`` writes it, at *finished_at*."""
    await conn.execute(
        "INSERT INTO audit_log (country, run_type, started_at, finished_at, duration_seconds,"
        " summary, error)"
        " VALUES ($1, 'tick', $2::text::timestamptz, $2::text::timestamptz, $3, $4::jsonb, $5)",
        country,
        finished_at,
        duration_seconds,
        json.dumps(summary),
        error,
    )


_NO_REFRESH = {
    "places_found": None,
    "places_created": None,
    "places_deleted": None,
    "websites_created": None,
    "websites_deleted": None,
}


async def test_get_tick_runs_newest_first_with_seconds_per_audit(
    pool_conn: asyncpg.Connection,
) -> None:
    """A run without a refresh has its seconds per audit; a run with one has none."""
    await _insert_tick(
        pool_conn,
        "2026-12-18T03:30:00+00:00",
        500.0,
        {"released_websites": 2, "audited": 90, "failed": 5, "reaudited": 4}
        | {"reaudits_failed": 1, "source": None, "release": None}
        | _NO_REFRESH,
    )
    await _insert_tick(
        pool_conn,
        "2026-12-17T04:00:00+00:00",
        3600.5,
        {"released_websites": 0, "audited": 100, "failed": 0, "reaudited": 0}
        | {"reaudits_failed": 0, "source": "overture", "release": "2026-12-10.0"}
        | {"places_found": 900, "places_created": 30, "places_deleted": 4}
        | {"websites_created": 20, "websites_deleted": 3},
        country="BG",
    )
    await pool_conn.execute(
        "INSERT INTO audit_log (run_type, finished_at, duration_seconds)"
        " VALUES ('full_loop', now(), 10)"
    )

    runs = await get_tick_runs()

    assert runs == [
        {
            "started_at": "2026-12-18T03:21:40+00:00",
            "finished_at": "2026-12-18T03:30:00+00:00",
            "duration_seconds": 500.0,
            "released_websites": 2,
            "audited": 90,
            "failed": 5,
            "reaudited": 4,
            "reaudits_failed": 1,
            "source": None,
            "country": None,
            "release": None,
            **_NO_REFRESH,
            "error": None,
            "audit_seconds_per_website": 5.0,
        },
        {
            "started_at": "2026-12-17T02:59:59.500000+00:00",
            "finished_at": "2026-12-17T04:00:00+00:00",
            "duration_seconds": 3600.5,
            "released_websites": 0,
            "audited": 100,
            "failed": 0,
            "reaudited": 0,
            "reaudits_failed": 0,
            "source": "overture",
            "country": "BG",
            "release": "2026-12-10.0",
            "places_found": 900,
            "places_created": 30,
            "places_deleted": 4,
            "websites_created": 20,
            "websites_deleted": 3,
            "error": None,
            "audit_seconds_per_website": None,
        },
    ]
    assert [run["finished_at"] for run in await get_tick_runs(limit=1)] == [
        "2026-12-18T03:30:00+00:00"
    ]


async def test_get_tick_runs_run_without_audits(pool_conn: asyncpg.Connection) -> None:
    """A run that neither refreshed nor audited has no seconds per audit."""
    await _insert_tick(
        pool_conn,
        "2026-12-18T03:30:00+00:00",
        1.5,
        {"released_websites": 0, "audited": 0, "failed": 0, "reaudited": 0}
        | {"reaudits_failed": 0, "source": None, "release": None}
        | _NO_REFRESH,
        error="latest osm release unknown: timeout",
    )

    [run] = await get_tick_runs()

    assert (run["error"], run["audit_seconds_per_website"]) == (
        "latest osm release unknown: timeout",
        None,
    )

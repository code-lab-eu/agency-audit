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

from agency_audit.audit.platform_detection import PLATFORM_RULES
from agency_audit.mcp_server import (
    get_country_progress,
    get_platform_counts,
    get_stats,
    get_tick_runs,
)
from agency_audit.sources import store_failure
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
        " VALUES ($1, 'tick', $2::text::timestamptz - make_interval(secs => $3::numeric(8,2)),"
        " $2::text::timestamptz, $3, $4::jsonb, $5)",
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
        "INSERT INTO audit_log (run_type, started_at, finished_at, duration_seconds)"
        " VALUES ('full_loop', now() - interval '10 seconds', now(), 10)"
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


async def test_get_country_progress_gives_the_latest_failed_refresh(
    pool_conn: asyncpg.Connection,
) -> None:
    """refresh_failed_at is the latest failure of any source of the country, in ISO 8601."""
    await store_failure(pool_conn, "overture", "BG", "2026-11-18.0", "IO Error")
    await store_failure(pool_conn, "osm", "BG", "2026-12", "no extract")
    await pool_conn.execute(
        "UPDATE place_refresh_failures SET failed_at = CASE source"
        " WHEN 'osm' THEN timestamptz '2026-12-20 10:00+00'"
        " ELSE timestamptz '2026-12-19 10:00+00' END"
    )

    by_iso = {c["iso"]: c for c in await get_country_progress()}

    assert by_iso["BG"]["refresh_failed"] is True
    assert by_iso["BG"]["refresh_failed_at"] == "2026-12-20T10:00:00+00:00"
    assert by_iso["ES"]["refresh_failed"] is False
    assert by_iso["ES"]["refresh_failed_at"] is None


# ---------------------------------------------------------------------------
# get_platform_counts
# ---------------------------------------------------------------------------


async def _audited_on(
    conn: asyncpg.Connection,
    key: str,
    audit_data: dict[str, Any],
    *,
    status: str = "audited",
    phorge_task_id: int | None = None,
) -> None:
    """Insert a website in audit state *status* with *audit_data*, and a Phorge task if
    *phorge_task_id* is given."""
    await conn.execute(
        """
        INSERT INTO websites (url, url_key, label, audit_status, last_audited_at, audit_data,
                              phorge_task_id, phorge_task_phid)
        VALUES ('https://' || $1 || '/', $1, $1, $2, CASE WHEN $2 = 'audited' THEN now() END,
                $3::jsonb, $4::int, 'PHID-TASK-' || $4::int)
        """,
        key,
        status,
        json.dumps(audit_data),
        phorge_task_id,
    )


async def test_get_platform_counts_counts_the_websites_of_each_platform(
    pool_conn: asyncpg.Connection,
) -> None:
    """Each rule has its websites and those with a Phorge task; None has the audited
    websites without a known platform."""
    realhomes = {"platform": "realhomes", "platform_supported": True}
    await _audited_on(pool_conn, "rh-radar.example.com", realhomes, phorge_task_id=1500)
    await _audited_on(pool_conn, "rh.example.com", realhomes)
    await _audited_on(
        pool_conn, "houzez.example.com", {"platform": "houzez", "platform_supported": False}
    )
    await _audited_on(pool_conn, "no-platform.example.com", {"score": 10})
    await _audited_on(
        pool_conn,
        "removed-rule.example.com",
        {"platform": "gone", "platform_supported": True},
        phorge_task_id=1501,
    )
    await _audited_on(pool_conn, "pending.example.com", {}, status="pending", phorge_task_id=1502)

    counts = await get_platform_counts()

    by_platform = {count["platform"]: count for count in counts}
    assert [count["platform"] for count in counts] == [
        *(rule.id for rule in PLATFORM_RULES),
        None,
    ]
    assert by_platform["realhomes"] == {
        "platform": "realhomes",
        "label": "RealHomes (WordPress theme)",
        "supported": True,
        "websites": 2,
        "websites_in_radar": 1,
    }
    assert by_platform["houzez"] == {
        "platform": "houzez",
        "label": "Houzez (WordPress theme)",
        "supported": False,
        "websites": 1,
        "websites_in_radar": 0,
    }
    assert by_platform["zabun"] == {
        "platform": "zabun",
        "label": "Zabun / SkarabeeCMS",
        "supported": True,
        "websites": 0,
        "websites_in_radar": 0,
    }
    assert by_platform[None] == {
        "platform": None,
        "label": None,
        "supported": None,
        "websites": 2,
        "websites_in_radar": 1,
    }

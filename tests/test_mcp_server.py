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

import asyncpg

from agency_audit.mcp_server import get_stats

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

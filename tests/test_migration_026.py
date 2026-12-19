"""Migration 026 drops the table discovery_log."""

from __future__ import annotations

import asyncpg


async def test_there_is_no_table_discovery_log(db_conn: asyncpg.Connection) -> None:
    assert await db_conn.fetchval("SELECT to_regclass('discovery_log')") is None

"""Migration 020 drops the discovery state of a city."""

from __future__ import annotations

import asyncpg


async def test_cities_have_no_discovery_columns(db_conn: asyncpg.Connection) -> None:
    columns = await db_conn.fetch(
        "SELECT column_name FROM information_schema.columns"
        " WHERE table_name = 'cities' AND column_name LIKE 'discovery%'"
    )
    assert columns == []

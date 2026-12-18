"""Migration 024 deletes the tick runs that discovered a city.

The test builds a private database at migration 023 with a tick row in each
old format, a current tick row with and without a refresh, and a row of another
run type, applies 024, and checks that only the old tick rows are gone.  The
old formats are those that ``log_tick_run`` wrote: before the refresh per
country (b7d4b56), ``released_cities``, ``city`` and ``websites_found`` without
a ``source`` key; from then up to the removal of the discovery per city
(d5be7d2), ``released_cities`` next to ``source`` and ``release``.  Both old
rows hold ``released_cities``, which the migration's last clause matches; the
first also lacks ``source``, which the clause ``NOT summary ? 'source'`` of the
task matches.  Since every tick row before d5be7d2 holds ``released_cities``,
no real row is deleted by the ``source`` clause alone, so the test does not pin
down each clause separately.
"""

from __future__ import annotations

import json
import shutil
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

import asyncpg
import pytest

from agency_audit.migrations import run_migrations

MIGRATIONS = Path(__file__).resolve().parents[1] / "src" / "agency_audit" / "migrations"
MIGRATION_024 = MIGRATIONS / "024_delete_old_tick_runs.sql"


def _with_db(dsn: str, name: str) -> str:
    return urlunparse(urlparse(dsn)._replace(path=f"/{name}"))


@pytest.fixture
async def db_at_023(postgres_dsn: str, tmp_path: Path) -> AsyncIterator[asyncpg.Connection]:
    """A private database with migrations up to 023 applied."""
    for sql in MIGRATIONS.glob("*.sql"):
        if sql.name < "024":
            shutil.copy(sql, tmp_path / sql.name)
    name = f"aa_test_m024_{uuid.uuid4().hex[:8]}"
    maint = await asyncpg.connect(dsn=postgres_dsn)
    await maint.execute(f'CREATE DATABASE "{name}"')
    conn = await asyncpg.connect(dsn=_with_db(postgres_dsn, name))
    try:
        await run_migrations(conn, tmp_path)
        yield conn
    finally:
        await conn.close()
        await maint.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await maint.close()


async def _insert(conn: asyncpg.Connection, run_type: str, summary: dict[str, Any]) -> int:
    """Insert an ``audit_log`` row of *run_type* with *summary*."""
    log_id: int = await conn.fetchval(
        "INSERT INTO audit_log (run_type, finished_at, duration_seconds, summary)"
        " VALUES ($1, now(), 60, $2::jsonb) RETURNING id",
        run_type,
        json.dumps(summary),
    )
    return log_id


async def test_the_tick_runs_of_the_city_discovery_are_deleted(
    db_at_023: asyncpg.Connection,
) -> None:
    city = {"released_websites": 0, "released_cities": 1, "audited": 5, "failed": 0}
    await _insert(db_at_023, "tick", city | {"city": "Sofia", "websites_found": 12})
    await _insert(db_at_023, "tick", city | {"source": None, "release": None})
    without_refresh = await _insert(
        db_at_023,
        "tick",
        {"released_websites": 0, "audited": 5, "failed": 1, "source": None, "release": None},
    )
    with_refresh = await _insert(
        db_at_023,
        "tick",
        {"released_websites": 0, "audited": 5, "failed": 1, "source": "osm", "release": "2026-12"},
    )
    full_loop = await _insert(db_at_023, "full_loop", {"websites_audited": 3})

    await db_at_023.execute(MIGRATION_024.read_text())

    rows = await db_at_023.fetch("SELECT id FROM audit_log ORDER BY id")
    assert [row["id"] for row in rows] == [without_refresh, with_refresh, full_loop]

"""Migration 025 sets the start of each run in ``audit_log``.

The test builds a private database at migration 024 with the rows earlier code
left (a run whose ``started_at`` is the time of its insert, its end; a failed
audit of ``agency_audit.loop.retry`` without an end or a duration), applies
025, and checks that the run gets its start, that the failed audit keeps its
time, and that the database then rejects a start that is not the end minus the
duration and a row with only one of the two.
"""

from __future__ import annotations

import shutil
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import asyncpg
import pytest

from agency_audit.migrations import run_migrations

MIGRATIONS = Path(__file__).resolve().parents[1] / "src" / "agency_audit" / "migrations"
MIGRATION_025 = MIGRATIONS / "025_set_audit_log_started_at.sql"

END = datetime(2026, 12, 18, 3, 30, tzinfo=UTC)


def _with_db(dsn: str, name: str) -> str:
    return urlunparse(urlparse(dsn)._replace(path=f"/{name}"))


@pytest.fixture
async def db_at_024(postgres_dsn: str, tmp_path: Path) -> AsyncIterator[asyncpg.Connection]:
    """A private database with migrations up to 024 applied."""
    for sql in MIGRATIONS.glob("*.sql"):
        if sql.name < "025":
            shutil.copy(sql, tmp_path / sql.name)
    name = f"aa_test_m025_{uuid.uuid4().hex[:8]}"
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


async def _insert(
    conn: asyncpg.Connection,
    run_type: str,
    started_at: datetime,
    finished_at: datetime | None,
    duration_seconds: float | None,
) -> int:
    """Insert an ``audit_log`` row of *run_type* with these times."""
    log_id: int = await conn.fetchval(
        "INSERT INTO audit_log (run_type, started_at, finished_at, duration_seconds)"
        " VALUES ($1, $2, $3, $4) RETURNING id",
        run_type,
        started_at,
        finished_at,
        duration_seconds,
    )
    return log_id


async def test_each_run_gets_its_start(db_at_024: asyncpg.Connection) -> None:
    run = await _insert(db_at_024, "tick", END, END, 3600.5)
    failed_audit = await _insert(db_at_024, "audit", END, None, None)

    await db_at_024.execute(MIGRATION_025.read_text())

    rows = await db_at_024.fetch("SELECT id, started_at FROM audit_log ORDER BY id")
    assert [(row["id"], row["started_at"]) for row in rows] == [
        (run, datetime(2026, 12, 18, 2, 29, 59, 500000, tzinfo=UTC)),
        (failed_audit, END),
    ]

    for started_at, finished_at, duration_seconds in (
        (END, END, 60.0),
        (END, END, None),
        (END, None, 60.0),
    ):
        with pytest.raises(asyncpg.exceptions.CheckViolationError):
            await _insert(db_at_024, "tick", started_at, finished_at, duration_seconds)

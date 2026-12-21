"""Migration 027 adds the time a retry of a failed places refresh was requested.

The test builds a private database at migration 026 with a failure that
earlier code left, applies 027, and checks that the failure has no retry
requested, that a retry can be requested after the failure, and that the
database rejects a retry requested before it.
"""

from __future__ import annotations

import shutil
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import asyncpg
import pytest

from agency_audit.migrations import run_migrations

MIGRATIONS = Path(__file__).resolve().parents[1] / "src" / "agency_audit" / "migrations"
MIGRATION_027 = MIGRATIONS / "027_add_retry_requested_at.sql"


def _with_db(dsn: str, name: str) -> str:
    return urlunparse(urlparse(dsn)._replace(path=f"/{name}"))


@pytest.fixture
async def db_at_026(postgres_dsn: str, tmp_path: Path) -> AsyncIterator[asyncpg.Connection]:
    """A private database with migrations up to 026 applied and Spain seeded."""
    for sql in MIGRATIONS.glob("*.sql"):
        if sql.name < "027":
            shutil.copy(sql, tmp_path / sql.name)
    name = f"aa_test_m027_{uuid.uuid4().hex[:8]}"
    maint = await asyncpg.connect(dsn=postgres_dsn)
    await maint.execute(f'CREATE DATABASE "{name}"')
    conn = await asyncpg.connect(dsn=_with_db(postgres_dsn, name))
    try:
        await run_migrations(conn, tmp_path)
        await conn.execute(
            "INSERT INTO countries (iso, label, slug, discovery_rank)"
            " VALUES ('ES', 'Spain', 'spain', 1)"
        )
        yield conn
    finally:
        await conn.close()
        await maint.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await maint.close()


async def test_a_failure_has_no_retry_requested_and_a_retry_follows_the_failure(
    db_at_026: asyncpg.Connection,
) -> None:
    conn = db_at_026
    await conn.execute(
        "INSERT INTO place_refresh_failures (source, country, release, error, failed_at)"
        " VALUES ('overture', 'ES', '2026-11-18.0', 'failed', now() - interval '1 hour')"
    )

    await conn.execute(MIGRATION_027.read_text(encoding="utf-8"))

    assert await conn.fetchval("SELECT retry_requested_at FROM place_refresh_failures") is None
    with pytest.raises(asyncpg.exceptions.CheckViolationError):
        await conn.execute(
            "UPDATE place_refresh_failures SET retry_requested_at = now() - interval '2 hours'"
        )
    await conn.execute("UPDATE place_refresh_failures SET retry_requested_at = now()")
    assert await conn.fetchval("SELECT retry_requested_at > failed_at FROM place_refresh_failures")

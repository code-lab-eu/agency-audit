"""Migration 029 adds the time of the last failed audit of a website.

The test builds a private database at migration 028 with a website whose audit
failed before the migration, applies 029, and checks that the failure has no
time, that a failure can get one, and that the database rejects a time without
the error of the failure.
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
MIGRATION_029 = MIGRATIONS / "029_add_audit_failed_at.sql"


def _with_db(dsn: str, name: str) -> str:
    return urlunparse(urlparse(dsn)._replace(path=f"/{name}"))


@pytest.fixture
async def db_at_028(postgres_dsn: str, tmp_path: Path) -> AsyncIterator[asyncpg.Connection]:
    """A private database with migrations up to 028 applied."""
    for sql in MIGRATIONS.glob("*.sql"):
        if sql.name < "029":
            shutil.copy(sql, tmp_path / sql.name)
    name = f"aa_test_m029_{uuid.uuid4().hex[:8]}"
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


async def test_an_earlier_failure_has_no_time_and_a_time_needs_an_error(
    db_at_028: asyncpg.Connection,
) -> None:
    conn = db_at_028
    website_id = await conn.fetchval(
        "INSERT INTO websites (url, url_key, label, audit_status, audit_attempts,"
        " audit_last_error) VALUES ('https://a.example/', 'a.example', 'A', 'failed', 1,"
        " 'timeout') RETURNING id"
    )

    await conn.execute(MIGRATION_029.read_text(encoding="utf-8"))

    assert await conn.fetchval("SELECT audit_failed_at FROM websites") is None
    await conn.execute("UPDATE websites SET audit_failed_at = now() WHERE id = $1", website_id)
    with pytest.raises(asyncpg.exceptions.CheckViolationError):
        await conn.execute("UPDATE websites SET audit_last_error = NULL WHERE id = $1", website_id)
    await conn.execute(
        "UPDATE websites SET audit_last_error = NULL, audit_failed_at = NULL WHERE id = $1",
        website_id,
    )

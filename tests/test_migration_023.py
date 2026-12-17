"""Migration 023 ties the date of the last audit to the audit status.

The test builds a private database at migration 022 with the rows earlier code
left (an audited website without a date, a pending one with a date, a website
failed once with a date) and rows that keep their state, applies 023, and
checks that the first three return to the queue of new audits with their
Phorge task, that an audited website loses the failed attempts and the error
of audits before its last success, and that the database then rejects an
audited website without a date and a pending one with a date.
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
MIGRATION_023 = MIGRATIONS / "023_add_last_audited_at_check.sql"


def _with_db(dsn: str, name: str) -> str:
    return urlunparse(urlparse(dsn)._replace(path=f"/{name}"))


@pytest.fixture
async def db_at_022(postgres_dsn: str, tmp_path: Path) -> AsyncIterator[asyncpg.Connection]:
    """A private database with migrations up to 022 applied."""
    for sql in MIGRATIONS.glob("*.sql"):
        if sql.name < "023":
            shutil.copy(sql, tmp_path / sql.name)
    name = f"aa_test_m023_{uuid.uuid4().hex[:8]}"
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
    conn: asyncpg.Connection, key: str, status: str, *, dated: bool, attempts: int = 1
) -> int:
    """Insert a website with score 42, *attempts* failed audits and Phorge task 7."""
    website_id: int = await conn.fetchval(
        "INSERT INTO websites (url, url_key, label, score, audit_status, audit_attempts,"
        " audit_last_error, last_audited_at, phorge_task_id)"
        " VALUES ($1, $2, 'Agency', 42, $3, $4, 'timeout', CASE WHEN $5 THEN now() END, 7)"
        " RETURNING id",
        f"https://{key}/",
        key,
        status,
        attempts,
        dated,
    )
    return website_id


async def test_the_rows_that_break_the_rule_return_to_the_new_audits(
    db_at_022: asyncpg.Connection,
) -> None:
    reset = [
        await _insert(db_at_022, "audited-undated.test", "audited", dated=False),
        await _insert(db_at_022, "pending-dated.test", "pending", dated=True),
        await _insert(db_at_022, "failed-once.test", "failed", dated=True),
    ]
    kept = {
        await _insert(db_at_022, "pending.test", "pending", dated=False): ("pending", False),
        await _insert(db_at_022, "failed-new.test", "failed", dated=False): ("failed", False),
    }

    await db_at_022.execute(MIGRATION_023.read_text())

    rows = {
        row["id"]: dict(row)
        for row in await db_at_022.fetch(
            "SELECT id, audit_status, last_audited_at IS NOT NULL AS dated, audit_attempts,"
            " audit_last_error, phorge_task_id FROM websites"
        )
    }
    for website_id in reset:
        assert rows[website_id] == {
            "id": website_id,
            "audit_status": "pending",
            "dated": False,
            "audit_attempts": 0,
            "audit_last_error": None,
            "phorge_task_id": 7,
        }
    for website_id, (status, dated) in kept.items():
        assert (rows[website_id]["audit_status"], rows[website_id]["dated"]) == (status, dated)
        assert (rows[website_id]["audit_attempts"], rows[website_id]["audit_last_error"]) == (
            1,
            "timeout",
        )


async def test_an_audited_website_loses_the_failures_before_its_last_success(
    db_at_022: asyncpg.Connection,
) -> None:
    audited = await _insert(db_at_022, "audited.test", "audited", dated=True, attempts=3)
    failed = await _insert(db_at_022, "failed-3.test", "failed", dated=True, attempts=3)

    await db_at_022.execute(MIGRATION_023.read_text())

    rows = {
        row["id"]: tuple(row)[1:]
        for row in await db_at_022.fetch(
            "SELECT id, audit_status, last_audited_at IS NOT NULL, audit_attempts,"
            " audit_last_error FROM websites"
        )
    }
    assert rows[audited] == ("audited", True, 0, None)
    assert rows[failed] == ("failed", True, 3, "timeout")


async def test_the_status_requires_or_forbids_a_date(db_at_022: asyncpg.Connection) -> None:
    pending = await _insert(db_at_022, "pending.test", "pending", dated=False)
    audited = await _insert(db_at_022, "audited.test", "audited", dated=True)

    await db_at_022.execute(MIGRATION_023.read_text())

    with pytest.raises(asyncpg.CheckViolationError, match="websites_last_audited_at_check"):
        await db_at_022.execute(
            "UPDATE websites SET audit_status = 'audited' WHERE id = $1", pending
        )
    with pytest.raises(asyncpg.CheckViolationError, match="websites_last_audited_at_check"):
        await db_at_022.execute(
            "UPDATE websites SET audit_status = 'pending' WHERE id = $1", audited
        )
    await db_at_022.execute("UPDATE websites SET audit_status = 'failed' WHERE id = $1", audited)
    await db_at_022.execute("UPDATE websites SET audit_status = 'failed' WHERE id = $1", pending)

"""Migration 029 keeps the audit results of the moment of a review.

The test builds a private database at migration 028 with reviews that earlier
code left, applies 029, and checks that a review newer than the last audit of
its website gets the results of that audit, that a review older than it or of
a website without an audit result gets none, and that the database rejects a
review with only some of the three results.
"""

from __future__ import annotations

import json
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
MIGRATION_029 = MIGRATIONS / "029_add_website_review_audit.sql"

AUDITED = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
"""The date of the last audit of the audited websites."""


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


async def _website(
    conn: asyncpg.Connection, key: str, *, audited_at: datetime | None = AUDITED
) -> int:
    """An included website, audited at *audited_at* with the score 65, or never audited."""
    website_id: int = await conn.fetchval(
        "INSERT INTO websites (url, url_key, score, audit_status, audit_data, last_audited_at,"
        " phorge_task_id, phorge_task_phid)"
        " VALUES ($1, $2, $3, $4, $5::jsonb, $6, 7, 'PHID-TASK-7') RETURNING id",
        f"https://{key}/",
        key,
        65 if audited_at else 0,
        "audited" if audited_at else "pending",
        json.dumps({"platform": "wordpress"} if audited_at else {}),
        audited_at,
    )
    return website_id


async def _review(conn: asyncpg.Connection, website_id: int, reviewed_at: datetime) -> int:
    review_id: int = await conn.fetchval(
        "INSERT INTO website_reviews (website_id, outcome, reviewer_phid, reviewer_name,"
        " reviewed_at) VALUES ($1, 'included', 'PHID-USER-pieter', 'Pieter Frenssen', $2)"
        " RETURNING id",
        website_id,
        reviewed_at,
    )
    return review_id


async def _results(conn: asyncpg.Connection, review_id: int) -> tuple[object, ...]:
    row = await conn.fetchrow(
        "SELECT score, audited_at, audit_data FROM website_reviews WHERE id = $1", review_id
    )
    assert row is not None
    score, audited_at, audit_data = row
    return score, audited_at, None if audit_data is None else json.loads(audit_data)


async def test_only_a_review_newer_than_the_last_audit_gets_its_results(
    db_at_028: asyncpg.Connection,
) -> None:
    conn = db_at_028
    newer = await _review(
        conn, await _website(conn, "newer-test.es"), datetime(2026, 12, 2, tzinfo=UTC)
    )
    same_moment = await _review(conn, await _website(conn, "same-test.es"), AUDITED)
    older = await _review(
        conn, await _website(conn, "older-test.es"), datetime(2026, 11, 30, tzinfo=UTC)
    )
    never_audited = await _review(
        conn,
        await _website(conn, "pending-test.es", audited_at=None),
        datetime(2026, 12, 2, tzinfo=UTC),
    )

    await conn.execute(MIGRATION_029.read_text(encoding="utf-8"))

    assert await _results(conn, newer) == (65, AUDITED, {"platform": "wordpress"})
    assert await _results(conn, same_moment) == (65, AUDITED, {"platform": "wordpress"})
    assert await _results(conn, older) == (None, None, None)
    assert await _results(conn, never_audited) == (None, None, None)


@pytest.mark.parametrize(
    ("score", "audited_at", "audit_data"),
    [
        (65, None, None),
        (65, None, "{}"),
        (65, AUDITED, None),
        (None, AUDITED, "{}"),
        (None, AUDITED, None),
        (None, None, "{}"),
    ],
)
async def test_a_review_has_all_three_results_or_none(
    db_at_028: asyncpg.Connection,
    score: int | None,
    audited_at: datetime | None,
    audit_data: str | None,
) -> None:
    conn = db_at_028
    await conn.execute(MIGRATION_029.read_text(encoding="utf-8"))
    website_id = await _website(conn, "agency-test.es")

    with pytest.raises(asyncpg.CheckViolationError):
        await conn.execute(
            "INSERT INTO website_reviews (website_id, outcome, reviewer_phid, reviewer_name,"
            " score, audited_at, audit_data)"
            " VALUES ($1, 'included', 'PHID-USER-pieter', 'Pieter Frenssen', $2, $3, $4::jsonb)",
            website_id,
            score,
            audited_at,
            audit_data,
        )

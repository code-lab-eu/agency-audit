"""Migration 028 adds the reviews of websites: who included a website, and when.

The test builds a private database at migration 027 with a website that
earlier code linked to its Phorge task, applies 028, and checks that the
website has no review, that a review of it can be recorded, that the database
rejects an unknown outcome and a review without a reviewer, and that the
reviews go with their website.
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
MIGRATION_028 = MIGRATIONS / "028_add_website_reviews.sql"


def _with_db(dsn: str, name: str) -> str:
    return urlunparse(urlparse(dsn)._replace(path=f"/{name}"))


@pytest.fixture
async def db_at_027(postgres_dsn: str, tmp_path: Path) -> AsyncIterator[asyncpg.Connection]:
    """A private database with migrations up to 027 applied."""
    for sql in MIGRATIONS.glob("*.sql"):
        if sql.name < "028":
            shutil.copy(sql, tmp_path / sql.name)
    name = f"aa_test_m028_{uuid.uuid4().hex[:8]}"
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


async def test_a_website_linked_before_has_no_review(db_at_027: asyncpg.Connection) -> None:
    conn = db_at_027
    website_id = await conn.fetchval(
        "INSERT INTO websites (url, url_key, phorge_task_id, phorge_task_phid)"
        " VALUES ('https://agency-test.es/', 'agency-test.es', 1480, 'PHID-TASK-1480')"
        " RETURNING id"
    )

    await conn.execute(MIGRATION_028.read_text(encoding="utf-8"))

    assert await conn.fetchval("SELECT count(*) FROM website_reviews") == 0
    reviewed_at = await conn.fetchval(
        "INSERT INTO website_reviews (website_id, outcome, reviewer_phid, reviewer_name)"
        " VALUES ($1, 'included', 'PHID-USER-pieter', 'Pieter Frenssen') RETURNING reviewed_at",
        website_id,
    )
    assert reviewed_at is not None


@pytest.mark.parametrize(
    ("outcome", "phid", "name", "error"),
    [
        ("rejected", "PHID-USER-pieter", "Pieter Frenssen", asyncpg.CheckViolationError),
        ("included", None, "Pieter Frenssen", asyncpg.NotNullViolationError),
        ("included", "PHID-USER-pieter", None, asyncpg.NotNullViolationError),
        (None, "PHID-USER-pieter", "Pieter Frenssen", asyncpg.NotNullViolationError),
    ],
)
async def test_a_review_has_a_known_outcome_and_a_reviewer(
    db_at_027: asyncpg.Connection,
    outcome: str | None,
    phid: str | None,
    name: str | None,
    error: type[Exception],
) -> None:
    conn = db_at_027
    await conn.execute(MIGRATION_028.read_text(encoding="utf-8"))
    website_id = await conn.fetchval(
        "INSERT INTO websites (url, url_key) VALUES ('https://agency-test.es/', 'agency-test.es')"
        " RETURNING id"
    )

    with pytest.raises(error):
        await conn.execute(
            "INSERT INTO website_reviews (website_id, outcome, reviewer_phid, reviewer_name)"
            " VALUES ($1, $2, $3, $4)",
            website_id,
            outcome,
            phid,
            name,
        )


async def test_the_reviews_go_with_their_website(db_at_027: asyncpg.Connection) -> None:
    conn = db_at_027
    await conn.execute(MIGRATION_028.read_text(encoding="utf-8"))
    website_id = await conn.fetchval(
        "INSERT INTO websites (url, url_key) VALUES ('https://agency-test.es/', 'agency-test.es')"
        " RETURNING id"
    )
    await conn.execute(
        "INSERT INTO website_reviews (website_id, outcome, reviewer_phid, reviewer_name)"
        " VALUES ($1, 'included', 'PHID-USER-pieter', 'Pieter Frenssen')",
        website_id,
    )

    await conn.execute("DELETE FROM websites WHERE id = $1", website_id)

    assert await conn.fetchval("SELECT count(*) FROM website_reviews") == 0
    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await conn.execute(
            "INSERT INTO website_reviews (website_id, outcome, reviewer_phid, reviewer_name)"
            " VALUES ($1, 'included', 'PHID-USER-pieter', 'Pieter Frenssen')",
            website_id,
        )

"""Migration 031 stores why a website was rejected, and by whom.

The test builds a private database at migration 030 with the reviews that
earlier code left, inclusions, applies 031, and checks that they stay as they
were, that a rejection with its reasons, note and withdrawal is accepted, and
that the database rejects every state that the constraints refuse.
"""

from __future__ import annotations

import shutil
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

import asyncpg
import pytest

from agency_audit.migrations import run_migrations

MIGRATIONS = Path(__file__).resolve().parents[1] / "src" / "agency_audit" / "migrations"
MIGRATION_031 = MIGRATIONS / "031_add_website_review_rejection.sql"

WITHDRAWN = datetime(2026, 12, 23, 9, 0, tzinfo=UTC)
"""The date of a withdrawal in the tests."""


def _with_db(dsn: str, name: str) -> str:
    return urlunparse(urlparse(dsn)._replace(path=f"/{name}"))


@pytest.fixture
async def db_at_030(postgres_dsn: str, tmp_path: Path) -> AsyncIterator[asyncpg.Connection]:
    """A private database with migrations up to 030 applied."""
    for sql in MIGRATIONS.glob("*.sql"):
        if sql.name < "031":
            shutil.copy(sql, tmp_path / sql.name)
    name = f"aa_test_m031_{uuid.uuid4().hex[:8]}"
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


async def _website(conn: asyncpg.Connection) -> int:
    website_id: int = await conn.fetchval(
        "INSERT INTO websites (url, url_key) VALUES ('https://agency-test.es/', 'agency-test.es')"
        " RETURNING id"
    )
    return website_id


async def _insert(conn: asyncpg.Connection, website_id: int, **columns: Any) -> int:
    """Insert a review of *website_id* by Pieter with *columns*, a rejection by default."""
    values: dict[str, Any] = {
        "website_id": website_id,
        "outcome": "rejected",
        "reviewer_phid": "PHID-USER-pieter",
        "reviewer_name": "Pieter Frenssen",
        "reasons": ["fake"],
    }
    values.update(columns)
    names = ", ".join(values)
    params = ", ".join(f"${i}" for i in range(1, len(values) + 1))
    review_id: int = await conn.fetchval(
        f"INSERT INTO website_reviews ({names}) VALUES ({params}) RETURNING id", *values.values()
    )
    return review_id


async def test_the_existing_inclusions_stay_as_they_were(db_at_030: asyncpg.Connection) -> None:
    conn = db_at_030
    website_id = await _website(conn)
    review_id: int = await conn.fetchval(
        "INSERT INTO website_reviews (website_id, outcome, reviewer_phid, reviewer_name)"
        " VALUES ($1, 'included', 'PHID-USER-pieter', 'Pieter Frenssen') RETURNING id",
        website_id,
    )

    await conn.execute(MIGRATION_031.read_text(encoding="utf-8"))

    row = await conn.fetchrow(
        "SELECT outcome, reviewer_name, reasons, other_reason, note,"
        " withdrawn_at, withdrawn_by_phid, withdrawn_by_name"
        " FROM website_reviews WHERE id = $1",
        review_id,
    )
    assert tuple(row) == ("included", "Pieter Frenssen", [], None, None, None, None, None)


async def test_a_rejection_with_reasons_note_and_withdrawal_is_accepted(
    db_at_030: asyncpg.Connection,
) -> None:
    conn = db_at_030
    await conn.execute(MIGRATION_031.read_text(encoding="utf-8"))
    website_id = await _website(conn)

    review_id = await _insert(
        conn,
        website_id,
        reasons=["not_an_agency", "other"],
        other_reason="Insurance broker",
        note="Sells insurance.",
        withdrawn_at=WITHDRAWN,
        withdrawn_by_phid="PHID-USER-ana",
        withdrawn_by_name="Ana Ivanova",
    )

    assert await conn.fetchval("SELECT reasons FROM website_reviews WHERE id = $1", review_id) == [
        "not_an_agency",
        "other",
    ]


WITHDRAWAL = {
    "withdrawn_at": WITHDRAWN,
    "withdrawn_by_phid": "PHID-USER-ana",
    "withdrawn_by_name": "Ana Ivanova",
}


@pytest.mark.parametrize(
    "columns",
    [
        pytest.param({"outcome": "postponed", "reasons": []}, id="unknown outcome"),
        pytest.param({"reasons": []}, id="rejection without reasons"),
        pytest.param({"outcome": "included"}, id="inclusion with reasons"),
        pytest.param({"reasons": ["fake", "spam"]}, id="unknown reason"),
        pytest.param({"reasons": ["fake", None]}, id="reason NULL"),
        pytest.param({"reasons": ["other"]}, id="other without its text"),
        pytest.param({"other_reason": "A builder"}, id="other text without other"),
        pytest.param({"reasons": ["other"], "other_reason": " \n "}, id="other text of spaces"),
        pytest.param({"note": "  "}, id="note of spaces"),
        pytest.param({"note": ""}, id="empty note"),
        pytest.param({"outcome": "included", "reasons": [], "note": "Fine."}, id="inclusion note"),
        pytest.param({"withdrawn_at": WITHDRAWN}, id="withdrawn without by whom"),
        pytest.param(
            {"withdrawn_by_phid": "PHID-USER-ana", "withdrawn_by_name": "Ana Ivanova"},
            id="withdrawn without date",
        ),
        pytest.param({**WITHDRAWAL, "withdrawn_by_name": None}, id="withdrawn without name"),
        pytest.param(
            {**WITHDRAWAL, "outcome": "included", "reasons": []}, id="withdrawn inclusion"
        ),
    ],
)
async def test_the_database_refuses(db_at_030: asyncpg.Connection, columns: dict[str, Any]) -> None:
    conn = db_at_030
    await conn.execute(MIGRATION_031.read_text(encoding="utf-8"))
    website_id = await _website(conn)

    with pytest.raises(asyncpg.CheckViolationError):
        await _insert(conn, website_id, **columns)

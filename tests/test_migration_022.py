"""Migration 022 adds the slug of a country, for the dashboard URLs.

The test builds a private database at migration 021 with the 44 countries of
the seed, without their slugs, applies 022, and checks that every country gets
the slug of :func:`agency_audit.cities.slugify`, the slug that
``seed/countries.sql`` inserts on a fresh database, and that a slug is required
and unique.
"""

from __future__ import annotations

import shutil
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import asyncpg
import pytest

from agency_audit.cities import slugify
from agency_audit.migrations import run_migrations

MIGRATIONS = Path(__file__).resolve().parents[1] / "src" / "agency_audit" / "migrations"
MIGRATION_022 = MIGRATIONS / "022_add_country_slug.sql"


def _with_db(dsn: str, name: str) -> str:
    return urlunparse(urlparse(dsn)._replace(path=f"/{name}"))


@pytest.fixture
async def db_at_021(
    postgres_dsn: str, db_conn: asyncpg.Connection, tmp_path: Path
) -> AsyncIterator[asyncpg.Connection]:
    """A private database with migrations up to 021 applied and the seeded countries."""
    for sql in MIGRATIONS.glob("*.sql"):
        if sql.name < "022":
            shutil.copy(sql, tmp_path / sql.name)
    seeded = await db_conn.fetch("SELECT iso, label, active, discovery_rank FROM countries")
    name = f"aa_test_m022_{uuid.uuid4().hex[:8]}"
    maint = await asyncpg.connect(dsn=postgres_dsn)
    await maint.execute(f'CREATE DATABASE "{name}"')
    conn = await asyncpg.connect(dsn=_with_db(postgres_dsn, name))
    try:
        await run_migrations(conn, tmp_path)
        await conn.executemany(
            "INSERT INTO countries (iso, label, active, discovery_rank) VALUES ($1, $2, $3, $4)",
            [tuple(row) for row in seeded],
        )
        yield conn
    finally:
        await conn.close()
        await maint.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await maint.close()


async def test_every_country_gets_the_slug_of_its_label(
    db_at_021: asyncpg.Connection, db_conn: asyncpg.Connection
) -> None:
    await db_at_021.execute(MIGRATION_022.read_text())

    migrated = dict(await db_at_021.fetch("SELECT iso, slug FROM countries"))
    seeded = await db_conn.fetch("SELECT iso, label, slug FROM countries")
    assert len(migrated) == len(seeded) == 44
    assert migrated == {row["iso"]: slugify(row["label"]) for row in seeded}
    assert migrated == {row["iso"]: row["slug"] for row in seeded}
    assert migrated["BA"] == "bosnia-and-herzegovina"
    assert migrated["GB"] == "united-kingdom"
    assert len(set(migrated.values())) == 44


async def test_a_country_slug_is_required_and_unique(db_at_021: asyncpg.Connection) -> None:
    await db_at_021.execute(MIGRATION_022.read_text())

    with pytest.raises(asyncpg.UniqueViolationError):
        await db_at_021.execute(
            "INSERT INTO countries (iso, label, slug, discovery_rank)"
            " VALUES ('XX', 'Belgium bis', 'belgium', 101)"
        )
    with pytest.raises(asyncpg.NotNullViolationError):
        await db_at_021.execute(
            "INSERT INTO countries (iso, label, discovery_rank) VALUES ('XX', 'Testland', 101)"
        )

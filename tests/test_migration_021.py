"""Migration 021 adds the area of a country and clears the release of its cities.

The test builds a private database at migration 020 with Spain, the release
of its cities stored, applies 021, and checks that the release is cleared: the
next import of the cities then stores the area of the country with them.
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
MIGRATION_021 = MIGRATIONS / "021_add_country_geometry.sql"


def _with_db(dsn: str, name: str) -> str:
    return urlunparse(urlparse(dsn)._replace(path=f"/{name}"))


@pytest.fixture
async def db_at_020(postgres_dsn: str, tmp_path: Path) -> AsyncIterator[asyncpg.Connection]:
    """A private database with migrations up to 020 applied and Spain seeded."""
    for sql in MIGRATIONS.glob("*.sql"):
        if sql.name < "021":
            shutil.copy(sql, tmp_path / sql.name)
    name = f"aa_test_m021_{uuid.uuid4().hex[:8]}"
    maint = await asyncpg.connect(dsn=postgres_dsn)
    await maint.execute(f'CREATE DATABASE "{name}"')
    conn = await asyncpg.connect(dsn=_with_db(postgres_dsn, name))
    try:
        await run_migrations(conn, tmp_path)
        await conn.execute(
            "INSERT INTO countries (iso, label, discovery_rank, cities_release)"
            " VALUES ('ES', 'Spain', 1, '2026-11-18.0')"
        )
        yield conn
    finally:
        await conn.close()
        await maint.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await maint.close()


async def test_countries_get_an_area_and_their_cities_are_imported_again(
    db_at_020: asyncpg.Connection,
) -> None:
    await db_at_020.execute(MIGRATION_021.read_text())

    row = await db_at_020.fetchrow("SELECT cities_release, geometry FROM countries")
    assert tuple(row) == (None, None)

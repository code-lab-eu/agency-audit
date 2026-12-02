"""Migration 015 replaces the Geonames cities by Overture localities.

The test builds a private database at migration 014 with a Geonames city that
has a cached Google viewport and a place in it, applies 015 and checks that the
city is deleted, its place kept without a city, and the viewport columns gone.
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
MIGRATION_015 = MIGRATIONS / "015_overture_cities.sql"


def _with_db(dsn: str, name: str) -> str:
    return urlunparse(urlparse(dsn)._replace(path=f"/{name}"))


@pytest.fixture
async def db_at_014(postgres_dsn: str, tmp_path: Path) -> AsyncIterator[asyncpg.Connection]:
    """A private database with migrations up to 014 applied and the countries seeded."""
    for sql in MIGRATIONS.glob("*.sql"):
        if sql.name < "015":
            shutil.copy(sql, tmp_path / sql.name)
    name = f"aa_test_m015_{uuid.uuid4().hex[:8]}"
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


async def test_geonames_cities_are_deleted(db_at_014: asyncpg.Connection) -> None:
    conn = db_at_014
    await conn.execute(
        "INSERT INTO countries (iso, label, discovery_rank) VALUES ('ES', 'Spain', 1)"
    )
    madrid = await conn.fetchval(
        """INSERT INTO cities (country, label, slug, population,
                               viewport_low_lat, viewport_low_lng,
                               viewport_high_lat, viewport_high_lng)
           VALUES ('ES', 'Madrid', 'madrid', 3255944, 40.31, -3.83, 40.56, -3.52)
           RETURNING id"""
    )
    place = await conn.fetchval(
        "INSERT INTO places (source, source_id, url, url_key, lat, lng, city_id) "
        "VALUES ('google', 'g-1', 'https://a.es/', 'a.es', 40.42, -3.70, $1) RETURNING id",
        madrid,
    )
    await conn.execute(
        "INSERT INTO discovery_log (city_id, agent, status) VALUES ($1, 'google', 'searched')",
        madrid,
    )

    await conn.execute(MIGRATION_015.read_text(encoding="utf-8"))

    assert await conn.fetchval("SELECT count(*) FROM cities") == 0
    assert await conn.fetchval("SELECT city_id FROM places WHERE id = $1", place) is None
    assert await conn.fetchval("SELECT count(*) FROM discovery_log WHERE city_id IS NULL") == 1
    columns = {
        row["column_name"]
        for row in await conn.fetch(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'cities'"
        )
    }
    assert not any(column.startswith("viewport_") for column in columns)
    assert {"division_id", "wikidata", "division_class", "geometry", "bbox_xmin"} <= columns


async def test_division_id_is_unique(db_at_014: asyncpg.Connection) -> None:
    conn = db_at_014
    await conn.execute(MIGRATION_015.read_text(encoding="utf-8"))
    await conn.execute(
        "INSERT INTO countries (iso, label, discovery_rank) VALUES ('ES', 'Spain', 1)"
    )
    insert = (
        "INSERT INTO cities (country, division_id, label, slug, geometry, "
        "bbox_xmin, bbox_ymin, bbox_xmax, bbox_ymax) "
        "VALUES ('ES', 'div-1', 'Getafe', $1, '\\x00', 0, 0, 1, 1)"
    )
    await conn.execute(insert, "getafe")

    with pytest.raises(asyncpg.UniqueViolationError):
        await conn.execute(insert, "getafe-2")

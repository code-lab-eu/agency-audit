"""Migration 017 prepares the per-country refresh of the places.

The test builds a private database at migration 016 with an active place in a
city, a place without a city and a retired place, applies 017 and checks that
the retired place is deleted, the others keep their rows with the country of
their city, ``retired_at`` is gone, and ``place_refreshes`` exists.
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
from tests.db_helpers import insert_city

MIGRATIONS = Path(__file__).resolve().parents[1] / "src" / "agency_audit" / "migrations"
MIGRATION_017 = MIGRATIONS / "017_place_refreshes.sql"


def _with_db(dsn: str, name: str) -> str:
    return urlunparse(urlparse(dsn)._replace(path=f"/{name}"))


@pytest.fixture
async def db_at_016(postgres_dsn: str, tmp_path: Path) -> AsyncIterator[asyncpg.Connection]:
    """A private database with migrations up to 016 applied and Spain seeded."""
    for sql in MIGRATIONS.glob("*.sql"):
        if sql.name < "017":
            shutil.copy(sql, tmp_path / sql.name)
    name = f"aa_test_m017_{uuid.uuid4().hex[:8]}"
    maint = await asyncpg.connect(dsn=postgres_dsn)
    await maint.execute(f'CREATE DATABASE "{name}"')
    conn = await asyncpg.connect(dsn=_with_db(postgres_dsn, name))
    try:
        await run_migrations(conn, tmp_path)
        await conn.execute(
            "INSERT INTO countries (iso, label, discovery_rank) VALUES ('ES', 'Spain', 1)"
        )
        yield conn
    finally:
        await conn.close()
        await maint.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await maint.close()


async def _insert_place(
    conn: asyncpg.Connection, source_id: str, city_id: int | None, retired: bool = False
) -> int:
    place_id: int = await conn.fetchval(
        "INSERT INTO places (source, source_id, url, url_key, city_id, retired_at)"
        " VALUES ('google', $1, 'https://a.es/', 'a.es', $2,"
        " CASE WHEN $3 THEN now() END) RETURNING id",
        source_id,
        city_id,
        retired,
    )
    return place_id


async def test_places_lose_retired_at_and_take_the_country_of_their_city(
    db_at_016: asyncpg.Connection,
) -> None:
    conn = db_at_016
    # insert_city writes the discovery_status column, which 017 keeps.
    madrid = await insert_city(conn, "madrid", 3000000, country="ES")
    active = await _insert_place(conn, "g-active", madrid)
    no_city = await _insert_place(conn, "g-no-city", None)
    await _insert_place(conn, "g-retired", madrid, retired=True)
    website = await conn.fetchval(
        "INSERT INTO websites (url, url_key, label) VALUES ('https://a.es/', 'a.es', 'A')"
        " RETURNING id"
    )

    await conn.execute(MIGRATION_017.read_text(encoding="utf-8"))

    rows = await conn.fetch("SELECT id, country FROM places ORDER BY id")
    assert [tuple(r) for r in rows] == [(active, "ES"), (no_city, None)]
    columns = {
        row["column_name"]
        for row in await conn.fetch(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'places'"
        )
    }
    assert "retired_at" not in columns
    assert "country" in columns
    assert [tuple(r) for r in await conn.fetch("SELECT * FROM website_cities")] == [
        (website, madrid)
    ]
    assert await conn.fetchval("SELECT website_id FROM website_place") == website
    indexes = await conn.fetch(
        "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'places'"
    )
    assert not any("WHERE" in r["indexdef"] for r in indexes)


async def test_identity_overrides_of_the_first_refreshes_are_seeded(
    db_at_016: asyncpg.Connection,
) -> None:
    """A domain the dashboard already lists keeps its rule."""
    conn = db_at_016
    await conn.execute(
        "INSERT INTO website_identity_overrides (rule, domain)"
        " VALUES ('excluded_domains', 'wordpress.com')"
    )

    await conn.execute(MIGRATION_017.read_text(encoding="utf-8"))

    rules = {
        row["domain"]: row["rule"]
        for row in await conn.fetch("SELECT domain, rule FROM website_identity_overrides")
    }
    assert rules["youtube.com"] == "excluded_domains"
    assert rules["weebly.com"] == "split_by_subdomain"
    assert rules["wordpress.com"] == "excluded_domains"
    assert len(rules) == 25


async def test_place_refreshes_has_one_row_per_source_and_country(
    db_at_016: asyncpg.Connection,
) -> None:
    conn = db_at_016
    await conn.execute(MIGRATION_017.read_text(encoding="utf-8"))
    insert = (
        "INSERT INTO place_refreshes (source, country, release, places)"
        " VALUES ('overture', 'ES', $1, 10)"
    )
    await conn.execute(insert, "2026-10-21.0")

    with pytest.raises(asyncpg.UniqueViolationError):
        await conn.execute(insert, "2026-11-18.0")
    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await conn.execute(
            "INSERT INTO place_refreshes (source, country, release, places)"
            " VALUES ('overture', 'XX', '2026-11-18.0', 1)"
        )


async def test_place_refresh_failures_has_one_row_per_source_and_country(
    db_at_016: asyncpg.Connection,
) -> None:
    conn = db_at_016
    await conn.execute(MIGRATION_017.read_text(encoding="utf-8"))
    insert = (
        "INSERT INTO place_refresh_failures (source, country, release, error)"
        " VALUES ('overture', $1, '2026-11-18.0', 'failed')"
    )
    await conn.execute(insert, "ES")

    assert await conn.fetchval(
        "SELECT failed_at > now() - interval '1 hour' FROM place_refresh_failures"
    )
    with pytest.raises(asyncpg.UniqueViolationError):
        await conn.execute(insert, "ES")
    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await conn.execute(insert, "XX")

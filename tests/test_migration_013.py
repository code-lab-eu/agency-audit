"""Migration 013 moves the place data of websites into the places table.

The test builds a private database at migration 012, stores websites with the
Google columns and city links of today, applies 013 and checks that every
website keeps its name, phone, address and cities.
"""

from __future__ import annotations

import json
import shutil
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import asyncpg
import pytest

from agency_audit.migrations import run_migrations

MIGRATIONS = Path(__file__).resolve().parents[1] / "src" / "agency_audit" / "migrations"
MIGRATION_013 = MIGRATIONS / "013_add_places.sql"


def _with_db(dsn: str, name: str) -> str:
    return urlunparse(urlparse(dsn)._replace(path=f"/{name}"))


@pytest.fixture
async def db_at_012(postgres_dsn: str, tmp_path: Path) -> AsyncIterator[asyncpg.Connection]:
    """A private database with migrations up to 012 applied."""
    for sql in MIGRATIONS.glob("*.sql"):
        if sql.name < "013":
            shutil.copy(sql, tmp_path / sql.name)
    name = f"aa_test_m013_{uuid.uuid4().hex[:8]}"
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


async def _city(conn: asyncpg.Connection, slug: str, population: int) -> int:
    city_id: int = await conn.fetchval(
        "INSERT INTO cities (country, label, slug, population) "
        "VALUES ('BE', $1, $1, $2) RETURNING id",
        slug,
        population,
    )
    return city_id


async def test_migration_keeps_names_phones_and_cities(db_at_012: asyncpg.Connection) -> None:
    conn = db_at_012
    await conn.execute(
        "INSERT INTO countries (iso, label, discovery_rank) VALUES ('BE', 'Belgium', 1)"
    )
    antwerpen = await _city(conn, "antwerpen", 500_000)
    hasselt = await _city(conn, "hasselt", 80_000)

    heylen = await conn.fetchval(
        "INSERT INTO websites (url, url_key, label, maps_place_id, address, phone) "
        "VALUES ('https://www.heylen.be/', 'heylen.be', 'Heylen Vastgoed', 'ChIJheylen', "
        "'Meir 1, Antwerpen', '+32 3 000 00 00') RETURNING id"
    )
    for city_id, via in [(antwerpen, "google_maps"), (hasselt, "google_maps_browser")]:
        await conn.execute(
            "INSERT INTO website_cities (website_id, city_id, discovered_via) VALUES ($1, $2, $3)",
            heylen,
            city_id,
            via,
        )
    await conn.execute(
        "INSERT INTO discovery_log (city_id, website_id, agent, status) "
        "VALUES ($1, $2, 'google_maps', 'found')",
        antwerpen,
        heylen,
    )
    # A website with a phone but no city, and one with nothing to move.
    lonely = await conn.fetchval(
        "INSERT INTO websites (url, url_key, label, phone) "
        "VALUES ('https://lonely.be/', 'lonely.be', 'Lonely', '+32 9 000') RETURNING id"
    )
    bare = await conn.fetchval(
        "INSERT INTO websites (url, url_key, label) "
        "VALUES ('https://bare.be/', 'bare.be', 'Bare') RETURNING id"
    )

    await conn.execute(MIGRATION_013.read_text(encoding="utf-8"))

    places = await conn.fetch(
        "SELECT source, source_id, url, url_key, name, address, phone, city_id, raw, retired_at "
        "FROM places WHERE url_key = 'heylen.be' ORDER BY city_id"
    )
    assert [(p["source"], p["source_id"], p["city_id"]) for p in places] == sorted(
        [
            ("google", f"website-{heylen}-city-{antwerpen}", antwerpen),
            ("google", f"website-{heylen}-city-{hasselt}", hasselt),
        ],
        key=lambda p: p[2],
    )
    for place in places:
        assert place["url"] == "https://www.heylen.be/"
        assert place["name"] == "Heylen Vastgoed"
        assert place["address"] == "Meir 1, Antwerpen"
        assert place["phone"] == "+32 3 000 00 00"
        assert place["retired_at"] is None
        assert json.loads(place["raw"])["place_id"] == "ChIJheylen"
    assert {json.loads(p["raw"])["discovered_via"] for p in places} == {
        "google_maps",
        "google_maps_browser",
    }

    cities = await conn.fetch(
        "SELECT city_id FROM website_cities WHERE website_id = $1 ORDER BY city_id", heylen
    )
    assert [c["city_id"] for c in cities] == sorted([antwerpen, hasselt])
    shown = await conn.fetchrow(
        "SELECT name, phone, address FROM website_place WHERE website_id = $1", heylen
    )
    assert tuple(shown) == ("Heylen Vastgoed", "+32 3 000 00 00", "Meir 1, Antwerpen")

    lonely_place = await conn.fetchrow(
        "SELECT source_id, phone, city_id FROM places WHERE url_key = 'lonely.be'"
    )
    assert tuple(lonely_place) == (f"website-{lonely}", "+32 9 000", None)
    lonely_cities = "SELECT count(*) FROM website_cities WHERE website_id = $1"
    assert await conn.fetchval(lonely_cities, lonely) == 0
    assert await conn.fetchval("SELECT count(*) FROM places WHERE url_key = 'bare.be'") == 0
    assert await conn.fetchval("SELECT label FROM websites WHERE id = $1", bare) == "Bare"

    columns = {
        r["column_name"]
        for r in await conn.fetch(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'websites'"
        )
    }
    assert not columns & {"maps_place_id", "address", "phone"}
    assert await conn.fetchval("SELECT website_id FROM discovery_log") == heylen


async def test_places_are_unique_on_source_and_source_id(db_at_012: asyncpg.Connection) -> None:
    conn = db_at_012
    await conn.execute(MIGRATION_013.read_text(encoding="utf-8"))

    await conn.execute("INSERT INTO places (source, source_id) VALUES ('osm', 'node/1')")
    await conn.execute("INSERT INTO places (source, source_id) VALUES ('overture', 'node/1')")
    with pytest.raises(asyncpg.UniqueViolationError):
        await conn.execute("INSERT INTO places (source, source_id) VALUES ('osm', 'node/1')")
    with pytest.raises(asyncpg.CheckViolationError):
        await conn.execute("INSERT INTO places (source, source_id) VALUES ('foursquare', 'x')")
    for confidence in ("90", "-0.1", "'NaN'"):
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(
                "INSERT INTO places (source, source_id, confidence) "
                f"VALUES ('osm', 'node/2', {confidence})"
            )

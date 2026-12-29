"""Migration 019 deletes the content of Google Maps discovery.

The test builds a private database at migration 018 with Google places, an
Overture place, Google discovery_log rows and websites whose labels are the
names of Google places, applies 019 and the migrations after it, then rebuilds
the websites as ``db-init`` does after the migrations.  No Google place, Google
name or Google log row is left; the websites only Google found are deleted
unless they have a Phorge task.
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
from agency_audit.places import rebuild_websites
from tests.db_helpers import insert_city

MIGRATIONS = Path(__file__).resolve().parents[1] / "src" / "agency_audit" / "migrations"
MIGRATION_019 = MIGRATIONS / "019_drop_google_places.sql"


def _with_db(dsn: str, name: str) -> str:
    return urlunparse(urlparse(dsn)._replace(path=f"/{name}"))


@pytest.fixture
async def db_at_018(postgres_dsn: str, tmp_path: Path) -> AsyncIterator[asyncpg.Connection]:
    """A private database with migrations up to 018 applied and Spain seeded."""
    for sql in MIGRATIONS.glob("*.sql"):
        if sql.name < "019":
            shutil.copy(sql, tmp_path / sql.name)
    name = f"aa_test_m019_{uuid.uuid4().hex[:8]}"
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


async def _website(conn: asyncpg.Connection, key: str, label: str, task: int | None = None) -> int:
    website_id: int = await conn.fetchval(
        "INSERT INTO websites (url, url_key, label, phorge_task_id)"
        " VALUES ($1, $2, $3, $4) RETURNING id",
        f"https://{key}/",
        key,
        label,
        task,
    )
    return website_id


async def _place(
    conn: asyncpg.Connection, source: str, source_id: str, key: str, name: str, city: int
) -> int:
    place_id: int = await conn.fetchval(
        "INSERT INTO places (source, source_id, url, url_key, name, city_id, country, confidence)"
        " VALUES ($1, $2, $3, $4, $5, $6, 'ES', 0.9) RETURNING id",
        source,
        source_id,
        f"https://{key}/",
        key,
        name,
        city,
    )
    return place_id


async def test_google_content_is_deleted(db_at_018: asyncpg.Connection) -> None:
    conn = db_at_018
    madrid = await insert_city(conn, "madrid", 3_000_000, country="ES")
    # Found by Google only; by Google and Overture; by Overture only; by Google
    # only, with a Phorge task; with a Phorge task and no place left.
    google_only = await _website(conn, "google-only.es", "Google Name A")
    both = await _website(conn, "both.es", "Google Name B")
    overture_only = await _website(conn, "overture-only.es", "Overture Name C")
    tasked = await _website(conn, "tasked.es", "Google Name D", task=1454)
    placeless = await _website(conn, "placeless.es", "Google Name E", task=1455)
    google_a = await _place(conn, "google", "ChIJa", "google-only.es", "Google Name A", madrid)
    await _place(conn, "google", "ChIJb", "both.es", "Google Name B", madrid)
    overture_b = await _place(conn, "overture", "ovt-b", "both.es", "Overture Name B", madrid)
    await _place(conn, "overture", "ovt-c", "overture-only.es", "Overture Name C", madrid)
    await _place(conn, "google", "ChIJd", "tasked.es", "Google Name D", madrid)
    for agent, query, website, place in [
        ("google", "Google Name A @ google-only.es", google_only, google_a),
        ("google", "inmobiliaria,agencia inmobiliaria", None, None),
        ("google_maps", "Google Name B", both, None),
        # An agent name the MCP caller chose before the places table.
        ("hermes", "Google Name D @ tasked.es", tasked, None),
        (None, "Google Name E @ placeless.es", placeless, None),
        ("overture", "Overture Name B @ both.es", both, overture_b),
        # The failed discovery of a city, which nothing writes any more.
        ("loop_orchestrator", "retry_exhausted", None, None),
    ]:
        await conn.execute(
            "INSERT INTO discovery_log (city_id, website_id, place_id, agent, search_query, status)"
            " VALUES ($1, $2, $3, $4, $5, 'found')",
            madrid,
            website,
            place,
            agent,
            query,
        )

    await conn.execute(MIGRATION_019.read_text(encoding="utf-8"))
    logs = await conn.fetch("SELECT agent, search_query FROM discovery_log ORDER BY 1")
    assert [tuple(r) for r in logs] == [("overture", "Overture Name B @ both.es")]
    # db-init applies every migration before the rebuild, which writes their columns.
    for sql in sorted(MIGRATIONS.glob("*.sql")):
        if sql.name > MIGRATION_019.name:
            await conn.execute(sql.read_text(encoding="utf-8"))
    await rebuild_websites(conn)

    assert await conn.fetchval("SELECT count(*) FROM places WHERE source = 'google'") == 0
    assert [
        r["source_id"] for r in await conn.fetch("SELECT source_id FROM places ORDER BY 1")
    ] == [
        "ovt-b",
        "ovt-c",
    ]
    labels = {r["id"]: r["label"] for r in await conn.fetch("SELECT id, label FROM websites")}
    assert labels == {
        both: "Overture Name B",
        overture_only: "Overture Name C",
        tasked: None,
        placeless: None,
    }
    assert google_only not in labels


async def test_google_is_no_place_source(db_at_018: asyncpg.Connection) -> None:
    conn = db_at_018
    await conn.execute(MIGRATION_019.read_text(encoding="utf-8"))

    with pytest.raises(asyncpg.CheckViolationError):
        await conn.execute(
            "INSERT INTO places (source, source_id, url_key) VALUES ('google', 'ChIJx', 'a.es')"
        )
    await conn.execute(
        "INSERT INTO places (source, source_id, url_key) VALUES ('osm', 'node/1', 'a.es')"
    )

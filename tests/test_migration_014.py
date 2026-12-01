"""Migration 014 keys websites and places by registrable domain and merges websites.

The test builds a private database at migration 013, stores websites and places
keyed host + path + query as before, applies 014 through the migration runner
and checks the keys, the merges and the deletion of excluded domains.
"""

from __future__ import annotations

import shutil
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import asyncpg
import pytest

from agency_audit.migrations import run_migrations
from agency_audit.urls import path_key

MIGRATIONS = Path(__file__).resolve().parents[1] / "src" / "agency_audit" / "migrations"
MIGRATION_014 = "014_website_key_registrable_domain.py"


def _with_db(dsn: str, name: str) -> str:
    return urlunparse(urlparse(dsn)._replace(path=f"/{name}"))


@pytest.fixture
async def db_at_013(postgres_dsn: str, tmp_path: Path) -> AsyncIterator[asyncpg.Connection]:
    """A private database with migrations up to 013 applied, and cities in ES and DE."""
    for migration in MIGRATIONS.iterdir():
        is_migration = migration.suffix in (".sql", ".py") and migration.name[:1].isdigit()
        if is_migration and migration.name < "014":
            shutil.copy(migration, tmp_path / migration.name)
    name = f"aa_test_m014_{uuid.uuid4().hex[:8]}"
    maint = await asyncpg.connect(dsn=postgres_dsn)
    await maint.execute(f'CREATE DATABASE "{name}"')
    conn = await asyncpg.connect(dsn=_with_db(postgres_dsn, name))
    try:
        await run_migrations(conn, tmp_path)
        await conn.execute(
            "INSERT INTO countries (iso, label, discovery_rank) "
            "VALUES ('ES', 'Spain', 1), ('DE', 'Germany', 2)"
        )
        await conn.execute(
            "INSERT INTO cities (country, label, slug, population) "
            "VALUES ('ES', 'Madrid', 'madrid', 3000000), ('ES', 'Getafe', 'getafe', 180000), "
            "('DE', 'Berlin', 'berlin', 3500000)"
        )
        yield conn
    finally:
        await conn.close()
        await maint.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await maint.close()


async def _city(conn: asyncpg.Connection, slug: str) -> int:
    city_id: int = await conn.fetchval("SELECT id FROM cities WHERE slug = $1", slug)
    return city_id


async def _website(
    conn: asyncpg.Connection,
    url: str,
    *,
    audited_days_ago: int | None = None,
    task: int | None = None,
) -> int:
    audited_at = (
        datetime.now(UTC) - timedelta(days=audited_days_ago)
        if audited_days_ago is not None
        else None
    )
    website_id: int = await conn.fetchval(
        "INSERT INTO websites (url, url_key, label, audit_status, last_audited_at, score, "
        "phorge_task_id, phorge_task_phid) VALUES ($1, $2, $1, $3, $4, $5, $6, $7) RETURNING id",
        url,
        path_key(url),
        "audited" if audited_at else "pending",
        audited_at,
        audited_days_ago or 0,
        task,
        f"PHID-TASK-{task}" if task else None,
    )
    return website_id


async def _place(conn: asyncpg.Connection, source_id: str, url: str, city: str) -> int:
    place_id: int = await conn.fetchval(
        "INSERT INTO places (source, source_id, url, url_key, name, city_id) "
        "VALUES ('overture', $1, $2, $3, $1, $4) RETURNING id",
        source_id,
        url,
        path_key(url),
        await _city(conn, city),
    )
    return place_id


async def _found(conn: asyncpg.Connection, website_id: int, place_id: int) -> None:
    await conn.execute(
        "INSERT INTO discovery_log (website_id, place_id, agent, status) "
        "VALUES ($1, $2, 'overture', 'found')",
        website_id,
        place_id,
    )


async def _migrate(conn: asyncpg.Connection) -> list[str]:
    return await run_migrations(conn, MIGRATIONS)


async def test_branch_websites_merge_into_their_registrable_domain(
    db_at_013: asyncpg.Connection,
) -> None:
    conn = db_at_013
    old = await _website(conn, "https://madrid68.tecnocasa.es/", audited_days_ago=40)
    recent = await _website(conn, "https://madrid12.tecnocasa.es/x", audited_days_ago=2)
    tasked = await _website(conn, "https://www.tecnocasa.es/", task=1450)
    for website_id, source_id, url, city in [
        (old, "tc-68", "https://madrid68.tecnocasa.es/", "madrid"),
        (recent, "tc-12", "https://madrid12.tecnocasa.es/x", "getafe"),
        (tasked, "tc-www", "https://www.tecnocasa.es/", "madrid"),
    ]:
        await _found(conn, website_id, await _place(conn, source_id, url, city))
    heylen = await _website(conn, "https://www.heylen.be/?utm_source=gmb", audited_days_ago=5)

    assert await _migrate(conn) == [MIGRATION_014]

    rows = await conn.fetch("SELECT * FROM websites WHERE url LIKE '%tecnocasa%'")
    assert len(rows) == 1
    kept = rows[0]
    # The most recently audited website stays, with its audit, and gets the task.
    assert kept["id"] == recent
    assert kept["url_key"] == "tecnocasa.es"
    # Its URL is the home page of the group's URL on the registrable domain itself.
    assert kept["url"] == "https://www.tecnocasa.es/"
    assert kept["audit_status"] == "audited"
    assert kept["score"] == 2
    assert (kept["phorge_task_id"], kept["phorge_task_phid"]) == (1450, "PHID-TASK-1450")
    assert (
        await conn.fetchval("SELECT count(*) FROM discovery_log WHERE website_id = $1", recent) == 3
    )
    # Places keep their branch URLs and point at the merged website.
    places = await conn.fetch(
        "SELECT url, url_key FROM places WHERE source_id LIKE 'tc-%' ORDER BY source_id"
    )
    assert [(p["url"], p["url_key"]) for p in places] == [
        ("https://madrid12.tecnocasa.es/x", "tecnocasa.es"),
        ("https://madrid68.tecnocasa.es/", "tecnocasa.es"),
        ("https://www.tecnocasa.es/", "tecnocasa.es"),
    ]
    cities = await conn.fetch(
        "SELECT c.slug FROM website_cities wc JOIN cities c ON c.id = wc.city_id "
        "WHERE wc.website_id = $1 ORDER BY c.slug",
        recent,
    )
    assert [c["slug"] for c in cities] == ["getafe", "madrid"]
    heylen_row = await conn.fetchrow("SELECT url, url_key FROM websites WHERE id = $1", heylen)
    assert tuple(heylen_row) == ("https://www.heylen.be/", "heylen.be")
    # The merged websites are archived with their audits.
    archived = await conn.fetch("SELECT * FROM removed_websites ORDER BY id")
    assert [(a["id"], a["merged_into"], a["reason"]) for a in archived] == [
        (old, recent, "merged"),
        (tasked, recent, "merged"),
    ]
    assert archived[0]["url"] == "https://madrid68.tecnocasa.es/"
    assert archived[0]["url_key"] == "madrid68.tecnocasa.es"
    assert (archived[0]["audit_status"], archived[0]["score"]) == ("audited", 40)
    assert archived[0]["last_audited_at"] is not None
    assert archived[0]["label"] == "https://madrid68.tecnocasa.es/"


async def test_split_by_country_domain_merges_per_country(db_at_013: asyncpg.Connection) -> None:
    conn = db_at_013
    madrid = await _website(conn, "https://www.engelvoelkers.com/madrid", audited_days_ago=3)
    shops = await _website(conn, "https://www.engelvoelkers.com/es/es/shops/madrid")
    await _place(conn, "ev-madrid-1", "https://www.engelvoelkers.com/madrid", "madrid")
    await _place(conn, "ev-madrid-2", "https://www.engelvoelkers.com/madrid", "getafe")
    # A Berlin place of the Madrid website: no DE website exists yet.
    await _place(conn, "ev-berlin", "https://www.engelvoelkers.com/madrid", "berlin")
    await _place(conn, "ev-shops", "https://www.engelvoelkers.com/es/es/shops/madrid", "madrid")

    await _migrate(conn)

    rows = await conn.fetch(
        "SELECT id, url, url_key FROM websites WHERE url LIKE '%engelvoelkers%' ORDER BY url_key"
    )
    assert [r["url_key"] for r in rows] == ["engelvoelkers.com|DE", "engelvoelkers.com|ES"]
    assert rows[1]["id"] == madrid
    assert rows[0]["url"] == "https://www.engelvoelkers.com/madrid"
    assert await conn.fetchval("SELECT count(*) FROM websites WHERE id = $1", shops) == 0
    keys = await conn.fetch("SELECT source_id, url_key FROM places ORDER BY source_id")
    assert {(k["source_id"], k["url_key"]) for k in keys} == {
        ("ev-berlin", "engelvoelkers.com|DE"),
        ("ev-madrid-1", "engelvoelkers.com|ES"),
        ("ev-madrid-2", "engelvoelkers.com|ES"),
        ("ev-shops", "engelvoelkers.com|ES"),
    }


async def test_excluded_domains_leave_websites_and_places(db_at_013: asyncpg.Connection) -> None:
    conn = db_at_013
    facebook = await _website(conn, "https://es-es.facebook.com/agency", audited_days_ago=1)
    place = await _place(conn, "fb", "https://es-es.facebook.com/agency", "madrid")
    await _found(conn, facebook, place)
    maps_a = await _website(conn, "https://maps.google.com/?cid=A")
    maps_b = await _website(conn, "https://maps.google.com/?cid=B")

    await _migrate(conn)

    assert await conn.fetchval("SELECT count(*) FROM websites WHERE id = $1", facebook) == 0
    archived = await conn.fetchrow("SELECT * FROM removed_websites")
    assert (archived["id"], archived["merged_into"], archived["reason"]) == (
        facebook,
        None,
        "excluded",
    )
    assert archived["score"] == 1
    assert await conn.fetchval("SELECT count(*) FROM places WHERE id = $1", place) == 0
    log = await conn.fetchrow("SELECT website_id, place_id FROM discovery_log")
    assert (log["website_id"], log["place_id"]) == (None, None)
    # Placeholder URLs of places without a website stay apart.
    keys = await conn.fetch(
        "SELECT url_key FROM websites WHERE id = ANY($1::int[]) ORDER BY id", [maps_a, maps_b]
    )
    assert [k["url_key"] for k in keys] == ["maps.google.com?cid=A", "maps.google.com?cid=B"]


async def test_two_phorge_tasks_on_merging_websites_stop_the_migration(
    db_at_013: asyncpg.Connection,
) -> None:
    conn = db_at_013
    await _website(conn, "https://madrid68.tecnocasa.es/", task=101)
    await _website(conn, "https://madrid12.tecnocasa.es/", task=102)
    await _website(conn, "https://www.instagram.com/agency/", task=103)
    await _website(conn, "https://www.redpiso.es/a", task=104)
    await _website(conn, "https://www.redpiso.es/b")

    with pytest.raises(RuntimeError) as raised:
        await _migrate(conn)

    message = str(raised.value)
    assert "tecnocasa.es:" in message
    assert "T101" in message and "T102" in message
    assert "excluded domain" in message and "T103" in message
    assert "redpiso.es" not in message
    # Nothing changed: the migration is not recorded and the keys are the old ones.
    assert not await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE version = $1)", MIGRATION_014
    )
    assert await conn.fetchval("SELECT count(*) FROM websites") == 5
    assert not await conn.fetchval("SELECT to_regclass('removed_websites') IS NOT NULL")
    assert (
        await conn.fetchval("SELECT url_key FROM websites WHERE url = 'https://www.redpiso.es/a'")
        == "redpiso.es/a"
    )


async def test_runner_applies_python_migrations(
    db_conn: asyncpg.Connection, tmp_path: Path
) -> None:
    (tmp_path / "__init__.py").write_text("raise AssertionError('not a migration')\n")
    (tmp_path / "helper.py").write_text("raise AssertionError('not a migration')\n")
    (tmp_path / "998_create.sql").write_text("CREATE TABLE m998 (value TEXT);")
    (tmp_path / "999_fill.py").write_text(
        "async def migrate(conn):\n    await conn.execute(\"INSERT INTO m998 VALUES ('py')\")\n"
    )

    assert await run_migrations(db_conn, tmp_path) == ["998_create.sql", "999_fill.py"]
    assert await db_conn.fetchval("SELECT value FROM m998") == "py"
    assert await run_migrations(db_conn, tmp_path) == []

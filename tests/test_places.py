"""Tests for agency_audit.places and the views over the places table."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import replace

import asyncpg
import pytest
from typer.testing import CliRunner

from agency_audit import urls
from agency_audit.cli import app
from agency_audit.places import (
    Place,
    RebuildResult,
    log_found,
    rebuild_websites,
    record_place,
    refresh_places,
)
from tests.db_helpers import insert_city


async def _city_id(conn: asyncpg.Connection, slug: str) -> int:
    city_id: int = await conn.fetchval(
        "SELECT id FROM cities WHERE country = 'BG' AND slug = $1", slug
    )
    return city_id


def _place(source_id: str, **fields: object) -> Place:
    values: dict[str, object] = {
        "source": "overture",
        "source_id": source_id,
        "url": "https://www.redpiso-test-example.com/oficina/madrid-retiro",
        "name": f"Agency {source_id}",
    }
    values.update(fields)
    return Place(**values)  # type: ignore[arg-type]


# --- record_place ----------------------------------------------------------------


async def test_record_place_creates_place_and_website(db_conn: asyncpg.Connection) -> None:
    sofia = await _city_id(db_conn, "sofia")
    place = _place(
        "ov-1",
        url="https://www.redpiso-test-example.com/oficina/madrid-retiro?utm_source=overture",
        address="Calle 1",
        phone="+34 1",
        lat=40.41,
        lng=-3.68,
        confidence=0.77,
        city_id=sofia,
        raw={"id": "ov-1", "categories": {"primary": "real_estate_agent"}},
    )

    recorded = await record_place(db_conn, place)

    assert recorded.website_created is True
    website = await db_conn.fetchrow(
        "SELECT url, url_key, label FROM websites WHERE id = $1", recorded.website_id
    )
    # The website URL is the home page of the branch page.
    assert website["url"] == "https://www.redpiso-test-example.com/"
    assert website["url_key"] == "redpiso-test-example.com"
    assert website["label"] == "Agency ov-1"
    row = await db_conn.fetchrow("SELECT * FROM places WHERE id = $1", recorded.place_id)
    assert row["source"] == "overture"
    assert row["url"] == place.url
    assert row["url_key"] == website["url_key"]
    assert (row["address"], row["phone"]) == ("Calle 1", "+34 1")
    assert (row["lat"], row["lng"], row["confidence"]) == (40.41, -3.68, 0.77)
    assert row["city_id"] == sofia
    assert json.loads(row["raw"]) == {"id": "ov-1", "categories": {"primary": "real_estate_agent"}}
    assert row["first_seen"] is not None
    assert row["last_seen"] is not None
    assert row["country"] == "BG"


async def test_record_place_again_updates_and_keeps_city(db_conn: asyncpg.Connection) -> None:
    sofia = await _city_id(db_conn, "sofia")
    plovdiv = await _city_id(db_conn, "plovdiv")
    first = await record_place(db_conn, _place("ov-2", city_id=sofia, phone="+34 1"))
    await db_conn.execute(
        "UPDATE places SET last_seen = now() - interval '1 day' WHERE id = $1", first.place_id
    )

    again = await record_place(db_conn, _place("ov-2", name="Renamed", city_id=plovdiv, phone=None))

    assert again.place_id == first.place_id
    assert again.website_id == first.website_id
    assert again.website_created is False
    row = await db_conn.fetchrow(
        "SELECT name, phone, city_id, last_seen > now() - interval '1 hour' AS seen_again"
        " FROM places WHERE id = $1",
        first.place_id,
    )
    assert row["name"] == "Renamed"
    assert row["phone"] is None
    assert row["city_id"] == sofia
    assert row["seen_again"] is True


async def test_record_place_rejects_unknown_source(db_conn: asyncpg.Connection) -> None:
    with pytest.raises(ValueError, match="unknown place source"):
        await record_place(db_conn, _place("x", source="google_maps"))
    with pytest.raises(ValueError, match="empty"):
        await record_place(db_conn, _place(""))
    with pytest.raises(ValueError, match="without a URL"):
        await record_place(db_conn, _place("no-url", url=None))
    assert await db_conn.fetchval("SELECT count(*) FROM places") == 0


async def test_branches_of_a_chain_are_places_of_one_website(db_conn: asyncpg.Connection) -> None:
    sofia = await _city_id(db_conn, "sofia")
    plovdiv = await _city_id(db_conn, "plovdiv")
    first = await record_place(
        db_conn, _place("tc-68", url="https://madrid68.tecnocasa.es/", city_id=sofia)
    )
    second = await record_place(
        db_conn, _place("tc-12", url="https://madrid12.tecnocasa.es/oficina", city_id=plovdiv)
    )

    assert first is not None and second is not None
    assert second.website_id == first.website_id
    assert second.website_created is False
    rows = await db_conn.fetch("SELECT url, url_key FROM places ORDER BY id")
    assert [tuple(r) for r in rows] == [
        ("https://madrid68.tecnocasa.es/", "tecnocasa.es"),
        ("https://madrid12.tecnocasa.es/oficina", "tecnocasa.es"),
    ]


async def test_website_url_moves_from_a_branch_subdomain_to_the_home_host(
    db_conn: asyncpg.Connection,
) -> None:
    sofia = await _city_id(db_conn, "sofia")
    first = await record_place(
        db_conn, _place("tc-68", url="https://madrid68.tecnocasa.es/x", city_id=sofia)
    )
    assert first is not None
    url = "SELECT url FROM websites WHERE id = $1"
    assert await db_conn.fetchval(url, first.website_id) == "https://madrid68.tecnocasa.es/"

    await record_place(
        db_conn, _place("tc-www", url="http://www.tecnocasa.es/a?b=1", city_id=sofia)
    )
    assert await db_conn.fetchval(url, first.website_id) == "http://www.tecnocasa.es/"

    # A branch subdomain found later leaves the home host in place.
    await record_place(
        db_conn, _place("tc-12", url="https://madrid12.tecnocasa.es/", city_id=sofia)
    )
    assert await db_conn.fetchval(url, first.website_id) == "http://www.tecnocasa.es/"


async def test_website_url_moves_to_the_home_page_of_a_schemeless_home_host_place(
    db_conn: asyncpg.Connection,
) -> None:
    sofia = await _city_id(db_conn, "sofia")
    first = await record_place(
        db_conn, _place("tc-68", url="https://madrid68.tecnocasa.es/", city_id=sofia)
    )
    assert first is not None

    second = await record_place(db_conn, _place("tc-mad", url="tecnocasa.es/madrid", city_id=sofia))

    assert second is not None and second.website_id == first.website_id
    url = "SELECT url FROM websites WHERE id = $1"
    assert await db_conn.fetchval(url, first.website_id) == "tecnocasa.es/"
    place_url = "SELECT url FROM places WHERE source_id = 'tc-mad'"
    assert await db_conn.fetchval(place_url) == "tecnocasa.es/madrid"


async def test_split_by_country_place_is_keyed_by_the_country_of_its_city(
    db_conn: asyncpg.Connection,
) -> None:
    sofia = await _city_id(db_conn, "sofia")
    madrid = await insert_city(db_conn, "madrid-test", 3000000, country="ES", label="Madrid")
    url = "https://www.engelvoelkers.com/es/madrid"

    in_bg = await record_place(db_conn, _place("ev-1", url=url, city_id=sofia))
    in_es = await record_place(db_conn, _place("ev-2", url=url, city_id=madrid))
    # Seen again from Madrid, the place stays in Sofia and so in BG.
    again = await record_place(db_conn, _place("ev-1", url=url, city_id=madrid))
    no_city = await record_place(db_conn, _place("ev-3", url=url))

    assert in_bg is not None and in_es is not None and again is not None and no_city is not None
    keys = {r["id"]: r["url_key"] for r in await db_conn.fetch("SELECT id, url_key FROM websites")}
    assert keys[in_bg.website_id] == "engelvoelkers.com|BG"
    assert keys[in_es.website_id] == "engelvoelkers.com|ES"
    assert again.website_id == in_bg.website_id
    assert keys[no_city.website_id] == "engelvoelkers.com"


async def test_record_place_leaves_out_excluded_domains(db_conn: asyncpg.Connection) -> None:
    sofia = await _city_id(db_conn, "sofia")
    for source_id, url in [
        ("fb", "https://es-es.facebook.com/agency"),
        ("idealista", "https://www.idealista.com/pro/agency/"),
    ]:
        assert await record_place(db_conn, _place(source_id, url=url, city_id=sofia)) is None
    assert await db_conn.fetchval("SELECT count(*) FROM places") == 0
    assert await db_conn.fetchval("SELECT count(*) FROM websites") == 0


# --- rebuild_websites ------------------------------------------------------------


async def _stored(
    conn: asyncpg.Connection,
    source_id: str,
    url: str,
    url_key: str,
    city_id: int | None,
    task: int | None = None,
) -> int:
    """A place and its website as stored under other identity rules, the website audited.

    Returns the id of the website; *task* is its Phorge task.
    """
    await conn.execute(
        "INSERT INTO places (source, source_id, url, url_key, name, city_id)"
        " VALUES ('overture', $1, $2, $3, $1, $4)",
        source_id,
        url,
        url_key,
        city_id,
    )
    await conn.execute(
        "INSERT INTO websites (url, url_key, label, score, audit_status, last_audited_at,"
        " phorge_task_id, phorge_task_phid)"
        " VALUES ($1, $2, $3, 80, 'audited', now(), $4::int, 'PHID-TASK-' || $4::int)"
        " ON CONFLICT (url_key) DO NOTHING",
        url,
        url_key,
        source_id,
        task,
    )
    website_id: int = await conn.fetchval("SELECT id FROM websites WHERE url_key = $1", url_key)
    return website_id


async def _websites(conn: asyncpg.Connection) -> list[tuple[object, ...]]:
    rows = await conn.fetch(
        "SELECT id, url, url_key, audit_status, phorge_task_id FROM websites ORDER BY url_key"
    )
    return [tuple(r) for r in rows]


def _with_rules(monkeypatch: pytest.MonkeyPatch, **lists: frozenset[str]) -> None:
    rules = replace(urls.identity_rules(), **lists)
    monkeypatch.setattr(urls, "identity_rules", lambda: rules)


async def test_rebuild_websites_replaces_the_websites_whose_key_changed(
    db_conn: asyncpg.Connection,
) -> None:
    sofia = await _city_id(db_conn, "sofia")
    await _stored(
        db_conn, "tc-68", "https://madrid68.tecnocasa.es/", "madrid68.tecnocasa.es", sofia
    )
    await _stored(
        db_conn, "tc-12", "https://madrid12.tecnocasa.es/x", "madrid12.tecnocasa.es/x", sofia
    )
    await _stored(db_conn, "heylen", "https://heylen-example.be/", "heylen-example.be", sofia)
    heylen = await db_conn.fetchval("SELECT id FROM websites WHERE url_key = 'heylen-example.be'")

    result = await rebuild_websites(db_conn)

    assert result == RebuildResult(
        places_rekeyed=2, places_deleted=0, websites_moved=0, websites_deleted=2, websites_created=1
    )
    places = await db_conn.fetch("SELECT url_key FROM places ORDER BY id")
    assert [p["url_key"] for p in places] == ["tecnocasa.es", "tecnocasa.es", "heylen-example.be"]
    websites = await db_conn.fetch(
        "SELECT id, url, url_key, label, audit_status FROM websites ORDER BY url_key"
    )
    assert [tuple(w) for w in websites] == [
        (heylen, "https://heylen-example.be/", "heylen-example.be", "heylen", "audited"),
        (websites[1]["id"], "https://madrid68.tecnocasa.es/", "tecnocasa.es", "tc-68", "pending"),
    ]


async def test_rebuild_websites_takes_the_url_of_a_place_on_the_home_host(
    db_conn: asyncpg.Connection,
) -> None:
    sofia = await _city_id(db_conn, "sofia")
    await _stored(
        db_conn, "tc-68", "https://madrid68.tecnocasa.es/", "madrid68.tecnocasa.es", sofia
    )
    await _stored(db_conn, "tc-www", "http://www.tecnocasa.es/a?b=1", "tecnocasa.es/a?b=1", sofia)

    await rebuild_websites(db_conn)

    assert await db_conn.fetchval("SELECT url FROM websites") == "http://www.tecnocasa.es/"


async def test_rebuild_websites_follows_a_new_split_by_country_domain(
    db_conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    sofia = await _city_id(db_conn, "sofia")
    madrid = await insert_city(db_conn, "madrid-test", 3000000, country="ES", label="Madrid")
    url = "https://www.sothebys-test.com/"
    await record_place(db_conn, _place("s-bg", url=url, city_id=sofia))
    await record_place(db_conn, _place("s-es", url=url, city_id=madrid))
    _with_rules(monkeypatch, split_by_country=frozenset({"sothebys-test.com"}))

    result = await rebuild_websites(db_conn)

    assert (result.places_rekeyed, result.websites_deleted, result.websites_created) == (2, 1, 2)
    keys = await db_conn.fetch("SELECT url_key FROM websites ORDER BY url_key")
    assert [k["url_key"] for k in keys] == ["sothebys-test.com|BG", "sothebys-test.com|ES"]


async def test_rebuild_websites_deletes_a_newly_excluded_domain(
    db_conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    sofia = await _city_id(db_conn, "sofia")
    await record_place(db_conn, _place("portal", url="https://portal-test.es/x", city_id=sofia))
    await record_place(db_conn, _place("agency", url="https://agency-test.es/", city_id=sofia))
    _with_rules(monkeypatch, excluded_domains=frozenset({"portal-test.es"}))

    result = await rebuild_websites(db_conn)

    assert (result.places_deleted, result.websites_deleted) == (1, 1)
    assert [r["url_key"] for r in await db_conn.fetch("SELECT url_key FROM places")] == [
        "agency-test.es"
    ]
    assert await db_conn.fetchval("SELECT url_key FROM websites") == "agency-test.es"


async def test_rebuild_websites_with_unchanged_rules_changes_nothing(
    db_conn: asyncpg.Connection,
) -> None:
    sofia = await _city_id(db_conn, "sofia")
    await record_place(
        db_conn, _place("tc-68", url="https://madrid68.tecnocasa.es/", city_id=sofia)
    )
    await record_place(db_conn, _place("other", url="https://agency-test.es/", city_id=sofia))
    before = await db_conn.fetch("SELECT * FROM websites ORDER BY id")

    result = await rebuild_websites(db_conn)

    assert result == RebuildResult(0, 0, 0, 0, 0)
    assert await db_conn.fetch("SELECT * FROM websites ORDER BY id") == before


async def test_rebuild_websites_keeps_the_row_of_a_website_with_a_phorge_task(
    db_conn: asyncpg.Connection,
) -> None:
    sofia = await _city_id(db_conn, "sofia")
    linked = await _stored(
        db_conn, "tc-68", "https://madrid68.tecnocasa.es/x", "madrid68.tecnocasa.es/x", sofia, 7
    )
    await _stored(
        db_conn, "tc-12", "https://madrid12.tecnocasa.es/", "madrid12.tecnocasa.es", sofia
    )
    # A website without a task already on the new key gives way.
    await _stored(db_conn, "tc-www", "https://www.tecnocasa.es/", "tecnocasa.es", sofia)

    result = await rebuild_websites(db_conn)

    assert (result.websites_moved, result.websites_deleted, result.websites_created) == (1, 1, 0)
    assert await _websites(db_conn) == [
        (linked, "https://www.tecnocasa.es/", "tecnocasa.es", "pending", 7)
    ]


async def test_rebuild_websites_moves_a_website_with_a_task_to_the_key_of_most_places(
    db_conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    sofia = await _city_id(db_conn, "sofia")
    plovdiv = await _city_id(db_conn, "plovdiv")
    madrid = await insert_city(db_conn, "madrid-test", 3000000, country="ES", label="Madrid")
    url = "https://www.sothebys-test.com/"
    for source_id, city in [("s-bg1", sofia), ("s-bg2", plovdiv), ("s-es", madrid)]:
        await record_place(db_conn, _place(source_id, url=url, city_id=city))
    linked = await db_conn.fetchval("SELECT id FROM websites")
    await db_conn.execute("UPDATE websites SET phorge_task_id = 7 WHERE id = $1", linked)
    _with_rules(monkeypatch, split_by_country=frozenset({"sothebys-test.com"}))

    await rebuild_websites(db_conn)

    websites = await _websites(db_conn)
    assert websites[0] == (linked, url, "sothebys-test.com|BG", "pending", 7)
    assert websites[1][2:] == ("sothebys-test.com|ES", "pending", None)


async def test_rebuild_websites_keeps_a_duplicate_phorge_task_website_with_a_warning(
    db_conn: asyncpg.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    """A website with a task whose new key another website with a task holds keeps its key."""
    sofia = await _city_id(db_conn, "sofia")
    unchanged = await _stored(
        db_conn, "tc-www", "https://www.tecnocasa.es/", "tecnocasa.es", sofia, 9
    )
    loser = await _stored(
        db_conn, "tc-68", "https://madrid68.tecnocasa.es/", "madrid68.tecnocasa.es", sofia, 3
    )
    first = await _stored(db_conn, "rp-1", "https://www.redpiso.es/a", "redpiso.es/a", sofia, 4)
    second = await _stored(db_conn, "rp-2", "https://www.redpiso.es/b", "redpiso.es/b", sofia, 5)

    result = await rebuild_websites(db_conn)

    assert (result.websites_moved, result.websites_deleted) == (1, 0)
    assert await _websites(db_conn) == [
        (loser, "https://madrid68.tecnocasa.es/", "madrid68.tecnocasa.es", "audited", 3),
        (first, "https://www.redpiso.es/", "redpiso.es", "pending", 4),
        (second, "https://www.redpiso.es/b", "redpiso.es/b", "audited", 5),
        (unchanged, "https://www.tecnocasa.es/", "tecnocasa.es", "audited", 9),
    ]
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any("T3 becomes tecnocasa.es" in w and "keeps its key" in w for w in warnings)
    assert any("T5 becomes redpiso.es" in w for w in warnings)


async def test_rebuild_websites_keeps_a_phorge_task_website_that_loses_its_places(
    db_conn: asyncpg.Connection,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sofia = await _city_id(db_conn, "sofia")
    linked = await _stored(db_conn, "portal", "https://portal-test.es/", "portal-test.es", sofia, 7)
    await _stored(db_conn, "other", "https://other-test.es/", "other-test.es", sofia)
    _with_rules(monkeypatch, excluded_domains=frozenset({"portal-test.es", "other-test.es"}))

    with caplog.at_level(logging.INFO, logger="agency_audit.places"):
        result = await rebuild_websites(db_conn)

    assert result.websites_deleted == 1
    assert await _websites(db_conn) == [
        (linked, "https://portal-test.es/", "portal-test.es", "audited", 7)
    ]
    assert any("T7 is found by no source" in r.getMessage() for r in caplog.records)


async def test_db_init_rebuilds_the_websites(fresh_db: asyncpg.Connection) -> None:
    sofia = await _city_id(fresh_db, "sofia")
    await _stored(
        fresh_db, "tc-68", "https://madrid68.tecnocasa.es/", "madrid68.tecnocasa.es", sofia
    )

    result = await asyncio.to_thread(CliRunner().invoke, app, ["db-init"])

    assert result.exit_code == 0, result.output
    assert await fresh_db.fetchval("SELECT url_key FROM websites") == "tecnocasa.es"


async def test_log_found_records_place_and_source(db_conn: asyncpg.Connection) -> None:
    sofia = await _city_id(db_conn, "sofia")
    place = _place("ov-3", source="osm", city_id=sofia)
    recorded = await record_place(db_conn, place)
    assert recorded is not None

    await log_found(db_conn, place, recorded, "Agency ov-3 @ url")

    row = await db_conn.fetchrow(
        "SELECT city_id, website_id, place_id, agent, search_query, status FROM discovery_log"
    )
    assert tuple(row) == (
        sofia,
        recorded.website_id,
        recorded.place_id,
        "osm",
        "Agency ov-3 @ url",
        "found",
    )


# --- website_cities --------------------------------------------------------------


async def test_website_cities_are_the_cities_of_its_places(
    db_conn: asyncpg.Connection,
) -> None:
    sofia = await _city_id(db_conn, "sofia")
    plovdiv = await _city_id(db_conn, "plovdiv")
    varna = await _city_id(db_conn, "varna")
    a = await record_place(db_conn, _place("a", city_id=sofia))
    await record_place(db_conn, _place("b", city_id=sofia))
    await record_place(db_conn, _place("c", city_id=plovdiv))
    await record_place(db_conn, _place("no-city"))
    await record_place(db_conn, _place("elsewhere", url="https://other-test.es/", city_id=varna))

    rows = await db_conn.fetch(
        "SELECT city_id FROM website_cities WHERE website_id = $1 ORDER BY city_id",
        a.website_id,
    )

    assert [r["city_id"] for r in rows] == sorted([sofia, plovdiv])


# --- website_place ---------------------------------------------------------------


async def _shown(conn: asyncpg.Connection, website_id: int) -> str | None:
    name: str | None = await conn.fetchval(
        "SELECT name FROM website_place WHERE website_id = $1", website_id
    )
    return name


async def test_website_is_shown_with_its_most_confident_place(
    db_conn: asyncpg.Connection,
) -> None:
    low = await record_place(db_conn, _place("low", confidence=0.4, phone="+34 low"))
    await record_place(db_conn, _place("none"))
    await record_place(db_conn, _place("high", confidence=0.9, phone="+34 high"))

    row = await db_conn.fetchrow(
        "SELECT name, phone, source, source_id FROM website_place WHERE website_id = $1",
        low.website_id,
    )

    assert tuple(row) == ("Agency high", "+34 high", "overture", "high")


async def test_website_is_shown_with_osm_place_last(db_conn: asyncpg.Connection) -> None:
    osm = await record_place(db_conn, _place("osm", source="osm", confidence=1.0))
    assert await _shown(db_conn, osm.website_id) == "Agency osm"

    await record_place(db_conn, _place("overture", confidence=0.1))

    assert await _shown(db_conn, osm.website_id) == "Agency overture"


# --- refresh_places --------------------------------------------------------------

SOFIA = (23.3219, 42.6977)
"""The centre of the area of Sofia in the test cities."""


def _found(source_id: str, url: str | None = None, **fields: object) -> Place:
    """A place a refresh of BG found, in Sofia."""
    values: dict[str, object] = {
        "url": url if url is not None else f"https://{source_id}-test.bg/",
        "lng": SOFIA[0],
        "lat": SOFIA[1],
        "country": "BG",
    }
    values.update(fields)
    return _place(source_id, **values)


async def _place_rows(conn: asyncpg.Connection) -> dict[str, asyncpg.Record]:
    rows = await conn.fetch("SELECT * FROM places ORDER BY source_id")
    return {r["source_id"]: r for r in rows}


async def test_refresh_places_upserts_the_places_found(db_conn: asyncpg.Connection) -> None:
    sofia = await _city_id(db_conn, "sofia")

    refresh = await refresh_places(
        db_conn,
        "overture",
        "bg",
        [_found("a", phone="+359 1", confidence=0.7, raw={"release": "r1"}), _found("b")],
    )

    assert (refresh.created, refresh.updated, refresh.deleted) == (2, 0, 0)
    assert refresh.websites.websites_created == 2
    places = await _place_rows(db_conn)
    assert places["a"]["url_key"] == "a-test.bg"
    assert (places["a"]["city_id"], places["a"]["country"]) == (sofia, "BG")
    assert (places["a"]["phone"], places["a"]["confidence"]) == ("+359 1", 0.7)
    assert json.loads(places["a"]["raw"]) == {"release": "r1"}
    websites = await db_conn.fetch("SELECT url, url_key, label FROM websites ORDER BY url_key")
    assert [tuple(w) for w in websites] == [
        ("https://a-test.bg/", "a-test.bg", "Agency a"),
        ("https://b-test.bg/", "b-test.bg", "Agency b"),
    ]


async def test_refresh_places_deletes_the_places_not_seen(db_conn: asyncpg.Connection) -> None:
    """The places of the source and country the refresh did not find go, with their websites."""
    await refresh_places(db_conn, "overture", "BG", [_found("kept"), _found("gone")])
    await db_conn.execute(
        "UPDATE places SET first_seen = now() - interval '30 days',"
        " last_seen = now() - interval '30 days'"
    )
    await db_conn.execute(
        "UPDATE websites SET audit_status = 'audited', score = 70, audit_data = '{}'::jsonb"
    )

    refresh = await refresh_places(db_conn, "overture", "BG", [_found("kept", name="Renamed")])

    assert (refresh.created, refresh.updated, refresh.deleted) == (0, 1, 1)
    assert refresh.websites.websites_deleted == 1
    places = await _place_rows(db_conn)
    assert list(places) == ["kept"]
    assert places["kept"]["name"] == "Renamed"
    assert places["kept"]["last_seen"] > places["kept"]["first_seen"]
    assert [r["url_key"] for r in await db_conn.fetch("SELECT url_key FROM websites")] == [
        "kept-test.bg"
    ]


async def test_refresh_places_leaves_other_sources_and_countries(
    db_conn: asyncpg.Connection,
) -> None:
    await insert_city(db_conn, "madrid-test", 3000000, country="ES", lng=-3.7, lat=40.4)
    await refresh_places(db_conn, "overture", "BG", [_found("bg")])
    await refresh_places(
        db_conn, "overture", "ES", [_found("es", lng=-3.7, lat=40.4, country="ES")]
    )
    await refresh_places(db_conn, "osm", "BG", [_found("osm-bg", source="osm")])

    refresh = await refresh_places(db_conn, "overture", "BG", [_found("bg-new")])

    assert refresh.deleted == 1
    assert list(await _place_rows(db_conn)) == ["bg-new", "es", "osm-bg"]


async def test_a_place_that_returns_is_a_new_row(db_conn: asyncpg.Connection) -> None:
    await refresh_places(db_conn, "overture", "BG", [_found("back"), _found("other")])
    first = (await _place_rows(db_conn))["back"]
    await refresh_places(db_conn, "overture", "BG", [_found("other")])

    refresh = await refresh_places(db_conn, "overture", "BG", [_found("back"), _found("other")])

    assert (refresh.created, refresh.updated) == (1, 1)
    again = (await _place_rows(db_conn))["back"]
    assert again["id"] != first["id"]
    assert again["first_seen"] >= first["last_seen"]


async def test_refresh_places_keeps_a_website_with_a_phorge_task_without_places(
    db_conn: asyncpg.Connection,
) -> None:
    await refresh_places(db_conn, "overture", "BG", [_found("linked"), _found("other")])
    linked = await db_conn.fetchval(
        "UPDATE websites SET phorge_task_id = 42, audit_status = 'audited'"
        " WHERE url_key = 'linked-test.bg' RETURNING id"
    )

    refresh = await refresh_places(db_conn, "overture", "BG", [_found("other")])

    assert refresh.deleted == 1
    assert refresh.websites.websites_deleted == 0
    assert not await db_conn.fetchval("SELECT count(*) FROM places WHERE source_id = 'linked'")
    website = await db_conn.fetchrow("SELECT * FROM websites WHERE id = $1", linked)
    assert (website["url_key"], website["phorge_task_id"]) == ("linked-test.bg", 42)
    assert website["audit_status"] == "audited"

    # Found again, the place belongs to the same website.
    await refresh_places(db_conn, "overture", "BG", [_found("linked"), _found("other")])
    assert (
        await db_conn.fetchval(
            "SELECT w.id FROM websites w JOIN places p ON p.url_key = w.url_key"
            " WHERE p.source_id = 'linked'"
        )
        == linked
    )


async def test_refresh_places_stores_a_place_without_a_website(
    db_conn: asyncpg.Connection,
) -> None:
    refresh = await refresh_places(db_conn, "overture", "BG", [_place("no-url", url=None)])

    assert refresh.created == 1
    place = (await _place_rows(db_conn))["no-url"]
    assert (place["url"], place["url_key"], place["country"]) == (None, None, "BG")
    assert place["city_id"] is None
    assert await db_conn.fetchval("SELECT count(*) FROM websites") == 0


async def test_refresh_places_leaves_out_excluded_domains(db_conn: asyncpg.Connection) -> None:
    await refresh_places(
        db_conn,
        "overture",
        "BG",
        [_found("portal", url="https://www.facebook.com/agency"), _found("own")],
    )

    assert list(await _place_rows(db_conn)) == ["own"]


async def test_refresh_places_gives_places_the_city_that_contains_them(
    db_conn: asyncpg.Connection,
) -> None:
    sofia = await _city_id(db_conn, "sofia")
    await refresh_places(db_conn, "overture", "BG", [_found("first", city_id=None)])
    await db_conn.execute("UPDATE places SET city_id = NULL")

    await refresh_places(
        db_conn, "overture", "BG", [_found("first"), _found("rural", lng=24.0, lat=42.0)]
    )

    places = await _place_rows(db_conn)
    assert places["first"]["city_id"] == sofia
    assert places["rural"]["city_id"] is None


async def test_refresh_places_split_by_country_key_is_that_of_the_country(
    db_conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _with_rules(monkeypatch, split_by_country=frozenset({"sothebys-test.com"}))

    await refresh_places(
        db_conn, "overture", "BG", [_found("s", url="https://www.sothebys-test.com/", lng=24.0)]
    )

    assert (await _place_rows(db_conn))["s"]["url_key"] == "sothebys-test.com|BG"
    assert await rebuild_websites(db_conn) == RebuildResult(0, 0, 0, 0, 0)


async def test_refresh_places_without_places_changes_nothing(
    db_conn: asyncpg.Connection,
) -> None:
    await refresh_places(db_conn, "overture", "BG", [_found("a")])

    with pytest.raises(ValueError, match="no overture places found in BG"):
        await refresh_places(db_conn, "overture", "BG", [])
    with pytest.raises(ValueError, match="unknown place source"):
        await refresh_places(db_conn, "google_maps", "BG", [_found("b")])

    assert list(await _place_rows(db_conn)) == ["a"]
    assert await db_conn.fetchval("SELECT count(*) FROM websites") == 1

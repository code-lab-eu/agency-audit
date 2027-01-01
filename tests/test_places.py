"""Tests for agency_audit.places and the views over the places table."""

from __future__ import annotations

import asyncio
import json
import logging

import asyncpg
import pytest
from typer.testing import CliRunner

from agency_audit.cli import app
from agency_audit.config import settings
from agency_audit.loop.audits import store_audit_result
from agency_audit.places import (
    Place,
    RebuildResult,
    ScraperPlannedError,
    add_identity_override,
    link_phorge_task,
    rebuild_websites,
    record_place,
    refresh_places,
    remove_identity_override,
)
from agency_audit.reviews import NO_REVIEW, ReviewResult, latest_review, reject_website
from tests.db_helpers import insert_city, square_wkb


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
    # Google Maps content may not be stored.
    with pytest.raises(ValueError, match="unknown place source: 'google'"):
        await record_place(db_conn, _place("x", source="google"))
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


async def test_record_place_follows_the_stored_overrides(db_conn: asyncpg.Connection) -> None:
    sofia = await _city_id(db_conn, "sofia")
    await _override(db_conn, "excluded_domains", "portal-test.es")
    await _override(db_conn, "split_by_subdomain", "platform-test.es")
    await _override(db_conn, "split_by_country", "group-test.com")

    assert (
        await record_place(db_conn, _place("p", url="https://portal-test.es/", city_id=sofia))
        is None
    )
    await record_place(db_conn, _place("a", url="https://a.platform-test.es/x", city_id=sofia))
    await record_place(db_conn, _place("g", url="https://www.group-test.com/bg", city_id=sofia))

    websites = await db_conn.fetch("SELECT url, url_key FROM websites ORDER BY url_key")
    assert [tuple(w) for w in websites] == [
        ("https://a.platform-test.es/", "a.platform-test.es"),
        ("https://www.group-test.com/bg", "group-test.com|BG"),
    ]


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


async def _override(conn: asyncpg.Connection, rule: str, domain: str) -> None:
    """Store an identity override without rebuilding the websites."""
    await conn.execute(
        "INSERT INTO website_identity_overrides (rule, domain) VALUES ($1, $2)", rule, domain
    )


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
    db_conn: asyncpg.Connection,
) -> None:
    sofia = await _city_id(db_conn, "sofia")
    madrid = await insert_city(db_conn, "madrid-test", 3000000, country="ES", label="Madrid")
    url = "https://www.sothebys-test.com/"
    await record_place(db_conn, _place("s-bg", url=url, city_id=sofia))
    await record_place(db_conn, _place("s-es", url=url, city_id=madrid))
    await _override(db_conn, "split_by_country", "sothebys-test.com")

    result = await rebuild_websites(db_conn)

    assert (result.places_rekeyed, result.websites_deleted, result.websites_created) == (2, 1, 2)
    keys = await db_conn.fetch("SELECT url_key FROM websites ORDER BY url_key")
    assert [k["url_key"] for k in keys] == ["sothebys-test.com|BG", "sothebys-test.com|ES"]


async def test_rebuild_websites_deletes_a_newly_excluded_domain(
    db_conn: asyncpg.Connection,
) -> None:
    sofia = await _city_id(db_conn, "sofia")
    await record_place(db_conn, _place("portal", url="https://portal-test.es/x", city_id=sofia))
    await record_place(db_conn, _place("agency", url="https://agency-test.es/", city_id=sofia))
    await _override(db_conn, "excluded_domains", "portal-test.es")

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
    # Its re-audits failed 3 times in a row (agency_audit.loop.audits).
    await db_conn.execute(
        "UPDATE websites SET audit_status = 'failed', last_audited_at = now(),"
        " audit_attempts = 3, audit_last_error = 'timeout', audit_failed_at = now()"
        " WHERE id = $1",
        linked,
    )

    result = await rebuild_websites(db_conn)

    assert (result.websites_moved, result.websites_deleted, result.websites_created) == (1, 1, 0)
    assert await _websites(db_conn) == [
        (linked, "https://www.tecnocasa.es/", "tecnocasa.es", "pending", 7)
    ]
    # Queued for the audit of its new URL, it has no previous audit and no
    # failed one: a stale claim of that audit returns it to pending
    # (agency_audit.claims), and claim_websites takes it again.
    row = await db_conn.fetchrow(
        "SELECT last_audited_at, audit_attempts, audit_last_error, audit_failed_at"
        " FROM websites WHERE id = $1",
        linked,
    )
    assert tuple(row) == (None, 0, None, None)


async def test_rebuild_websites_keys_an_internationalized_domain_by_its_ascii_form(
    db_conn: asyncpg.Connection,
) -> None:
    """Places keyed by the Unicode form of a host, before the keys became ASCII, are rekeyed
    and join the website of the ASCII form; the website with a task keeps its row."""
    sofia = await _city_id(db_conn, "sofia")
    linked = await _stored(db_conn, "unicode", "https://bücher.de/x", "bücher.de", sofia, 7)
    await _stored(db_conn, "ascii", "https://www.xn--bcher-kva.de/", "xn--bcher-kva.de", sofia)
    await _stored(db_conn, "promo", "http://promoqueespaña.com/", "promoqueespaña.com", sofia)

    result = await rebuild_websites(db_conn)

    assert result.places_rekeyed == 2
    rows = await db_conn.fetch("SELECT id, url_key, phorge_task_id FROM websites ORDER BY url_key")
    assert [r["url_key"] for r in rows] == ["xn--bcher-kva.de", "xn--promoqueespaa-tkb.com"]
    assert (rows[0]["id"], rows[0]["phorge_task_id"]) == (linked, 7)
    keys = await db_conn.fetch("SELECT url_key FROM places ORDER BY source_id")
    assert [k["url_key"] for k in keys] == [
        "xn--bcher-kva.de",
        "xn--promoqueespaa-tkb.com",
        "xn--bcher-kva.de",
    ]


async def test_rebuild_websites_moves_a_website_with_a_task_to_the_key_of_most_places(
    db_conn: asyncpg.Connection,
) -> None:
    sofia = await _city_id(db_conn, "sofia")
    plovdiv = await _city_id(db_conn, "plovdiv")
    madrid = await insert_city(db_conn, "madrid-test", 3000000, country="ES", label="Madrid")
    url = "https://www.sothebys-test.com/"
    for source_id, city in [("s-bg1", sofia), ("s-bg2", plovdiv), ("s-es", madrid)]:
        await record_place(db_conn, _place(source_id, url=url, city_id=city))
    linked = await db_conn.fetchval("SELECT id FROM websites")
    await db_conn.execute("UPDATE websites SET phorge_task_id = 7 WHERE id = $1", linked)
    await _override(db_conn, "split_by_country", "sothebys-test.com")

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


async def test_a_duplicate_phorge_task_website_whose_key_another_website_takes_gets_its_id(
    db_conn: asyncpg.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    """The warning names the key it had and the ``#<id>`` key it gets, not a key it keeps."""
    sofia = await _city_id(db_conn, "sofia")
    await _override(db_conn, "split_by_subdomain", "tecnocasa-test.es")
    holder = await _stored(
        db_conn, "tc-www", "https://www.tecnocasa-test.es/", "tecnocasa-test.es", sofia, 4
    )
    loser = await _stored(
        db_conn,
        "tc-a",
        "https://www.tecnocasa-test.es/a",
        "madrid68.tecnocasa-test.es",
        sofia,
        5,
    )
    # A rejected website without places on a key of older rules, whose URL now
    # has the key of the loser.
    rejected = await db_conn.fetchval(
        "INSERT INTO websites (url, url_key, label)"
        " VALUES ('https://madrid68.tecnocasa-test.es/', 'madrid68.tecnocasa-test.es/old',"
        " 'tc-68') RETURNING id"
    )
    await _review(db_conn, rejected, "2026-12-01")

    result = await rebuild_websites(db_conn)

    assert (result.websites_moved, result.websites_deleted) == (2, 0)
    assert await _keys(db_conn) == {
        holder: "tecnocasa-test.es",
        loser: f"tecnocasa-test.es#{loser}",
        rejected: "madrid68.tecnocasa-test.es",
    }
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert warnings == [
        f"Website {loser} (https://www.tecnocasa-test.es/a) of Phorge task T5 becomes"
        f" tecnocasa-test.es, which has another Phorge task; website {rejected} takes its key"
        f" madrid68.tecnocasa-test.es, so its key becomes tecnocasa-test.es#{loser}:"
        " close the duplicate task in Phorge"
    ]


async def test_rebuild_websites_keeps_a_phorge_task_website_that_loses_its_places(
    db_conn: asyncpg.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    sofia = await _city_id(db_conn, "sofia")
    linked = await _stored(db_conn, "portal", "https://portal-test.es/", "portal-test.es", sofia, 7)
    await _stored(db_conn, "other", "https://other-test.es/", "other-test.es", sofia)
    await _override(db_conn, "excluded_domains", "portal-test.es")
    await _override(db_conn, "excluded_domains", "other-test.es")

    with caplog.at_level(logging.INFO, logger="agency_audit.places"):
        result = await rebuild_websites(db_conn)

    assert result.websites_deleted == 1
    assert await _websites(db_conn) == [
        (linked, "https://portal-test.es/", "portal-test.es", "audited", 7)
    ]
    assert any("T7 is found by no source" in r.getMessage() for r in caplog.records)


# --- identity overrides ----------------------------------------------------------


async def _overrides(conn: asyncpg.Connection, rule: str) -> list[str]:
    rows = await conn.fetch(
        "SELECT domain FROM website_identity_overrides WHERE rule = $1 ORDER BY domain", rule
    )
    return [r["domain"] for r in rows]


async def test_adding_a_split_by_country_domain_splits_its_websites_by_country(
    db_conn: asyncpg.Connection,
) -> None:
    sofia = await _city_id(db_conn, "sofia")
    madrid = await insert_city(db_conn, "madrid-test", 3000000, country="ES", label="Madrid")
    await record_place(
        db_conn, _place("s-bg", url="https://www.sothebysrealty.com/bg", city_id=sofia)
    )
    await record_place(db_conn, _place("s-es", url="https://sothebysrealty.com/es", city_id=madrid))
    assert await db_conn.fetchval("SELECT count(*) FROM websites") == 1

    stored, rebuilt = await add_identity_override(
        db_conn, "split_by_country", "https://www.SothebysRealty.com/es/madrid"
    )

    assert stored == "sothebysrealty.com"
    assert "sothebysrealty.com" in await _overrides(db_conn, "split_by_country")
    assert rebuilt == RebuildResult(
        places_rekeyed=2, places_deleted=0, websites_moved=0, websites_deleted=1, websites_created=2
    )
    websites = await db_conn.fetch("SELECT url, url_key FROM websites ORDER BY url_key")
    assert [tuple(w) for w in websites] == [
        ("https://www.sothebysrealty.com/bg", "sothebysrealty.com|BG"),
        ("https://sothebysrealty.com/es", "sothebysrealty.com|ES"),
    ]


async def test_removing_a_split_by_country_domain_merges_its_websites(
    db_conn: asyncpg.Connection,
) -> None:
    sofia = await _city_id(db_conn, "sofia")
    madrid = await insert_city(db_conn, "madrid-test", 3000000, country="ES", label="Madrid")
    url = "https://www.engelvoelkers.com/es/madrid"
    await record_place(db_conn, _place("ev-bg", url=url, city_id=sofia))
    await record_place(db_conn, _place("ev-es", url=url, city_id=madrid))
    assert await db_conn.fetchval("SELECT count(*) FROM websites") == 2

    rebuilt = await remove_identity_override(db_conn, "split_by_country", "engelvoelkers.com")

    assert await _overrides(db_conn, "split_by_country") == []
    assert (rebuilt.places_rekeyed, rebuilt.websites_deleted, rebuilt.websites_created) == (2, 2, 1)
    websites = await db_conn.fetch("SELECT url, url_key FROM websites")
    assert [tuple(w) for w in websites] == [("https://www.engelvoelkers.com/", "engelvoelkers.com")]


async def test_adding_an_excluded_domain_deletes_its_places_and_websites(
    db_conn: asyncpg.Connection,
) -> None:
    sofia = await _city_id(db_conn, "sofia")
    await record_place(db_conn, _place("portal", url="https://www.portal-test.es/x", city_id=sofia))

    stored, rebuilt = await add_identity_override(db_conn, "excluded_domains", "portal-test.es")

    assert stored == "portal-test.es"
    assert (rebuilt.places_deleted, rebuilt.websites_deleted) == (1, 1)
    assert await db_conn.fetchval("SELECT count(*) FROM places") == 0
    assert await db_conn.fetchval("SELECT count(*) FROM websites") == 0


async def test_adding_a_listed_domain_or_removing_an_unlisted_one_skips_the_rebuild(
    db_conn: asyncpg.Connection,
) -> None:
    sofia = await _city_id(db_conn, "sofia")
    await record_place(db_conn, _place("a", url="https://agency-test.es/", city_id=sofia))
    before = await _overrides(db_conn, "split_by_subdomain")

    stored, added = await add_identity_override(db_conn, "split_by_subdomain", "webnode.es")
    removed = await remove_identity_override(db_conn, "split_by_subdomain", "unlisted-test.es")

    assert (stored, added, removed) == ("webnode.es", None, None)
    assert await _overrides(db_conn, "split_by_subdomain") == before


async def test_excluding_the_domain_of_a_phorge_task_website_is_refused(
    db_conn: asyncpg.Connection,
) -> None:
    """The exclusion would delete the places that keep the website in its lists."""
    sofia = await _city_id(db_conn, "sofia")
    await record_place(db_conn, _place("a", url="https://www.agency-test.es/sofia", city_id=sofia))
    await record_place(db_conn, _place("b", url="https://other-test.es/", city_id=sofia))
    website = await db_conn.fetchval(
        "UPDATE websites SET phorge_task_id = 7 WHERE url_key = 'agency-test.es' RETURNING id"
    )
    before = await _overrides(db_conn, "excluded_domains")

    with pytest.raises(ScraperPlannedError, match="agency-test.es cannot be excluded") as refused:
        await add_identity_override(db_conn, "excluded_domains", "https://agency-test.es/")

    assert (refused.value.domain, refused.value.website_id) == ("agency-test.es", website)
    assert refused.value.label == "Agency a"
    assert await _overrides(db_conn, "excluded_domains") == before
    assert await db_conn.fetchval("SELECT count(*) FROM places") == 2

    # A domain without such a website is excluded, and another rule is no exclusion.
    _, rebuilt = await add_identity_override(db_conn, "excluded_domains", "other-test.es")
    assert rebuilt is not None
    assert rebuilt.places_deleted == 1
    _, rebuilt = await add_identity_override(db_conn, "split_by_subdomain", "agency-test.es")
    assert rebuilt is not None


async def test_removing_an_override_ignores_case_and_spaces(db_conn: asyncpg.Connection) -> None:
    rebuilt = await remove_identity_override(db_conn, "split_by_subdomain", " WebNode.ES ")

    assert rebuilt == RebuildResult(0, 0, 0, 0, 0)
    assert "webnode.es" not in await _overrides(db_conn, "split_by_subdomain")


async def test_identity_override_rejects_an_unknown_rule_or_an_empty_domain(
    db_conn: asyncpg.Connection,
) -> None:
    before = await db_conn.fetchval("SELECT count(*) FROM website_identity_overrides")
    with pytest.raises(ValueError, match="unknown identity override"):
        await add_identity_override(db_conn, "split_by_city", "agency-test.es")
    with pytest.raises(ValueError, match="unknown identity override"):
        await remove_identity_override(db_conn, "split_by_city", "agency-test.es")
    with pytest.raises(ValueError, match="not a domain"):
        await add_identity_override(db_conn, "excluded_domains", "  ")
    # A domain without its TLD, not a host, and a public suffix match no place.
    for domain in ("sothebysrealty", "Sotheby's Realty", "wixsite.com"):
        with pytest.raises(ValueError, match="not a registrable domain"):
            await add_identity_override(db_conn, "split_by_subdomain", domain)
    assert await db_conn.fetchval("SELECT count(*) FROM website_identity_overrides") == before


async def test_a_domain_is_listed_in_one_rule_only(db_conn: asyncpg.Connection) -> None:
    with pytest.raises(ValueError, match="webnode.es is already listed in split_by_subdomain"):
        await add_identity_override(db_conn, "excluded_domains", "https://shop.webnode.es/")
    assert "webnode.es" not in await _overrides(db_conn, "excluded_domains")
    # The table holds one rule per domain, also for a write that bypasses the function.
    with pytest.raises(asyncpg.UniqueViolationError):
        async with db_conn.transaction():
            await _override(db_conn, "split_by_country", "webnode.es")


# --- lock order (see agency_audit.places) ------------------------------------------


async def _wait_until_blocked(conn: asyncpg.Connection, waiting: int, holder: int) -> None:
    """Wait until the backend *waiting* waits for a lock that the backend *holder* holds."""
    for _ in range(1000):
        if await conn.fetchval("SELECT $2::int = ANY(pg_blocking_pids($1))", waiting, holder):
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"backend {waiting} does not wait for backend {holder}")


async def test_a_place_recorded_during_a_rule_change_follows_the_new_rule(
    fresh_db: asyncpg.Connection,
) -> None:
    sofia = await _city_id(fresh_db, "sofia")
    other = await asyncpg.connect(dsn=settings.dsn)
    try:
        change = fresh_db.transaction()
        await change.start()
        await add_identity_override(fresh_db, "split_by_subdomain", "agency-test.es")
        recording = asyncio.create_task(
            record_place(other, _place("a", url="https://madrid.agency-test.es/", city_id=sofia))
        )
        await _wait_until_blocked(fresh_db, other.get_server_pid(), fresh_db.get_server_pid())
        await change.commit()
        await recording
    finally:
        await other.close()

    assert await fresh_db.fetchval("SELECT url_key FROM places") == "madrid.agency-test.es"


async def test_a_rebuild_waits_for_a_place_being_recorded(fresh_db: asyncpg.Connection) -> None:
    sofia = await _city_id(fresh_db, "sofia")
    other = await asyncpg.connect(dsn=settings.dsn)
    try:
        recording = fresh_db.transaction()
        await recording.start()
        await record_place(fresh_db, _place("a", url="https://agency-test.es/", city_id=sofia))
        rebuild = asyncio.create_task(rebuild_websites(other))
        await _wait_until_blocked(fresh_db, other.get_server_pid(), fresh_db.get_server_pid())
        await recording.commit()
        result = await rebuild
    finally:
        await other.close()

    # The rebuild saw the place and its website: nothing to change.
    assert result == RebuildResult(0, 0, 0, 0, 0)
    assert await fresh_db.fetchval("SELECT url_key FROM websites") == "agency-test.es"


REVIEWER = ("PHID-USER-pieter", "Pieter Frenssen")
"""The Phorge phid and the name of the reviewer who links a website in the tests."""


async def _reviews(conn: asyncpg.Connection) -> list[tuple[object, ...]]:
    """The reviews: website, outcome, reviewer phid and name, and date, oldest first."""
    rows = await conn.fetch(
        "SELECT website_id, outcome, reviewer_phid, reviewer_name, reviewed_at"
        " FROM website_reviews ORDER BY id"
    )
    return [tuple(r) for r in rows]


async def test_link_phorge_task_records_the_reviewer(db_conn: asyncpg.Connection) -> None:
    sofia = await _city_id(db_conn, "sofia")
    recorded = await record_place(
        db_conn, _place("a", url="https://agency-test.es/", city_id=sofia)
    )
    assert recorded is not None

    assert await link_phorge_task(
        db_conn, recorded.website_id, 7, "PHID-TASK-7", *REVIEWER, NO_REVIEW
    )

    [(website_id, outcome, phid, name, reviewed_at)] = await _reviews(db_conn)
    assert (website_id, outcome, phid, name) == (recorded.website_id, "included", *REVIEWER)
    assert reviewed_at == await db_conn.fetchval("SELECT now()")
    row = await db_conn.fetchrow(
        "SELECT phorge_task_id, phorge_task_phid FROM websites WHERE id = $1",
        recorded.website_id,
    )
    assert tuple(row) == (7, "PHID-TASK-7")


async def test_link_phorge_task_keeps_the_first_link_and_its_reviewer(
    fresh_db: asyncpg.Connection,
) -> None:
    """A website that is linked already keeps its task, its reviewer and the date."""
    sofia = await _city_id(fresh_db, "sofia")
    recorded = await record_place(
        fresh_db, _place("a", url="https://agency-test.es/", city_id=sofia)
    )
    assert recorded is not None
    assert await link_phorge_task(
        fresh_db, recorded.website_id, 7, "PHID-TASK-7", *REVIEWER, NO_REVIEW
    )
    first = await _reviews(fresh_db)

    linked = await link_phorge_task(
        fresh_db,
        recorded.website_id,
        8,
        "PHID-TASK-8",
        "PHID-USER-ana",
        "Ana Ivanova",
        NO_REVIEW,
    )

    assert not linked
    assert await _reviews(fresh_db) == first
    assert first[0][2:4] == REVIEWER
    row = await fresh_db.fetchrow(
        "SELECT phorge_task_id, phorge_task_phid FROM websites WHERE id = $1",
        recorded.website_id,
    )
    assert tuple(row) == (7, "PHID-TASK-7")


async def test_of_two_reviewers_linking_at_the_same_time_the_first_stays(
    fresh_db: asyncpg.Connection,
) -> None:
    sofia = await _city_id(fresh_db, "sofia")
    recorded = await record_place(
        fresh_db, _place("a", url="https://agency-test.es/", city_id=sofia)
    )
    assert recorded is not None
    other = await asyncpg.connect(dsn=settings.dsn)
    try:
        first = fresh_db.transaction()
        await first.start()
        assert await link_phorge_task(
            fresh_db, recorded.website_id, 7, "PHID-TASK-7", *REVIEWER, NO_REVIEW
        )
        second = asyncio.create_task(
            link_phorge_task(
                other,
                recorded.website_id,
                8,
                "PHID-TASK-8",
                "PHID-USER-ana",
                "Ana Ivanova",
                NO_REVIEW,
            )
        )
        await _wait_until_blocked(fresh_db, other.get_server_pid(), fresh_db.get_server_pid())
        await first.commit()
        linked = await second
    finally:
        await other.close()

    assert not linked
    assert [r[:4] for r in await _reviews(fresh_db)] == [
        (recorded.website_id, "included", *REVIEWER)
    ]
    assert (
        await fresh_db.fetchval(
            "SELECT phorge_task_id FROM websites WHERE id = $1", recorded.website_id
        )
        == 7
    )


async def _review_audit(conn: asyncpg.Connection) -> tuple[object, ...]:
    """The score, the date and the audit data of the only review."""
    row = await conn.fetchrow("SELECT score, audited_at, audit_data FROM website_reviews")
    assert row is not None
    score, audited_at, audit_data = row
    return score, audited_at, None if audit_data is None else json.loads(audit_data)


async def test_the_review_keeps_the_audit_results_of_the_inclusion(
    fresh_db: asyncpg.Connection,
) -> None:
    """A later audit changes the website, not what the reviewer saw."""
    sofia = await _city_id(fresh_db, "sofia")
    recorded = await record_place(
        fresh_db, _place("a", url="https://agency-test.es/", city_id=sofia)
    )
    assert recorded is not None
    await store_audit_result(fresh_db, recorded.website_id, {"platform": "wordpress"}, 65)
    first_audit = await fresh_db.fetchval(
        "SELECT last_audited_at FROM websites WHERE id = $1", recorded.website_id
    )

    assert await link_phorge_task(
        fresh_db, recorded.website_id, 7, "PHID-TASK-7", *REVIEWER, NO_REVIEW
    )
    await store_audit_result(fresh_db, recorded.website_id, {"platform": "wix"}, 30)

    website = await fresh_db.fetchrow(
        "SELECT score, last_audited_at FROM websites WHERE id = $1", recorded.website_id
    )
    assert website["score"] == 30
    assert website["last_audited_at"] > first_audit
    assert await _review_audit(fresh_db) == (65, first_audit, {"platform": "wordpress"})


async def test_the_review_of_a_website_without_an_audit_result_has_none(
    db_conn: asyncpg.Connection,
) -> None:
    sofia = await _city_id(db_conn, "sofia")
    recorded = await record_place(
        db_conn, _place("a", url="https://agency-test.es/", city_id=sofia)
    )
    assert recorded is not None

    assert await link_phorge_task(
        db_conn, recorded.website_id, 7, "PHID-TASK-7", *REVIEWER, NO_REVIEW
    )

    assert await _review_audit(db_conn) == (None, None, None)


async def test_link_phorge_task_of_a_missing_website_records_no_review(
    db_conn: asyncpg.Connection,
) -> None:
    assert not await link_phorge_task(db_conn, 999999, 7, "PHID-TASK-7", *REVIEWER, NO_REVIEW)
    assert await _reviews(db_conn) == []


async def test_the_review_of_a_linked_website_stays_when_a_rebuild_gives_it_another_key(
    db_conn: asyncpg.Connection,
) -> None:
    sofia = await _city_id(db_conn, "sofia")
    recorded = await record_place(
        db_conn, _place("a", url="https://madrid.agency-test.es/", city_id=sofia)
    )
    assert recorded is not None
    assert await link_phorge_task(
        db_conn, recorded.website_id, 7, "PHID-TASK-7", *REVIEWER, NO_REVIEW
    )
    review = await _reviews(db_conn)

    _, rebuilt = await add_identity_override(db_conn, "split_by_subdomain", "agency-test.es")

    assert rebuilt is not None
    assert rebuilt.websites_moved == 1
    assert (
        await db_conn.fetchval("SELECT url_key FROM websites WHERE id = $1", recorded.website_id)
        == "madrid.agency-test.es"
    )
    assert await _reviews(db_conn) == review


async def test_a_phorge_task_linked_before_a_rebuild_keeps_its_website(
    fresh_db: asyncpg.Connection,
) -> None:
    sofia = await _city_id(fresh_db, "sofia")
    recorded = await record_place(
        fresh_db, _place("a", url="https://madrid.agency-test.es/", city_id=sofia)
    )
    assert recorded is not None
    other = await asyncpg.connect(dsn=settings.dsn)
    try:
        linking = fresh_db.transaction()
        await linking.start()
        assert await link_phorge_task(
            fresh_db, recorded.website_id, 7, "PHID-TASK-7", *REVIEWER, NO_REVIEW
        )
        change = asyncio.create_task(
            add_identity_override(other, "split_by_subdomain", "agency-test.es")
        )
        await _wait_until_blocked(fresh_db, other.get_server_pid(), fresh_db.get_server_pid())
        await linking.commit()
        _, rebuilt = await change
    finally:
        await other.close()

    assert rebuilt is not None
    assert rebuilt.websites_moved == 1
    url = "https://madrid.agency-test.es/"
    assert await _websites(fresh_db) == [
        (recorded.website_id, url, "madrid.agency-test.es", "pending", 7)
    ]


async def test_a_phorge_task_linked_after_a_rebuild_deleted_its_website_is_refused(
    fresh_db: asyncpg.Connection,
) -> None:
    sofia = await _city_id(fresh_db, "sofia")
    recorded = await record_place(
        fresh_db, _place("a", url="https://madrid.agency-test.es/", city_id=sofia)
    )
    assert recorded is not None
    other = await asyncpg.connect(dsn=settings.dsn)
    try:
        change = fresh_db.transaction()
        await change.start()
        await add_identity_override(fresh_db, "split_by_subdomain", "agency-test.es")
        linking = asyncio.create_task(
            link_phorge_task(other, recorded.website_id, 7, "PHID-TASK-7", *REVIEWER, NO_REVIEW)
        )
        await _wait_until_blocked(fresh_db, other.get_server_pid(), fresh_db.get_server_pid())
        await change.commit()
        linked = await linking
    finally:
        await other.close()

    assert not linked
    assert await fresh_db.fetchval("SELECT count(*) FROM websites WHERE phorge_task_id = 7") == 0


async def test_db_init_rebuilds_the_websites(fresh_db: asyncpg.Connection) -> None:
    sofia = await _city_id(fresh_db, "sofia")
    await _stored(
        fresh_db, "tc-68", "https://madrid68.tecnocasa.es/", "madrid68.tecnocasa.es", sofia
    )

    result = await asyncio.to_thread(CliRunner().invoke, app, ["db-init"])

    assert result.exit_code == 0, result.output
    assert await fresh_db.fetchval("SELECT url_key FROM websites") == "tecnocasa.es"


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
        "UPDATE websites SET audit_status = 'audited', score = 70, audit_data = '{}'::jsonb,"
        " last_audited_at = now()"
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


LINKED = "https://linked-test.bg/"
"""The URL of the website with a Phorge task in the refresh tests."""


async def _link(conn: asyncpg.Connection) -> int:
    """Give the website of :data:`LINKED` a Phorge task; return its id."""
    website_id: int = await conn.fetchval(
        "UPDATE websites SET phorge_task_id = 42, audit_status = 'audited',"
        " last_audited_at = now() WHERE url_key = 'linked-test.bg' RETURNING id"
    )
    return website_id


async def test_refresh_places_keeps_the_last_place_of_a_phorge_task_website_in_its_city(
    db_conn: asyncpg.Connection,
) -> None:
    """The website stays in the lists of its city and country, with its place."""
    sofia = await _city_id(db_conn, "sofia")
    await refresh_places(db_conn, "overture", "BG", [_found("linked"), _found("other")])
    linked = await _link(db_conn)
    await db_conn.execute("UPDATE places SET last_seen = now() - interval '30 days'")
    before = (await _place_rows(db_conn))["linked"]

    refresh = await refresh_places(db_conn, "overture", "BG", [_found("other")])

    assert refresh.deleted == 0
    assert refresh.websites.websites_deleted == 0
    places = await _place_rows(db_conn)
    assert (places["linked"]["id"], places["linked"]["city_id"]) == (before["id"], sofia)
    # The place the refresh did not find keeps its last_seen.
    assert places["linked"]["last_seen"] == before["last_seen"] < places["other"]["last_seen"]
    website = await db_conn.fetchrow("SELECT * FROM websites WHERE id = $1", linked)
    assert (website["url_key"], website["phorge_task_id"]) == ("linked-test.bg", 42)
    assert website["audit_status"] == "audited"
    assert (
        await db_conn.fetchval("SELECT city_id FROM website_cities WHERE website_id = $1", linked)
        == sofia
    )

    # Found again, it is the same place.
    refresh = await refresh_places(db_conn, "overture", "BG", [_found("linked"), _found("other")])
    assert (refresh.created, refresh.updated, refresh.deleted) == (0, 2, 0)
    assert (await _place_rows(db_conn))["linked"]["id"] == before["id"]


async def test_refresh_places_deletes_a_place_of_a_phorge_task_website_with_another_there(
    db_conn: asyncpg.Connection,
) -> None:
    """A place not found goes when the website has another place in that city."""
    await refresh_places(db_conn, "overture", "BG", [_found("old-id", LINKED), _found("other")])
    await _link(db_conn)

    # The source gives the agency a new id.
    refresh = await refresh_places(
        db_conn, "overture", "BG", [_found("new-id", LINKED), _found("other")]
    )
    assert (refresh.created, refresh.deleted) == (1, 1)
    assert list(await _place_rows(db_conn)) == ["new-id", "other"]

    # Another source has the agency in the city.
    await refresh_places(db_conn, "osm", "BG", [_found("osm-id", LINKED, source="osm")])
    refresh = await refresh_places(db_conn, "overture", "BG", [_found("other")])
    assert refresh.deleted == 1
    assert list(await _place_rows(db_conn)) == ["osm-id", "other"]


async def test_refresh_places_keeps_a_phorge_task_website_in_each_of_its_cities(
    db_conn: asyncpg.Connection,
) -> None:
    plovdiv = await _city_id(db_conn, "plovdiv")
    branches = [
        _found("sofia-1", LINKED),
        _found("sofia-2", LINKED),
        _found("plovdiv-1", LINKED, lng=24.75, lat=42.14),
    ]
    await refresh_places(db_conn, "overture", "BG", [*branches, _found("other")])
    linked = await _link(db_conn)

    # One branch of Sofia is found, the one of Plovdiv is not.
    refresh = await refresh_places(db_conn, "overture", "BG", [branches[0], _found("other")])

    assert refresh.deleted == 1
    assert list(await _place_rows(db_conn)) == ["other", "plovdiv-1", "sofia-1"]
    cities = await db_conn.fetch("SELECT city_id FROM website_cities WHERE website_id = $1", linked)
    assert {c["city_id"] for c in cities} == {await _city_id(db_conn, "sofia"), plovdiv}


async def test_refresh_places_keeps_a_phorge_task_website_without_a_city_in_its_country(
    db_conn: asyncpg.Connection,
) -> None:
    """A place outside every city goes when the website has another place in the country."""
    rural = _found("rural", LINKED, lng=24.0, lat=42.0)
    await refresh_places(db_conn, "overture", "BG", [rural, _found("other")])
    await _link(db_conn)

    refresh = await refresh_places(db_conn, "overture", "BG", [_found("other")])

    assert refresh.deleted == 0
    kept = (await _place_rows(db_conn))["rural"]
    assert (kept["city_id"], kept["country"]) == (None, "BG")

    refresh = await refresh_places(
        db_conn, "overture", "BG", [_found("sofia", LINKED), _found("other")]
    )

    assert refresh.deleted == 1
    assert list(await _place_rows(db_conn)) == ["other", "sofia"]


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
    db_conn: asyncpg.Connection,
) -> None:
    await _override(db_conn, "split_by_country", "sothebys-test.com")

    await refresh_places(
        db_conn, "overture", "BG", [_found("s", url="https://www.sothebys-test.com/", lng=24.0)]
    )

    assert (await _place_rows(db_conn))["s"]["url_key"] == "sothebys-test.com|BG"
    assert await rebuild_websites(db_conn) == RebuildResult(0, 0, 0, 0, 0)


async def test_refresh_places_refuses_a_refresh_that_finds_fewer_than_half(
    db_conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    await refresh_places(db_conn, "overture", "BG", [_found("a"), _found("b"), _found("c")])

    with pytest.raises(ValueError, match="overture found 1 places in BG, fewer than 50% of the 3"):
        await refresh_places(db_conn, "overture", "BG", [_found("a")])

    assert list(await _place_rows(db_conn)) == ["a", "b", "c"]
    assert await db_conn.fetchval("SELECT count(*) FROM websites") == 3

    monkeypatch.setattr(settings, "refresh_min_found_ratio", 0)
    refresh = await refresh_places(db_conn, "overture", "BG", [_found("a")])

    assert refresh.deleted == 2
    assert list(await _place_rows(db_conn)) == ["a"]


async def test_refresh_places_in_an_area_leaves_out_the_places_outside_it(
    db_conn: asyncpg.Connection,
) -> None:
    """A place outside the area of the country, or without coordinates, is left out."""
    area = square_wkb(SOFIA[0], SOFIA[1], 0.5)

    refresh = await refresh_places(
        db_conn,
        "osm",
        "BG",
        [
            _found("in"),
            _found("rural", lng=SOFIA[0] + 0.4),
            _found("across", lng=SOFIA[0] + 0.6),
            _found("nowhere", lng=None, lat=None),
        ],
        area=area,
    )

    assert (refresh.created, refresh.outside) == (2, 2)
    assert list(await _place_rows(db_conn)) == ["in", "rural"]


async def test_refresh_places_in_an_area_counts_only_the_places_inside_it(
    db_conn: asyncpg.Connection,
) -> None:
    area = square_wkb(SOFIA[0], SOFIA[1], 0.5)
    await refresh_places(db_conn, "osm", "BG", [_found("a"), _found("b"), _found("c")], area=area)
    across = [_found(f"across-{n}", lng=SOFIA[0] + 0.6) for n in range(3)]

    with pytest.raises(ValueError, match="osm found 1 places in BG, fewer than 50% of the 3"):
        await refresh_places(db_conn, "osm", "BG", [_found("a"), *across], area=area)
    with pytest.raises(ValueError, match="no osm places found inside BG"):
        await refresh_places(db_conn, "osm", "BG", across, area=area)

    assert list(await _place_rows(db_conn)) == ["a", "b", "c"]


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


# --- reviewed websites (see agency_audit.places.rebuild_websites) -------------------


async def _review(
    conn: asyncpg.Connection, website_id: int, reviewed_at: str, withdrawn_at: str | None = None
) -> None:
    """Store a rejection of *website_id* made on *reviewed_at*, withdrawn on *withdrawn_at*.

    The dates are explicit: in the one transaction of ``db_conn``, ``now()``
    gives every review the same date.
    """
    await conn.execute(
        """
        INSERT INTO website_reviews
            (website_id, outcome, reviewer_phid, reviewer_name, reasons, reviewed_at,
             withdrawn_at, withdrawn_by_phid, withdrawn_by_name)
        VALUES ($1, 'rejected', 'PHID-USER-anna', 'Anna Peeters', ARRAY['fake'],
                $2::text::timestamptz, $3::text::timestamptz,
                CASE WHEN $3::text IS NOT NULL THEN 'PHID-USER-pieter' END,
                CASE WHEN $3::text IS NOT NULL THEN 'Pieter Frenssen' END)
        """,
        website_id,
        reviewed_at,
        withdrawn_at,
    )


async def _cities(conn: asyncpg.Connection, website_id: int) -> list[int]:
    rows = await conn.fetch(
        "SELECT city_id FROM website_cities WHERE website_id = $1 ORDER BY city_id", website_id
    )
    return [r["city_id"] for r in rows]


async def _keys(conn: asyncpg.Connection) -> dict[int, str]:
    return {r["id"]: r["url_key"] for r in await conn.fetch("SELECT id, url_key FROM websites")}


async def test_a_rejected_website_that_the_sources_lose_and_find_again_is_still_rejected(
    db_conn: asyncpg.Connection,
) -> None:
    sofia = await _city_id(db_conn, "sofia")
    await refresh_places(db_conn, "overture", "BG", [_found("rejected"), _found("other")])
    website = await db_conn.fetchval("SELECT id FROM websites WHERE url_key = 'rejected-test.bg'")
    stored = await reject_website(
        db_conn, website, ["fake"], None, None, "PHID-USER-anna", "Anna Peeters", NO_REVIEW
    )
    assert stored is ReviewResult.STORED

    lost = await refresh_places(db_conn, "overture", "BG", [_found("other")])

    assert (lost.deleted, lost.websites.websites_deleted) == (1, 0)
    assert await _keys(db_conn) == {
        website: "rejected-test.bg",
        await db_conn.fetchval("SELECT id FROM websites WHERE url_key = 'other-test.bg'"): (
            "other-test.bg"
        ),
    }
    assert await _cities(db_conn, website) == []

    found = await refresh_places(db_conn, "overture", "BG", [_found("rejected"), _found("other")])

    assert found.websites.websites_created == 0
    assert (
        await db_conn.fetchval("SELECT id FROM websites WHERE url_key = 'rejected-test.bg'")
        == website
    )
    assert (await latest_review(db_conn, website)).rejected
    assert await _cities(db_conn, website) == [sofia]


async def test_excluding_the_domain_of_a_rejected_website_keeps_it_without_places(
    db_conn: asyncpg.Connection,
) -> None:
    """Only a website with a Phorge task refuses the exclusion of its domain."""
    sofia = await _city_id(db_conn, "sofia")
    place = _place("a", url="https://www.agency-test.es/sofia", city_id=sofia)
    website = (await record_place(db_conn, place)).website_id
    await _review(db_conn, website, "2026-12-01")

    _, rebuilt = await add_identity_override(db_conn, "excluded_domains", "agency-test.es")

    assert rebuilt is not None
    assert (rebuilt.places_deleted, rebuilt.websites_deleted) == (1, 0)
    assert await db_conn.fetchval("SELECT count(*) FROM places") == 0
    assert await _keys(db_conn) == {website: "agency-test.es"}
    assert await db_conn.fetchval("SELECT count(*) FROM website_reviews") == 1
    assert (await latest_review(db_conn, website)).rejected

    await remove_identity_override(db_conn, "excluded_domains", "agency-test.es")
    recorded = await record_place(db_conn, place)

    assert recorded is not None
    assert (recorded.website_id, recorded.website_created) == (website, False)
    assert await _cities(db_conn, website) == [sofia]
    assert (await latest_review(db_conn, website)).rejected


@pytest.mark.parametrize(
    ("held_reviews", "other_reviews", "other_task", "winner"),
    [
        pytest.param([("2026-12-03", None)], [], 7, "other", id="a-task-against-a-rejection"),
        pytest.param(
            [("2026-12-01", "2026-12-02")],
            [("2026-12-03", None)],
            None,
            "other",
            id="a-rejection-after-a-withdrawal",
        ),
        pytest.param(
            [("2026-12-01", "2026-12-03")],
            [("2026-12-02", None)],
            None,
            "held",
            id="a-withdrawal-after-a-rejection",
        ),
    ],
)
async def test_of_two_reviewed_websites_that_want_one_key_the_first_takes_it(
    db_conn: asyncpg.Connection,
    held_reviews: list[tuple[str, str | None]],
    other_reviews: list[tuple[str, str | None]],
    other_task: int | None,
    winner: str,
) -> None:
    """A task goes first, then the latest decision, a withdrawal included.

    ``held`` holds the key of both places; ``other``, on a key of older rules,
    wants it too.  The one that does not get it keeps its key, or gets the
    wanted key with its id when the other one takes its key.
    """
    sofia = await _city_id(db_conn, "sofia")
    held = await _stored(db_conn, "held", "https://www.redpiso-test.es/", "redpiso-test.es", sofia)
    other = await _stored(
        db_conn, "other", "https://www.redpiso-test.es/a", "redpiso-test.es/a", sofia, other_task
    )
    for website, reviews in ((held, held_reviews), (other, other_reviews)):
        for reviewed_at, withdrawn_at in reviews:
            await _review(db_conn, website, reviewed_at, withdrawn_at)

    result = await rebuild_websites(db_conn)

    assert result.websites_deleted == 0
    if winner == "other":
        assert await _websites(db_conn) == [
            (other, "https://www.redpiso-test.es/", "redpiso-test.es", "pending", other_task),
            (held, "https://www.redpiso-test.es/", f"redpiso-test.es#{held}", "audited", None),
        ]
    else:
        assert await _websites(db_conn) == [
            (held, "https://www.redpiso-test.es/", "redpiso-test.es", "audited", None),
            (other, "https://www.redpiso-test.es/a", "redpiso-test.es/a", "audited", None),
        ]
    reviews = await db_conn.fetch(
        "SELECT website_id, count(*) AS n FROM website_reviews GROUP BY website_id"
    )
    expected = {held: len(held_reviews), other: len(other_reviews)}
    assert {r["website_id"]: r["n"] for r in reviews} == {k: v for k, v in expected.items() if v}


async def test_a_rejected_website_without_places_follows_a_new_key_of_its_url(
    db_conn: asyncpg.Connection,
) -> None:
    """Only its key changes: its URL is the same, and so is its audit result."""
    website = await db_conn.fetchval(
        "INSERT INTO websites (url, url_key, label, score, audit_status, last_audited_at)"
        " VALUES ('https://shop.hosting-test.es/', 'hosting-test.es', 'Shop', 65, 'audited',"
        " '2026-12-01') RETURNING id"
    )
    await _review(db_conn, website, "2026-12-02")

    _, rebuilt = await add_identity_override(db_conn, "split_by_subdomain", "hosting-test.es")

    assert rebuilt is not None
    assert (rebuilt.websites_moved, rebuilt.websites_deleted) == (1, 0)
    row = await db_conn.fetchrow(
        "SELECT id, url, url_key, score, audit_status, last_audited_at::date::text AS audited"
        " FROM websites"
    )
    assert tuple(row) == (
        website,
        "https://shop.hosting-test.es/",
        "shop.hosting-test.es",
        65,
        "audited",
        "2026-12-01",
    )


async def test_reviews_of_two_subdomains_return_to_their_places_when_the_split_returns(
    db_conn: asyncpg.Connection,
) -> None:
    """The later rejection takes the merged key, though its website has fewer places;
    the other website keeps its key, without places, until the domain is split again."""
    sofia = await _city_id(db_conn, "sofia")
    plovdiv = await _city_id(db_conn, "plovdiv")
    await _override(db_conn, "split_by_subdomain", "hosting-test.es")
    for source_id, url, city in [
        ("a1", "https://a.hosting-test.es/", sofia),
        ("a2", "https://a.hosting-test.es/x", sofia),
        ("b1", "https://b.hosting-test.es/", plovdiv),
    ]:
        await record_place(db_conn, _place(source_id, url=url, city_id=city))
    keys = {key: website for website, key in (await _keys(db_conn)).items()}
    older, later = keys["a.hosting-test.es"], keys["b.hosting-test.es"]
    await _review(db_conn, older, "2026-12-01")
    await _review(db_conn, later, "2026-12-02")

    await remove_identity_override(db_conn, "split_by_subdomain", "hosting-test.es")

    assert await _keys(db_conn) == {older: "a.hosting-test.es", later: "hosting-test.es"}
    assert await _cities(db_conn, older) == []
    assert await _cities(db_conn, later) == sorted([sofia, plovdiv])
    assert await rebuild_websites(db_conn) == RebuildResult(0, 0, 0, 0, 0)

    await add_identity_override(db_conn, "split_by_subdomain", "hosting-test.es")

    assert await _keys(db_conn) == {older: "a.hosting-test.es", later: "b.hosting-test.es"}
    places = await db_conn.fetch(
        "SELECT w.id, array_agg(p.source_id ORDER BY p.source_id) AS places"
        " FROM websites w JOIN places p ON p.url_key = w.url_key GROUP BY w.id"
    )
    assert {r["id"]: r["places"] for r in places} == {older: ["a1", "a2"], later: ["b1"]}
    reviewed = await db_conn.fetch(
        "SELECT website_id, reviewed_at::date::text AS reviewed FROM website_reviews"
    )
    assert {r["website_id"]: r["reviewed"] for r in reviewed} == {
        older: "2026-12-01",
        later: "2026-12-02",
    }
    assert await db_conn.fetchval("SELECT url FROM websites WHERE id = $1", later) == (
        "https://b.hosting-test.es/"
    )


async def test_a_rejected_website_that_loses_its_key_to_a_task_gets_the_key_with_its_id(
    db_conn: asyncpg.Connection,
) -> None:
    madrid = await insert_city(db_conn, "madrid-test", 3000000, country="ES", label="Madrid")
    await _override(db_conn, "split_by_country", "engelvoelkers-test.com")
    rejected = await _stored(
        db_conn,
        "ev-es",
        "https://www.engelvoelkers-test.com/es/madrid",
        "engelvoelkers-test.com|ES",
        madrid,
    )
    await _review(db_conn, rejected, "2026-12-01")
    # A website with a task on a key of older rules, whose place now has the key
    # of the rejected website.
    linked = await _stored(
        db_conn,
        "ev-old",
        "https://www.engelvoelkers-test.com/es/old",
        "engelvoelkers-test.com/es/old",
        madrid,
        7,
    )

    result = await rebuild_websites(db_conn)

    assert (result.websites_moved, result.websites_deleted) == (2, 0)
    assert await _keys(db_conn) == {
        linked: "engelvoelkers-test.com|ES",
        rejected: f"engelvoelkers-test.com|ES#{rejected}",
    }
    assert await _cities(db_conn, linked) == [madrid]
    assert await _cities(db_conn, rejected) == []
    # Its URL and audit stay.
    row = await db_conn.fetchrow("SELECT url, audit_status FROM websites WHERE id = $1", rejected)
    assert tuple(row) == ("https://www.engelvoelkers-test.com/es/madrid", "audited")

    before = await db_conn.fetch("SELECT * FROM websites ORDER BY id")
    assert await rebuild_websites(db_conn) == RebuildResult(0, 0, 0, 0, 0)
    assert await db_conn.fetch("SELECT * FROM websites ORDER BY id") == before

"""Tests for agency_audit.places and the views over the places table."""

from __future__ import annotations

import json

import asyncpg
import pytest

from agency_audit.places import Place, log_found, record_place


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
    assert row["retired_at"] is None


async def test_record_place_again_updates_reactivates_and_keeps_city(
    db_conn: asyncpg.Connection,
) -> None:
    sofia = await _city_id(db_conn, "sofia")
    plovdiv = await _city_id(db_conn, "plovdiv")
    first = await record_place(db_conn, _place("ov-2", city_id=sofia, phone="+34 1"))
    await db_conn.execute(
        "UPDATE places SET retired_at = now(), last_seen = now() - interval '1 day' WHERE id = $1",
        first.place_id,
    )

    again = await record_place(db_conn, _place("ov-2", name="Renamed", city_id=plovdiv, phone=None))

    assert again.place_id == first.place_id
    assert again.website_id == first.website_id
    assert again.website_created is False
    row = await db_conn.fetchrow(
        "SELECT name, phone, city_id, retired_at,"
        " last_seen > now() - interval '1 hour' AS seen_again"
        " FROM places WHERE id = $1",
        first.place_id,
    )
    assert row["name"] == "Renamed"
    assert row["phone"] is None
    assert row["city_id"] == sofia
    assert row["retired_at"] is None
    assert row["seen_again"] is True


async def test_record_place_rejects_unknown_source(db_conn: asyncpg.Connection) -> None:
    with pytest.raises(ValueError, match="unknown place source"):
        await record_place(db_conn, _place("x", source="google_maps"))
    with pytest.raises(ValueError, match="empty"):
        await record_place(db_conn, _place(""))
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
    await db_conn.execute(
        "INSERT INTO cities (country, label, slug, population) "
        "VALUES ('ES', 'Madrid', 'madrid-test', 3000000)"
    )
    madrid = await db_conn.fetchval("SELECT id FROM cities WHERE slug = 'madrid-test'")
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


async def test_website_cities_are_the_cities_of_active_places(
    db_conn: asyncpg.Connection,
) -> None:
    sofia = await _city_id(db_conn, "sofia")
    plovdiv = await _city_id(db_conn, "plovdiv")
    varna = await _city_id(db_conn, "varna")
    a = await record_place(db_conn, _place("a", city_id=sofia))
    await record_place(db_conn, _place("b", city_id=sofia))
    await record_place(db_conn, _place("c", city_id=plovdiv))
    await record_place(db_conn, _place("no-city"))
    retired = await record_place(db_conn, _place("retired", city_id=varna))
    await db_conn.execute("UPDATE places SET retired_at = now() WHERE id = $1", retired.place_id)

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


async def test_website_is_not_shown_with_a_retired_place(db_conn: asyncpg.Connection) -> None:
    best = await record_place(db_conn, _place("best", confidence=0.9))
    await record_place(db_conn, _place("other", confidence=0.5))
    await db_conn.execute("UPDATE places SET retired_at = now() WHERE id = $1", best.place_id)

    assert await _shown(db_conn, best.website_id) == "Agency other"

    await db_conn.execute("UPDATE places SET retired_at = now() WHERE source_id = 'other'")
    assert await _shown(db_conn, best.website_id) is None

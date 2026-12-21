"""Tests for agency_audit.sources: discovery sources that refresh a country at once.

The Overture reads run against a local release directory laid out as the S3
bucket is (``tests/overture_helpers.py``), the OpenStreetMap refresh against
extracts served by ``httpx.MockTransport`` (``tests/osm_helpers.py``); the
database tests use the real database.
"""

from __future__ import annotations

import tempfile
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

import asyncpg
import httpx
import pytest

from agency_audit import cities, sources
from agency_audit.config import settings
from agency_audit.osm import download_extract
from agency_audit.places import PlaceRefresh, RebuildResult
from agency_audit.sources import (
    SOURCES,
    Bbox,
    OsmSource,
    OvertureSource,
    SourceRefresh,
    configured_sources,
    country_bbox,
    due_refresh,
    fetch_overture_places,
    refresh_country,
    store_failure,
    store_refresh,
)
from agency_audit.urls import IdentityRules
from tests.db_helpers import insert_city, set_country_geometry
from tests.osm_helpers import OsmNode, OsmWay, agency, geofabrik, write_extract
from tests.overture_helpers import (
    OvertureLocality,
    OverturePlace,
    write_localities_release,
    write_places_release,
)

RELEASE = "2026-11-18.0"
NEXT = "2026-12-16.0"
OLD = "2026-10-21.0"
SOFIA = (23.3219, 42.6977)
"""The centre of the area of Sofia in the test cities."""
IBERIA = Bbox(-10.0, 35.0, 5.0, 44.0)
"""A bounding box around Spain and Portugal."""
RULES = IdentityRules(excluded_domains=frozenset({"facebook.com"}))


def _bg(id: str, **fields: object) -> OverturePlace:
    """An agency in Sofia with its own website."""
    values: dict[str, object] = {
        "lng": SOFIA[0],
        "lat": SOFIA[1],
        "name": f"Agency {id}",
        "websites": (f"https://{id}-test.bg/",),
        "country": "BG",
    }
    values.update(fields)
    return OverturePlace(id, **values)  # type: ignore[arg-type]


@pytest.fixture(scope="module")
def releases(tmp_path_factory: pytest.TempPathFactory) -> str:
    root = tmp_path_factory.mktemp("overture")
    write_places_release(
        root,
        RELEASE,
        [
            OverturePlace(
                "es-agency",
                -3.70,
                40.41,
                "Agencia Retiro",
                websites=("https://www.facebook.com/retiro", "https://www.retiro-test.es/oficina"),
                phones=("+34 91 000", "+34 91 001"),
                freeform="Calle Retiro 1",
                postcode="28009",
                locality="Madrid",
                confidence=0.8,
            ),
            OverturePlace("es-service", -3.71, 40.42, "Servicio", category="real_estate_service"),
            OverturePlace("es-apartment", -3.72, 40.43, "Pisos", category="apartment_agent"),
            OverturePlace(
                "es-commercial", -3.73, 40.44, "Locales", category="commercial_real_estate"
            ),
            OverturePlace("es-unknown-status", -3.74, 40.45, "Abierta", operating_status=None),
            OverturePlace(
                "es-closed", -3.70, 40.41, "Cerrada", operating_status="permanently_closed"
            ),
            OverturePlace(
                "es-temporarily", -3.70, 40.41, "Vacaciones", operating_status="temporarily_closed"
            ),
            OverturePlace("es-restaurant", -3.70, 40.41, "Bar", category="restaurant"),
            OverturePlace("es-far", 2.17, 41.38, "Barcelona"),
            OverturePlace("pt-agency", -9.14, 38.72, "Lisboa", country="PT"),
            _bg("kept"),
            _bg("gone"),
            _bg("linked"),
        ],
    )
    write_places_release(root, NEXT, [_bg("kept"), _bg("new", lng=24.0, lat=42.0)])
    # The cities of the releases: Madrid in the first one, none in the next.
    write_localities_release(
        root, RELEASE, [OvertureLocality("div-madrid", "Madrid", -3.70, 40.42, half=0.1)]
    )
    write_localities_release(root, NEXT)
    return str(root)


# --- the Overture read -------------------------------------------------------------


def test_fetch_overture_places_reads_the_agencies_of_a_country(releases: str) -> None:
    places = fetch_overture_places("es", RELEASE, IBERIA, RULES, releases)

    assert [p.source_id for p in places] == [
        "es-agency",
        "es-apartment",
        "es-commercial",
        "es-far",
        "es-service",
        "es-temporarily",
        "es-unknown-status",
    ]
    agency = places[0]
    assert agency.source == "overture"
    assert agency.country == "ES"
    # The first website on a domain that is not excluded.
    assert agency.url == "https://www.retiro-test.es/oficina"
    assert agency.name == "Agencia Retiro"
    assert agency.address == "Calle Retiro 1, 28009 Madrid"
    assert agency.phone == "+34 91 000"
    assert (agency.lng, agency.lat, agency.confidence) == (-3.70, 40.41, 0.8)
    assert agency.city_id is None
    assert agency.raw["release"] == RELEASE
    assert agency.raw["category"] == "real_estate_agent"
    assert agency.raw["websites"] == [
        "https://www.facebook.com/retiro",
        "https://www.retiro-test.es/oficina",
    ]
    service = next(p for p in places if p.source_id == "es-service")
    assert (service.url, service.address, service.phone) == (None, None, None)


def test_fetch_overture_places_keeps_to_the_bbox(releases: str) -> None:
    places = fetch_overture_places("ES", RELEASE, Bbox(-4.0, 40.0, -3.0, 41.0), RULES, releases)

    assert "es-far" not in {p.source_id for p in places}
    assert len(places) == 6


def test_fetch_overture_places_refuses_a_bad_release(releases: str) -> None:
    with pytest.raises(ValueError, match="Not an Overture release name"):
        fetch_overture_places("ES", "latest'; DROP", IBERIA, RULES, releases)


# --- releases per country ---------------------------------------------------------


async def _refreshed(
    conn: asyncpg.Connection, source: str, country: str, release: str, days_ago: int = 0
) -> None:
    """Store *release* as refreshed by *source* in *country*, *days_ago* days ago."""
    await store_refresh(conn, source, country, release, 10)
    await conn.execute(
        "UPDATE place_refreshes SET refreshed_at = now() - make_interval(days => $3)"
        " WHERE source = $1 AND country = $2",
        source,
        country,
        days_ago,
    )


async def test_due_refresh_is_a_country_with_an_older_release(
    db_conn: asyncpg.Connection,
) -> None:
    countries = ["ES", "BE", "BG"]
    overture = {"overture": RELEASE}
    assert await due_refresh(db_conn, overture, countries) == ("overture", "ES")
    assert await due_refresh(db_conn, overture, ["be", "es"]) == ("overture", "BE")

    await _refreshed(db_conn, "overture", "ES", RELEASE)
    await _refreshed(db_conn, "overture", "BE", OLD)
    await _refreshed(db_conn, "overture", "BG", RELEASE)
    await _refreshed(db_conn, "osm", "BE", RELEASE)

    assert await due_refresh(db_conn, overture, countries) == ("overture", "BE")
    assert await due_refresh(db_conn, {"osm": RELEASE}, countries) == ("osm", "ES")

    await _refreshed(db_conn, "overture", "BE", RELEASE)
    assert await due_refresh(db_conn, overture, countries) is None
    assert await due_refresh(db_conn, {"overture": NEXT}, countries) == ("overture", "ES")
    assert await due_refresh(db_conn, {}, countries) is None


async def test_due_refresh_is_the_country_refreshed_the_longest_ago(
    db_conn: asyncpg.Connection,
) -> None:
    overture = {"overture": RELEASE}
    await _refreshed(db_conn, "overture", "ES", OLD, days_ago=10)
    await _refreshed(db_conn, "overture", "BE", OLD, days_ago=40)
    await _refreshed(db_conn, "overture", "BG", OLD, days_ago=20)

    assert await due_refresh(db_conn, overture, ["ES", "BE", "BG"]) == ("overture", "BE")
    # A country never refreshed comes before every country that was.
    assert await due_refresh(db_conn, overture, ["ES", "BE", "BG", "RS"]) == ("overture", "RS")

    await _refreshed(db_conn, "overture", "BE", RELEASE)
    assert await due_refresh(db_conn, overture, ["ES", "BE", "BG"]) == ("overture", "BG")


async def test_due_refresh_is_over_all_sources(db_conn: asyncpg.Connection) -> None:
    countries = ["ES", "BE"]
    releases = {"overture": RELEASE, "osm": "2026-12-01"}

    # Between equals: the first country, then the first source.
    assert await due_refresh(db_conn, releases, countries) == ("overture", "ES")
    await _refreshed(db_conn, "overture", "ES", RELEASE)
    assert await due_refresh(db_conn, releases, countries) == ("osm", "ES")
    await _refreshed(db_conn, "osm", "ES", "2026-12-01")
    assert await due_refresh(db_conn, releases, countries) == ("overture", "BE")
    await _refreshed(db_conn, "overture", "BE", RELEASE)
    assert await due_refresh(db_conn, releases, countries) == ("osm", "BE")
    await _refreshed(db_conn, "osm", "BE", "2026-12-01")
    assert await due_refresh(db_conn, releases, countries) is None

    # A due country of the first source does not hold up an older one of the second.
    await _refreshed(db_conn, "overture", "ES", OLD, days_ago=5)
    await _refreshed(db_conn, "osm", "BE", "2026-11-01", days_ago=30)
    assert await due_refresh(db_conn, releases, countries) == ("osm", "BE")


async def test_due_refresh_puts_a_failed_country_last(db_conn: asyncpg.Connection) -> None:
    countries = ["ES", "BE", "BG"]
    overture = {"overture": RELEASE}
    await store_failure(db_conn, "overture", "ES", RELEASE, "no overture places found in ES")

    # A country whose refresh of this release failed lately is not due.
    assert await due_refresh(db_conn, overture, countries) == ("overture", "BE")
    await _refreshed(db_conn, "overture", "BE", RELEASE)
    await _refreshed(db_conn, "overture", "BG", RELEASE)
    assert await due_refresh(db_conn, overture, countries) is None
    # A failure of another release or source does not count.
    assert await due_refresh(db_conn, {"overture": NEXT}, countries) == ("overture", "ES")
    assert await due_refresh(db_conn, {"osm": RELEASE}, countries) == ("osm", "ES")

    # Once RETRY_AFTER has passed, it is due, after the countries that did not
    # fail, also when it was never refreshed and they were.
    await db_conn.execute("UPDATE place_refresh_failures SET failed_at = now() - interval '8 days'")
    await _refreshed(db_conn, "overture", "BE", OLD)
    assert await due_refresh(db_conn, overture, countries) == ("overture", "BE")
    await _refreshed(db_conn, "overture", "BE", RELEASE)
    assert await due_refresh(db_conn, overture, countries) == ("overture", "ES")


async def _request_retry(conn: asyncpg.Connection, country: str) -> None:
    """Request a retry of the failed overture refresh of *country*, as the dashboard does."""
    await conn.execute(
        "UPDATE place_refresh_failures SET retry_requested_at = now()"
        " WHERE source = 'overture' AND country = $1",
        country,
    )


async def test_due_refresh_puts_a_requested_retry_first(db_conn: asyncpg.Connection) -> None:
    countries = ["ES", "BE", "BG"]
    overture = {"overture": RELEASE}
    await _refreshed(db_conn, "overture", "BG", OLD, days_ago=30)
    await store_failure(db_conn, "overture", "BG", RELEASE, "first")
    await store_failure(db_conn, "overture", "ES", RELEASE, "second")
    await db_conn.execute("UPDATE place_refresh_failures SET failed_at = now() - interval '1 hour'")
    assert await due_refresh(db_conn, overture, countries) == ("overture", "BE")

    # Before a country never refreshed, the first requested first.
    await _request_retry(db_conn, "ES")
    await db_conn.execute(
        "UPDATE place_refresh_failures SET retry_requested_at = now() - interval '30 minutes'"
        " WHERE country = 'ES'"
    )
    await _request_retry(db_conn, "BG")
    assert await due_refresh(db_conn, overture, countries) == ("overture", "ES")
    assert await due_refresh(db_conn, overture, ["BG", "BE"]) == ("overture", "BG")
    # Of an older release, the retry refreshes the latest.
    assert await due_refresh(db_conn, {"overture": NEXT}, ["BE", "BG"]) == ("overture", "BG")
    # A country that has the release since is not due.
    await _refreshed(db_conn, "overture", "BG", NEXT)
    assert await due_refresh(db_conn, {"overture": NEXT}, ["BE", "BG"]) == ("overture", "BE")

    # A new failure forgets the request: the retry waits RETRY_AFTER again.
    await store_failure(db_conn, "overture", "ES", RELEASE, "third")
    assert (
        await db_conn.fetchval(
            "SELECT retry_requested_at FROM place_refresh_failures WHERE country = 'ES'"
        )
        is None
    )
    assert await due_refresh(db_conn, overture, ["ES", "BE"]) == ("overture", "BE")
    assert await due_refresh(db_conn, overture, ["ES"]) is None


async def test_store_refresh_forgets_the_failure(db_conn: asyncpg.Connection) -> None:
    await store_failure(db_conn, "overture", "es", "2026-10-21.0", "first")
    await store_failure(db_conn, "overture", "ES", RELEASE, "second")
    await store_failure(db_conn, "overture", "BE", RELEASE, "other")

    row = await db_conn.fetchrow(
        "SELECT release, error FROM place_refresh_failures WHERE country = 'ES'"
    )
    assert tuple(row) == (RELEASE, "second")

    await store_refresh(db_conn, "overture", "ES", RELEASE, 5)

    rows = await db_conn.fetch("SELECT country FROM place_refresh_failures")
    assert [r["country"] for r in rows] == ["BE"]


async def test_store_refresh_replaces_the_release_of_a_country(
    db_conn: asyncpg.Connection,
) -> None:
    await store_refresh(db_conn, "overture", "es", "2026-10-21.0", 3)
    await db_conn.execute("UPDATE place_refreshes SET refreshed_at = now() - interval '30 days'")

    await store_refresh(db_conn, "overture", "ES", RELEASE, 5)

    row = await db_conn.fetchrow("SELECT * FROM place_refreshes")
    assert (row["source"], row["country"], row["release"], row["places"]) == (
        "overture",
        "ES",
        RELEASE,
        5,
    )
    assert await db_conn.fetchval(
        "SELECT refreshed_at > now() - interval '1 hour' FROM place_refreshes"
    )


async def test_country_bbox_is_that_of_its_cities(db_conn: asyncpg.Connection) -> None:
    bbox = await country_bbox(db_conn, "bg")

    assert bbox is not None
    assert bbox.xmin < SOFIA[0] < bbox.xmax
    assert bbox.ymin < SOFIA[1] < bbox.ymax
    assert await country_bbox(db_conn, "PT") is None


# --- the Overture refresh -----------------------------------------------------------


async def _places(conn: asyncpg.Connection) -> list[str]:
    rows = await conn.fetch("SELECT source_id FROM places WHERE source = 'overture' ORDER BY 1")
    return [r["source_id"] for r in rows]


async def test_overture_refresh_stores_the_places_and_the_release(
    db_conn: asyncpg.Connection, releases: str
) -> None:
    refresh = await OvertureSource(releases).refresh(db_conn, "bg", RELEASE)

    assert (refresh.source, refresh.country, refresh.release, refresh.found) == (
        "overture",
        "BG",
        RELEASE,
        3,
    )
    assert refresh.places.created == 3
    assert refresh.places.websites.websites_created == 3
    assert await _places(db_conn) == ["gone", "kept", "linked"]
    assert (
        await db_conn.fetchval(
            "SELECT count(*) FROM places p JOIN cities c ON c.id = p.city_id WHERE c.slug = 'sofia'"
        )
        == 3
    )
    row = await db_conn.fetchrow("SELECT release, places FROM place_refreshes")
    assert tuple(row) == (RELEASE, 3)


async def test_overture_refresh_of_a_newer_release_deletes_the_places_not_found(
    db_conn: asyncpg.Connection, releases: str
) -> None:
    source = OvertureSource(releases)
    await source.refresh(db_conn, "BG", RELEASE)
    linked = await db_conn.fetchval(
        "UPDATE websites SET phorge_task_id = 7 WHERE url_key = 'linked-test.bg' RETURNING id"
    )

    refresh = await source.refresh(db_conn, "BG", NEXT)

    assert (refresh.places.created, refresh.places.updated, refresh.places.deleted) == (1, 1, 1)
    assert await _places(db_conn) == ["kept", "linked", "new"]
    websites = await db_conn.fetch("SELECT id, url_key FROM websites ORDER BY url_key")
    # The website of "gone" is deleted; the one with a Phorge task stays, with its place.
    assert [w["url_key"] for w in websites] == ["kept-test.bg", "linked-test.bg", "new-test.bg"]
    assert linked in {w["id"] for w in websites}
    assert await db_conn.fetchval("SELECT release FROM place_refreshes") == NEXT


async def test_failed_overture_refresh_changes_nothing(
    db_conn: asyncpg.Connection, releases: str, tmp_path: Path
) -> None:
    await OvertureSource(releases).refresh(db_conn, "BG", RELEASE)
    await insert_city(db_conn, "belgrade", 1_200_000, country="RS", lng=20.46, lat=44.81)

    # The release exists, but holds no place of the country.
    with pytest.raises(ValueError, match="no overture places found in RS"):
        await OvertureSource(releases).refresh(db_conn, "RS", RELEASE)
    # The release cannot be read.
    with pytest.raises(Exception, match="No files found"):
        await OvertureSource(str(tmp_path)).refresh(db_conn, "BG", NEXT)

    assert await _places(db_conn) == ["gone", "kept", "linked"]
    rows = await db_conn.fetch("SELECT country, release FROM place_refreshes")
    assert [tuple(r) for r in rows] == [("BG", RELEASE)]


async def test_overture_refresh_imports_the_cities_of_the_country_first(
    db_conn: asyncpg.Connection, releases: str
) -> None:
    """Spain has no cities: the refresh imports them from its release, then reads the places."""
    assert not await db_conn.fetchval("SELECT count(*) FROM cities WHERE country = 'ES'")

    refresh = await OvertureSource(releases).refresh(db_conn, "ES", RELEASE)

    cities = await db_conn.fetch("SELECT id, label FROM cities WHERE country = 'ES'")
    assert [c["label"] for c in cities] == ["Madrid"]
    assert (
        await db_conn.fetchval("SELECT cities_release FROM countries WHERE iso = 'ES'") == RELEASE
    )
    # The places in the bounding box of Madrid, each in Madrid.
    assert refresh.found == 6
    assert (
        await db_conn.fetchval(
            "SELECT count(*) FROM places WHERE country = 'ES' AND city_id = $1", cities[0]["id"]
        )
        == 6
    )


async def test_overture_refresh_of_a_country_without_cities_in_the_release_reads_nothing(
    db_conn: asyncpg.Connection, releases: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _read(*args: object) -> None:
        raise AssertionError("read without a bbox")

    monkeypatch.setattr(sources, "fetch_overture_places", _read)

    with pytest.raises(ValueError, match=f"PT has no cities in Overture release {RELEASE}"):
        await OvertureSource(releases).refresh(db_conn, "pt", RELEASE)

    assert not await db_conn.fetchval("SELECT count(*) FROM place_refreshes")


# --- the OpenStreetMap refresh ------------------------------------------------------

MONTH = "2026-12"
NEXT_MONTH = "2027-01"


@pytest.fixture
def download_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The directory of the downloads of the OpenStreetMap refresh."""
    directory = tmp_path / "downloads"
    directory.mkdir()
    monkeypatch.setattr(settings, "osm_download_dir", str(directory))
    return directory


@pytest.fixture
async def bulgaria(db_conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    """The area of Bulgaria, as the import of its cities stores it: 1 degree around Sofia.

    A refresh of a country with an area imports no cities: it never asks for
    the latest Overture release.
    """
    await set_country_geometry(db_conn, "BG", SOFIA[0], SOFIA[1], 0.5)

    async def _latest() -> str:
        raise AssertionError("the cities of a country with an area are imported")

    monkeypatch.setattr(cities, "latest_release", _latest)


def _osm_client(
    extracts: Mapping[str, Path], requests: list[str] | None = None
) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(geofabrik(extracts, requests)))


def _sofia(id: int, **tags: str) -> OsmNode:
    """An agency node in Sofia with its own website."""
    return agency(
        id, SOFIA[0], SOFIA[1], name=f"Agency {id}", website=f"https://{id}-test.bg/", **tags
    )


async def _osm_places(conn: asyncpg.Connection) -> list[str]:
    rows = await conn.fetch("SELECT source_id FROM places WHERE source = 'osm' ORDER BY 1")
    return [r["source_id"] for r in rows]


async def test_osm_refresh_stores_the_places_and_the_release(
    db_conn: asyncpg.Connection, tmp_path: Path, download_dir: Path, bulgaria: None
) -> None:
    extract = write_extract(
        tmp_path / "bg.osm.pbf",
        [
            _sofia(1),
            agency(2, SOFIA[0], SOFIA[1], name="Without a website"),
            OsmNode(3, SOFIA[0] - 0.01, SOFIA[1] - 0.01),
            OsmNode(4, SOFIA[0] + 0.01, SOFIA[1] + 0.01),
            # Outside Bulgaria: left out.
            agency(5, 10.0, 50.0, website="https://far-test.bg/"),
        ],
        ways=[OsmWay(10, [3, 4], {"shop": "estate_agent", "website": "https://way-test.bg"})],
    )
    requests: list[str] = []

    async with _osm_client({"BG": extract}, requests) as client:
        refresh = await OsmSource(client).refresh(db_conn, "bg", MONTH)

    assert (refresh.source, refresh.country, refresh.release, refresh.found) == (
        "osm",
        "BG",
        MONTH,
        3,
    )
    assert refresh.places.created == 3
    assert refresh.places.websites.websites_created == 2
    assert await _osm_places(db_conn) == ["n1", "n2", "w10"]
    rows = await db_conn.fetch(
        """
        SELECT p.source_id, w.url_key, c.slug FROM places p
        JOIN cities c ON c.id = p.city_id
        LEFT JOIN websites w ON w.url_key = p.url_key
        WHERE p.source = 'osm' ORDER BY 1
        """
    )
    assert [tuple(r) for r in rows] == [
        ("n1", "1-test.bg", "sofia"),
        ("n2", None, "sofia"),
        ("w10", "way-test.bg", "sofia"),
    ]
    row = await db_conn.fetchrow("SELECT source, release, places FROM place_refreshes")
    assert tuple(row) == ("osm", MONTH, 3)
    # The extract is downloaded, then deleted.
    assert requests[-1].endswith("bg-latest.osm.pbf")
    assert list(download_dir.iterdir()) == []


async def test_osm_refresh_keeps_the_places_inside_the_country(
    db_conn: asyncpg.Connection, tmp_path: Path, download_dir: Path, bulgaria: None
) -> None:
    """A place inside the area of the country gets its city as an Overture place does.

    A place outside the area, or without coordinates, is left out.
    """
    extract = write_extract(
        tmp_path / "bg.osm.pbf",
        [
            _sofia(1),
            # About 2.5 km outside the area of Sofia: the nearest city.
            agency(2, SOFIA[0] + 0.08, SOFIA[1], name="Near Sofia"),
            # About 33 km from Sofia: no city.
            agency(3, SOFIA[0] + 0.4, SOFIA[1], name="In the country"),
            # Outside the area of Bulgaria, whatever its address says.
            agency(4, SOFIA[0] + 0.6, SOFIA[1], name="Across the border", addr__country="BG"),
        ],
        # Its nodes are outside the extract: it has no coordinates.
        ways=[OsmWay(10, [98, 99], {"office": "estate_agent"})],
    )

    async with _osm_client({"BG": extract}) as client:
        refresh = await OsmSource(client).refresh(db_conn, "BG", MONTH)

    assert (refresh.found, refresh.places.created, refresh.places.outside) == (3, 3, 2)
    rows = await db_conn.fetch(
        """
        SELECT p.source_id, c.slug FROM places p LEFT JOIN cities c ON c.id = p.city_id
        WHERE p.source = 'osm' ORDER BY 1
        """
    )
    assert [tuple(r) for r in rows] == [("n1", "sofia"), ("n2", "sofia"), ("n3", None)]
    assert await db_conn.fetchval("SELECT places FROM place_refreshes") == 3


async def test_osm_refresh_of_places_outside_the_country_changes_nothing(
    db_conn: asyncpg.Connection, tmp_path: Path, download_dir: Path, bulgaria: None
) -> None:
    extract = write_extract(tmp_path / "bg.osm.pbf", [_sofia(1)])
    async with _osm_client({"BG": extract}) as client:
        await OsmSource(client).refresh(db_conn, "BG", MONTH)
    write_extract(extract, [agency(2, SOFIA[0] + 0.6, SOFIA[1], name="Across the border")])

    async with _osm_client({"BG": extract}) as client:
        with pytest.raises(ValueError, match="no osm places found inside BG"):
            await OsmSource(client).refresh(db_conn, "BG", NEXT_MONTH)

    assert await _osm_places(db_conn) == ["n1"]
    assert await db_conn.fetchval("SELECT release FROM place_refreshes") == MONTH


async def test_osm_refresh_of_a_new_month_deletes_the_places_not_found(
    db_conn: asyncpg.Connection, tmp_path: Path, download_dir: Path, bulgaria: None
) -> None:
    extract = tmp_path / "bg.osm.pbf"
    async with _osm_client({"BG": extract}) as client:
        source = OsmSource(client)
        write_extract(extract, [_sofia(1), _sofia(2)])
        await source.refresh(db_conn, "BG", MONTH)
        write_extract(extract, [_sofia(2), _sofia(3)])

        refresh = await source.refresh(db_conn, "BG", NEXT_MONTH)

    assert (refresh.places.created, refresh.places.updated, refresh.places.deleted) == (1, 1, 1)
    assert await _osm_places(db_conn) == ["n2", "n3"]
    assert await db_conn.fetchval("SELECT release FROM place_refreshes") == NEXT_MONTH
    assert not await db_conn.fetchval("SELECT count(*) FROM websites WHERE url_key = '1-test.bg'")


async def test_osm_refresh_of_a_country_without_an_area_imports_it_first(
    db_conn: asyncpg.Connection,
    tmp_path: Path,
    download_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bulgaria has no area: its cities and area come from the latest Overture release.

    This is the state after a migration that clears ``cities_release``, when
    Bulgaria already has the latest Overture places.
    """
    monkeypatch.setattr(cities, "latest_release", lambda: _release(RELEASE))
    releases = write_localities_release(
        tmp_path / "overture",
        RELEASE,
        [
            OvertureLocality("div-sofia", "Sofia", SOFIA[0], SOFIA[1], country="BG"),
            OvertureLocality(
                "div-bg", "Bulgaria", SOFIA[0], SOFIA[1], country="BG", half=0.5, subtype="country"
            ),
        ],
    )
    extract = write_extract(
        tmp_path / "bg.osm.pbf",
        [_sofia(1), agency(2, SOFIA[0] + 0.6, SOFIA[1], name="Across the border")],
    )

    async with _osm_client({"BG": extract}) as client:
        refresh = await OsmSource(client, str(releases)).refresh(db_conn, "BG", MONTH)

    country = await db_conn.fetchrow(
        "SELECT cities_release, geometry IS NOT NULL AS has_area FROM countries WHERE iso = 'BG'"
    )
    assert tuple(country) == (RELEASE, True)
    assert (refresh.found, refresh.places.outside) == (1, 1)
    rows = await db_conn.fetch(
        "SELECT p.source_id, c.slug FROM places p JOIN cities c ON c.id = p.city_id"
        " WHERE p.source = 'osm'"
    )
    assert [tuple(r) for r in rows] == [("n1", "sofia")]


async def test_osm_refresh_of_a_country_without_an_area_in_overture_downloads_nothing(
    db_conn: asyncpg.Connection,
    tmp_path: Path,
    download_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    releases: str,
) -> None:
    monkeypatch.setattr(cities, "latest_release", lambda: _release(RELEASE))
    requests: list[str] = []
    extract = write_extract(tmp_path / "pt.osm.pbf", [agency(1, -9.14, 38.72)])

    async with _osm_client({"PT": extract}, requests) as client:
        with pytest.raises(ValueError, match=f"Overture release {RELEASE} has no area of PT"):
            await OsmSource(client, releases).refresh(db_conn, "pt", MONTH)

    assert requests == []
    assert not await db_conn.fetchval("SELECT count(*) FROM place_refreshes")


async def test_failed_osm_refresh_changes_nothing_and_deletes_the_download(
    db_conn: asyncpg.Connection, tmp_path: Path, download_dir: Path, bulgaria: None
) -> None:
    extract = write_extract(tmp_path / "bg.osm.pbf", [_sofia(1)])
    async with _osm_client({"BG": extract}) as client:
        await OsmSource(client).refresh(db_conn, "BG", MONTH)
    await insert_city(db_conn, "belgrade", 1_200_000, country="RS", lng=20.46, lat=44.81)
    await set_country_geometry(db_conn, "RS", 20.46, 44.81, 1.0)

    async with _osm_client({"BG": extract}) as client:
        # Geofabrik has no extract of Serbia.
        with pytest.raises(ValueError, match="Geofabrik has no extract of RS"):
            await OsmSource(client).refresh(db_conn, "RS", MONTH)
    # The extract is not an .osm.pbf file.
    extract.write_bytes(b"not an extract")
    async with _osm_client({"BG": extract}) as client:
        with pytest.raises(RuntimeError):
            await OsmSource(client).refresh(db_conn, "BG", NEXT_MONTH)
    # The extract holds no agency.
    write_extract(extract, [OsmNode(1, SOFIA[0], SOFIA[1])])
    async with _osm_client({"BG": extract}) as client:
        with pytest.raises(ValueError, match="no osm places found in BG"):
            await OsmSource(client).refresh(db_conn, "BG", NEXT_MONTH)

    assert await _osm_places(db_conn) == ["n1"]
    rows = await db_conn.fetch("SELECT country, release FROM place_refreshes")
    assert [tuple(r) for r in rows] == [("BG", MONTH)]
    assert list(download_dir.iterdir()) == []


async def test_osm_refresh_downloads_to_the_temporary_directory_by_default(
    db_conn: asyncpg.Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bulgaria: None,
) -> None:
    temporary = tmp_path / "tmp"
    temporary.mkdir()
    monkeypatch.setattr(settings, "osm_download_dir", "")
    monkeypatch.setattr(tempfile, "tempdir", str(temporary))
    downloads: list[Path] = []

    async def download(client: httpx.AsyncClient, url: str, path: Path) -> int:
        downloads.append(path)
        return await download_extract(client, url, path)

    monkeypatch.setattr(sources, "download_extract", download)
    extract = write_extract(tmp_path / "bg.osm.pbf", [_sofia(1)])

    async with _osm_client({"BG": extract}) as client:
        await OsmSource(client).refresh(db_conn, "BG", MONTH)

    [path] = downloads
    assert path.parent.parent == temporary
    assert path.parent.name.startswith("agency-audit-osm-")
    assert list(temporary.iterdir()) == []


async def test_osm_client_follows_redirects() -> None:
    """Geofabrik answers the ``-latest`` extract with a 307 redirect to the dated file."""
    async with OsmSource()._client() as client:
        assert client.follow_redirects


async def test_osm_latest_release_is_the_month() -> None:
    assert await OsmSource().latest_release() == datetime.now(UTC).strftime("%Y-%m")


# --- the refresh of one country by every source ---------------------------------


class _Source:
    """A discovery source on *release* whose refresh finds no places.

    With *error*, the refresh fails; with *release_error*, its latest release
    cannot be read.
    """

    def __init__(
        self,
        name: str,
        release: str = RELEASE,
        error: str | None = None,
        release_error: str | None = None,
    ) -> None:
        self.name = name
        self.release = release
        self.error = error
        self.release_error = release_error

    async def latest_release(self) -> str:
        if self.release_error is not None:
            raise OSError(self.release_error)
        return self.release

    async def refresh(self, conn: asyncpg.Connection, country: str, release: str) -> SourceRefresh:
        if self.error is not None:
            raise ValueError(self.error)
        await store_refresh(conn, self.name, country, release, 0)
        return SourceRefresh(
            self.name, country, release, 0, PlaceRefresh(0, 0, 0, RebuildResult(0, 0, 0, 0, 0))
        )


def _configure(monkeypatch: pytest.MonkeyPatch, *configured: _Source | OvertureSource) -> None:
    monkeypatch.setattr(settings, "discovery_sources", [s.name for s in configured])
    for source in configured:
        monkeypatch.setitem(SOURCES, source.name, lambda source=source: source)


async def test_refresh_country_refreshes_each_source_without_its_latest_release(
    pool_conn: asyncpg.Connection, releases: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agency_audit.db import get_pool

    monkeypatch.setattr(cities, "latest_release", lambda: _release(RELEASE))
    _configure(
        monkeypatch,
        OvertureSource(releases),
        _Source("current"),
        _Source("newer"),
        _Source("unknown", release_error="catalog down"),
    )
    await store_refresh(pool_conn, "current", "BG", RELEASE, 0)
    await store_refresh(pool_conn, "newer", "BG", NEXT, 0)
    pool = await get_pool()

    result = await refresh_country(pool, "bg")

    assert result.country == "BG"
    assert [r.source for r in result.refreshed] == ["overture"]
    assert (result.found, result.websites_created) == (3, 3)
    assert result.current == ["current", "newer"]
    assert result.errors == ["latest unknown release unknown: catalog down"]
    assert await _places(pool_conn) == ["gone", "kept", "linked"]

    again = await refresh_country(pool, "BG")

    assert (again.refreshed, again.found) == ([], 0)
    assert again.current == ["overture", "current", "newer"]


async def test_refresh_country_stores_a_failed_refresh_and_goes_on(
    pool_conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agency_audit.db import get_pool

    _configure(monkeypatch, _Source("broken", error="no places"), _Source("fine"))
    pool = await get_pool()

    result = await refresh_country(pool, "BG")

    assert [r.source for r in result.refreshed] == ["fine"]
    assert result.errors == [f"broken refresh of BG from {RELEASE} failed: no places"]
    failure = await pool_conn.fetchrow(
        "SELECT source, country, release, error FROM place_refresh_failures"
    )
    assert tuple(failure) == ("broken", "BG", RELEASE, "no places")
    # Unlike the tick, a failed refresh is tried again at once.
    retried = await refresh_country(pool, "BG")
    assert retried.errors == result.errors
    assert retried.current == ["fine"]


async def _release(name: str) -> str:
    return name


# --- the registry -----------------------------------------------------------------


def test_overture_and_osm_are_registered_sources() -> None:
    assert SOURCES["overture"]().name == "overture"
    assert SOURCES["osm"]().name == "osm"


def test_configured_sources_skip_an_unknown_name(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(settings, "discovery_sources", ["overture", "missing"])

    sources = configured_sources()

    assert [s.name for s in sources] == ["overture"]
    assert "Discovery source 'missing' is not available" in caplog.text


def test_discovery_sources_default_to_overture_and_osm(cd_tmp_path: Path) -> None:
    from agency_audit.config import Settings

    assert Settings().discovery_sources == ["overture", "osm"]
    assert Settings().osm_download_dir == ""


async def test_overture_latest_release_reads_the_stac_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agency_audit import cities

    async def _latest() -> str:
        return NEXT

    monkeypatch.setattr(cities, "latest_release", _latest)

    assert await OvertureSource().latest_release() == NEXT

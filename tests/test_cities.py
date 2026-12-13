"""Tests for agency_audit.cities: Overture localities as cities, and the city of a place.

The Overture reads run against a local release directory laid out as the S3
bucket is (``{release}/theme=divisions/type=…/*.parquet``), written by DuckDB;
the database tests use the real database.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from pathlib import Path
from urllib.parse import parse_qs

import asyncpg
import httpx
import pytest
from typer.testing import CliRunner

from agency_audit.cities import (
    Locality,
    StoredCities,
    assign_place_cities,
    check_release,
    connect_duckdb,
    ensure_cities,
    fetch_divisions,
    fetch_populations,
    import_cities,
    latest_release,
    locate,
    store_localities,
    unique_slugs,
    wikidata_client,
    within,
)
from agency_audit.cli import app
from agency_audit.config import settings
from tests.db_helpers import insert_city, square_wkb
from tests.overture_helpers import OvertureLocality, write_localities_release

RELEASE = "2026-11-18.0"


def test_connect_duckdb_limits_memory_and_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "duckdb_memory_limit", "2GiB")
    monkeypatch.setattr(settings, "duckdb_threads", 2)

    con = connect_duckdb()
    try:
        limits = con.execute(
            "SELECT current_setting('memory_limit'), current_setting('threads')"
        ).fetchone()
    finally:
        con.close()

    assert limits == ("2.0 GiB", 2)


def _square_wkt(lng: float, lat: float, half: float) -> str:
    x0, y0, x1, y1 = lng - half, lat - half, lng + half, lat + half
    return f"POLYGON(({x0} {y0}, {x1} {y0}, {x1} {y1}, {x0} {y1}, {x0} {y0}))"


def _write_release(root: Path) -> Path:
    """Write a small Overture divisions release under *root*; return *root*.

    Madrid has a land area and a larger territorial one; Pinto has its name on
    the division only; the county, the Portuguese locality and the nameless
    locality are left out; Aranjuez has no division row.  Spain has a land
    area and a territorial one east of it, Portugal a land area; Belgium has
    none.
    """
    divisions = root / RELEASE / "theme=divisions"
    (divisions / "type=division_area").mkdir(parents=True)
    (divisions / "type=division").mkdir(parents=True)
    areas = [
        # id, division_id, name, country, subtype, is_land, wkt
        ("area-1", "div-madrid", "Madrid", "ES", "locality", True, _square_wkt(-3.7, 40.4, 0.1)),
        ("area-2", "div-madrid", "Madrid", "ES", "locality", False, _square_wkt(-3.7, 40.4, 0.5)),
        ("area-3", "div-getafe", "Getafe", "ES", "locality", True, _square_wkt(-3.73, 40.3, 0.03)),
        ("area-4", "div-pinto", None, "ES", "locality", True, _square_wkt(-3.7, 40.24, 0.02)),
        ("area-5", "div-county", "Comunidad", "ES", "county", True, _square_wkt(-3.7, 40.4, 1)),
        ("area-6", "div-lisboa", "Lisboa", "PT", "locality", True, _square_wkt(-9.1, 38.7, 0.1)),
        (
            "area-7",
            "div-aranjuez",
            "Aranjuez",
            "ES",
            "locality",
            True,
            _square_wkt(-3.6, 40.0, 0.05),
        ),
        ("area-8", "div-nameless", None, "ES", "locality", True, _square_wkt(-3.0, 40.0, 0.01)),
        ("area-9", "country-es", "España", "ES", "country", True, _square_wkt(-3.7, 40.2, 2)),
        ("area-10", "country-es", "España", "ES", "country", False, _square_wkt(-1, 40.2, 1)),
        ("area-11", "country-pt", "Portugal", "PT", "country", True, _square_wkt(-8.5, 39.5, 1)),
    ]
    divisions_rows = [
        # id, name, country, subtype, population, wikidata, class
        ("div-madrid", "Madrid", "ES", "locality", 3477497, "Q2807", "city"),
        ("div-getafe", "Getafe", "ES", "locality", 185180, "Q8807", "city"),
        ("div-pinto", "Pinto", "ES", "locality", 53000, None, "town"),
        ("div-county", "Comunidad", "ES", "county", 7000000, "Q5756", None),
        ("div-lisboa", "Lisboa", "PT", "locality", 545000, "Q597", "city"),
        ("div-nameless", None, "ES", "locality", None, None, "hamlet"),
    ]
    con = connect_duckdb()
    try:
        con.execute(
            "CREATE TABLE area (id TEXT, division_id TEXT, name TEXT, country TEXT, "
            "subtype TEXT, is_land BOOLEAN, wkt TEXT)"
        )
        con.executemany("INSERT INTO area VALUES (?, ?, ?, ?, ?, ?, ?)", areas)
        con.execute(
            "CREATE TABLE division (id TEXT, name TEXT, country TEXT, subtype TEXT, "
            "population INTEGER, wikidata TEXT, class TEXT)"
        )
        con.executemany("INSERT INTO division VALUES (?, ?, ?, ?, ?, ?, ?)", divisions_rows)
        con.execute(
            f"""
            COPY (SELECT id, division_id, {{'primary': name}} AS names, country, subtype,
                         is_land, ST_GeomFromText(wkt) AS geometry
                  FROM area)
            TO '{divisions}/type=division_area/part-0.parquet'
            """
        )
        con.execute(
            f"""
            COPY (SELECT id, {{'primary': name}} AS names, country, subtype, population,
                         wikidata, class, ST_GeomFromText('POINT(0 0)') AS geometry
                  FROM division)
            TO '{divisions}/type=division/part-0.parquet'
            """
        )
    finally:
        con.close()
    return root


@pytest.fixture(scope="module")
def releases(tmp_path_factory: pytest.TempPathFactory) -> str:
    return str(_write_release(tmp_path_factory.mktemp("overture")))


def _locality(
    division_id: str,
    label: str,
    population: int | None = None,
    *,
    lng: float = 0.0,
    lat: float = 0.0,
    half: float = 0.05,
    division_class: str | None = "town",
) -> Locality:
    return Locality(
        division_id=division_id,
        label=label,
        population=population,
        wikidata=None,
        division_class=division_class,
        geometry=square_wkb(lng, lat, half),
        bbox_xmin=lng - half,
        bbox_ymin=lat - half,
        bbox_xmax=lng + half,
        bbox_ymax=lat + half,
    )


async def _place(
    conn: asyncpg.Connection,
    source_id: str,
    lng: float | None,
    lat: float | None,
    city_id: int | None = None,
) -> int:
    place_id: int = await conn.fetchval(
        "INSERT INTO places (source, source_id, url, url_key, lng, lat, city_id) "
        "VALUES ('overture', $1, 'https://' || $1 || '.example.com/', $1 || '.example.com', "
        "$2, $3, $4) RETURNING id",
        source_id,
        lng,
        lat,
        city_id,
    )
    return place_id


async def _city_of(conn: asyncpg.Connection, place_id: int) -> int | None:
    city_id: int | None = await conn.fetchval("SELECT city_id FROM places WHERE id = $1", place_id)
    return city_id


# ---------------------------------------------------------------------------
# Reading Overture
# ---------------------------------------------------------------------------


class TestFetchDivisions:
    def test_reads_the_localities_with_an_area_of_the_country(self, releases: str) -> None:
        localities = fetch_divisions("es", RELEASE, releases).localities

        assert [loc.division_id for loc in localities] == [
            "div-aranjuez",
            "div-getafe",
            "div-madrid",
            "div-pinto",
        ]

    def test_takes_population_wikidata_and_class_from_the_division(self, releases: str) -> None:
        madrid = next(
            loc
            for loc in fetch_divisions("ES", RELEASE, releases).localities
            if loc.label == "Madrid"
        )

        assert madrid.population == 3477497
        assert madrid.wikidata == "Q2807"
        assert madrid.division_class == "city"

    def test_keeps_the_land_area_of_a_division(self, releases: str) -> None:
        madrid = next(
            loc
            for loc in fetch_divisions("ES", RELEASE, releases).localities
            if loc.label == "Madrid"
        )

        assert (madrid.bbox_xmin, madrid.bbox_ymin) == pytest.approx((-3.8, 40.3))
        assert (madrid.bbox_xmax, madrid.bbox_ymax) == pytest.approx((-3.6, 40.5))
        assert madrid.geometry[:1] in (b"\x00", b"\x01")  # WKB byte order mark

    def test_name_falls_back_to_the_division(self, releases: str) -> None:
        pinto = next(
            loc
            for loc in fetch_divisions("ES", RELEASE, releases).localities
            if loc.division_id == "div-pinto"
        )

        assert pinto.label == "Pinto"

    def test_locality_without_division_row_has_no_population(self, releases: str) -> None:
        aranjuez = next(
            loc
            for loc in fetch_divisions("ES", RELEASE, releases).localities
            if loc.label == "Aranjuez"
        )

        assert aranjuez.population is None
        assert aranjuez.wikidata is None
        assert aranjuez.division_class is None

    def test_area_of_the_country_joins_its_land_and_territorial_areas(self, releases: str) -> None:
        geometry = fetch_divisions("ES", RELEASE, releases).geometry
        assert geometry is not None
        points = [
            (1, -3.7, 40.2),  # on land
            (2, -0.5, 40.2),  # in the territorial waters only
            (3, -9.1, 38.7),  # in Portugal
        ]

        assert within(points, geometry) == {1, 2}

    def test_country_without_an_area_has_none(self, releases: str) -> None:
        assert fetch_divisions("BE", RELEASE, releases).geometry is None


async def test_latest_release_reads_the_stac_catalog() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://stac.overturemaps.org/catalog.json"
        return httpx.Response(200, json={"type": "Catalog", "latest": "2026-12-16.0"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await latest_release(client) == "2026-12-16.0"


async def test_latest_release_refuses_a_release_of_another_form() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"latest": "2026-12-16.0/x', 'y"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ValueError, match="Not an Overture release name"):
            await latest_release(client)


@pytest.mark.parametrize("release", ["2026-11-18.0", "2026-11-18.12"])
def test_check_release_accepts_a_release_name(release: str) -> None:
    assert check_release(release) == release


@pytest.mark.parametrize(
    "release", ["", "latest", "2026-11-18", "2026-11-18.0'", "../2026-11-18.0", "2026-11-18.0/x"]
)
def test_check_release_refuses_anything_else(release: str) -> None:
    with pytest.raises(ValueError, match="Not an Overture release name"):
        check_release(release)


def test_fetch_divisions_refuses_a_release_with_a_quote(releases: str) -> None:
    with pytest.raises(ValueError, match="Not an Overture release name"):
        fetch_divisions("ES", "2026-11-18.0' --", releases)


# ---------------------------------------------------------------------------
# Slugs
# ---------------------------------------------------------------------------


class TestUniqueSlugs:
    def test_most_populous_locality_of_a_name_takes_the_plain_slug(self) -> None:
        slugs = unique_slugs(
            [
                _locality("d-1", "San Juan", 900),
                _locality("d-2", "San Juan", 25000),
                _locality("d-3", "San Juan"),
            ]
        )

        assert slugs == {"d-2": "san-juan", "d-1": "san-juan-2", "d-3": "san-juan-3"}

    def test_numbered_slug_never_takes_a_real_one(self) -> None:
        slugs = unique_slugs(
            [
                _locality("d-1", "Foo 2", 3000),
                _locality("d-2", "Foo", 2000),
                _locality("d-3", "Foo", 1000),
            ]
        )

        assert slugs == {"d-1": "foo-2", "d-2": "foo", "d-3": "foo-3"}

    def test_name_without_letters_gets_a_slug(self) -> None:
        assert unique_slugs([_locality("d-1", "!!!")]) == {"d-1": "locality"}


# ---------------------------------------------------------------------------
# Storing localities
# ---------------------------------------------------------------------------


class TestStoreLocalities:
    async def test_creates_the_cities(self, db_conn: asyncpg.Connection) -> None:
        stored = await store_localities(
            db_conn, "es", [_locality("d-1", "Getafe", 185180), _locality("d-2", "Pinto")]
        )

        assert stored == StoredCities(created=2)
        rows = await db_conn.fetch(
            "SELECT division_id, label, slug, population, division_class, bbox_xmin "
            "FROM cities WHERE country = 'ES' ORDER BY division_id"
        )
        assert [tuple(r) for r in rows] == [
            ("d-1", "Getafe", "getafe", 185180, "town", -0.05),
            ("d-2", "Pinto", "pinto", None, "town", -0.05),
        ]

    async def test_city_keeps_its_id(self, db_conn: asyncpg.Connection) -> None:
        await store_localities(db_conn, "ES", [_locality("d-1", "Getafe", 185180)])
        city_id = await db_conn.fetchval("SELECT id FROM cities WHERE division_id = 'd-1'")

        stored = await store_localities(db_conn, "ES", [_locality("d-1", "Getafe", 190000)])

        assert stored == StoredCities(updated=1)
        row = await db_conn.fetchrow("SELECT id, population FROM cities WHERE division_id = 'd-1'")
        assert tuple(row) == (city_id, 190000)

    async def test_deletes_the_cities_no_longer_there(self, db_conn: asyncpg.Connection) -> None:
        await store_localities(
            db_conn, "ES", [_locality("d-1", "Getafe"), _locality("d-2", "Pinto")]
        )
        pinto = await db_conn.fetchval("SELECT id FROM cities WHERE division_id = 'd-2'")
        place = await _place(db_conn, "in-pinto", None, None, pinto)

        stored = await store_localities(db_conn, "ES", [_locality("d-1", "Getafe")])

        assert stored == StoredCities(updated=1, deleted=1)
        assert await db_conn.fetchval("SELECT count(*) FROM cities WHERE country = 'ES'") == 1
        assert await _city_of(db_conn, place) is None

    async def test_leaves_the_cities_of_other_countries(self, db_conn: asyncpg.Connection) -> None:
        bg_cities = await db_conn.fetchval("SELECT count(*) FROM cities WHERE country = 'BG'")

        await store_localities(db_conn, "ES", [_locality("d-1", "Getafe")])

        assert (
            await db_conn.fetchval("SELECT count(*) FROM cities WHERE country = 'BG'") == bg_cities
        )

    async def test_slugs_can_move_between_cities(self, db_conn: asyncpg.Connection) -> None:
        await store_localities(
            db_conn, "ES", [_locality("d-1", "San Juan", 2000), _locality("d-2", "San Juan", 1000)]
        )

        await store_localities(
            db_conn, "ES", [_locality("d-1", "San Juan", 1000), _locality("d-2", "San Juan", 2000)]
        )

        rows = await db_conn.fetch(
            "SELECT division_id, slug FROM cities WHERE country = 'ES' ORDER BY division_id"
        )
        assert [tuple(r) for r in rows] == [("d-1", "san-juan-2"), ("d-2", "san-juan")]

    async def test_no_locality_changes_nothing(self, db_conn: asyncpg.Connection) -> None:
        before = await db_conn.fetchval("SELECT count(*) FROM cities WHERE country = 'BG'")

        assert await store_localities(db_conn, "BG", []) == StoredCities()

        assert await db_conn.fetchval("SELECT count(*) FROM cities WHERE country = 'BG'") == before


# ---------------------------------------------------------------------------
# The city of a place
# ---------------------------------------------------------------------------


def test_within_keeps_the_points_inside_the_area() -> None:
    area = square_wkb(23.32, 42.70, 0.5)

    assert within([(1, 23.32, 42.70), (2, 24.0, 42.70)], area) == {1}
    assert within([], area) == set()


class TestLocate:
    def test_point_gets_the_area_that_contains_it(self) -> None:
        areas = [(1, square_wkb(0, 0, 1), True), (2, square_wkb(5, 5, 1), True)]

        assert locate([(10, 0.5, 0.5), (11, 5.2, 4.9), (12, 3, 3)], areas) == {10: 1, 11: 2}

    def test_preferred_area_comes_before_a_smaller_one(self) -> None:
        """A city comes before a district inside it that Overture files as a locality."""
        areas = [(1, square_wkb(0, 0, 0.1), False), (2, square_wkb(0, 0, 1), True)]

        assert locate([(10, 0.01, 0.01)], areas) == {10: 2}

    def test_smallest_area_comes_first(self) -> None:
        areas = [(1, square_wkb(0, 0, 1), True), (2, square_wkb(0, 0, 0.1), True)]

        assert locate([(10, 0.01, 0.01)], areas) == {10: 2}

    def test_point_outside_every_area_gets_the_nearest_within_20_km(self) -> None:
        """An agency on a pier belongs to the city whose area ends at the coastline."""
        # Two cities on the coast; 0.001 degree of latitude is 111 m.
        areas = [
            (1, square_wkb(-4.88, 36.51, 0.02), True),
            (2, square_wkb(-4.42, 36.72, 0.02), True),
        ]
        points = [
            (10, -4.88, 36.489),  # 111 m south of area 1
            (11, -4.88, 36.33),  # 17.8 km south of it
            (12, -4.88, 36.29),  # 22.2 km south of it
        ]

        assert locate(points, areas) == {10: 1, 11: 1}

    def test_preferred_area_comes_first_of_those_equally_near(self) -> None:
        """A city and a region around it end at the same coastline."""
        areas = [
            (1, square_wkb(-4.88, 36.60, 0.10), False),
            (2, square_wkb(-4.88, 36.52, 0.02), True),
            (3, square_wkb(-4.88, 36.53, 0.03), True),
        ]

        assert locate([(10, -4.88, 36.495)], areas) == {10: 2}

    def test_nearest_area_comes_before_a_preferred_one_farther_away(self) -> None:
        areas = [
            (1, square_wkb(-4.88, 36.52, 0.02), False),
            (2, square_wkb(-4.88, 36.40, 0.02), True),
        ]

        # 555 m from area 1, 8.3 km from area 2.
        assert locate([(10, -4.88, 36.495)], areas) == {10: 1}

    def test_nothing_to_locate(self) -> None:
        assert locate([], [(1, square_wkb(0, 0, 1), True)]) == {}
        assert locate([(10, 0.0, 0.0)], []) == {}


class TestAssignPlaceCities:
    async def test_place_gets_the_city_that_contains_it(self, db_conn: asyncpg.Connection) -> None:
        getafe = await insert_city(db_conn, "getafe", 185180, country="ES", lng=-3.73, lat=40.3)
        pinto = await insert_city(db_conn, "pinto", 53000, country="ES", lng=-3.6, lat=40.24)
        in_getafe = await _place(db_conn, "getafe-agency", -3.72, 40.31)
        moved = await _place(db_conn, "moved-agency", -3.61, 40.25, getafe)

        changed = await assign_place_cities(db_conn, "es")

        assert changed == 2
        assert await _city_of(db_conn, in_getafe) == getafe
        assert await _city_of(db_conn, moved) == pinto

    async def test_place_outside_every_city_gets_the_nearest_city(
        self, db_conn: asyncpg.Connection
    ) -> None:
        getafe = await insert_city(db_conn, "getafe", 185180, country="ES", lng=-3.73, lat=40.3)
        pinto = await insert_city(db_conn, "pinto", 53000, country="ES", lng=-3.6, lat=40.24)
        # 0.85 km west of Pinto, 1.7 km east of Getafe.
        between = await _place(db_conn, "between", -3.66, 40.27, getafe)

        assert await assign_place_cities(db_conn, "ES") == 1

        assert await _city_of(db_conn, between) == pinto

    async def test_place_far_from_every_city_loses_its_city(
        self, db_conn: asyncpg.Connection
    ) -> None:
        getafe = await insert_city(db_conn, "getafe", 185180, country="ES", lng=-3.73, lat=40.3)
        await insert_city(db_conn, "pinto", 53000, country="ES", lng=-3.6, lat=40.24)
        await insert_city(db_conn, "toledo", 86000, country="ES", lng=-4.02, lat=39.86)
        # More than 30 km from Pinto and from Toledo, inside the bounding box of the cities.
        far = await _place(db_conn, "far", -3.6, 39.9, getafe)

        assert await assign_place_cities(db_conn, "ES") == 1

        assert await _city_of(db_conn, far) is None

    async def test_places_without_coordinates_or_abroad_are_left(
        self, db_conn: asyncpg.Connection
    ) -> None:
        getafe = await insert_city(db_conn, "getafe", 185180, country="ES", lng=-3.73, lat=40.3)
        sofia = await db_conn.fetchval("SELECT id FROM cities WHERE slug = 'sofia'")
        no_coordinates = await _place(db_conn, "no-coordinates", None, None, getafe)
        in_sofia = await _place(db_conn, "in-sofia", 23.32, 42.69, sofia)

        assert await assign_place_cities(db_conn, "ES") == 0

        assert await _city_of(db_conn, no_coordinates) == getafe
        assert await _city_of(db_conn, in_sofia) == sofia

    async def test_country_without_cities(self, db_conn: asyncpg.Connection) -> None:
        assert await assign_place_cities(db_conn, "PT") == 0


async def test_import_cities(db_conn: asyncpg.Connection, releases: str) -> None:
    """The localities become the cities of the country, and the places get their city."""
    in_getafe = await _place(db_conn, "getafe-agency", -3.725, 40.305)

    result = await import_cities(db_conn, "ES", RELEASE, releases)

    assert result.localities == 4
    assert result.stored == StoredCities(created=4)
    assert result.places_located == 1
    city = await db_conn.fetchrow(
        "SELECT c.label, c.slug, c.population, c.wikidata FROM places p "
        "JOIN cities c ON c.id = p.city_id WHERE p.id = $1",
        in_getafe,
    )
    assert tuple(city) == ("Getafe", "getafe", 185180, "Q8807")


async def test_import_cities_stores_the_release_of_the_cities_and_the_area_of_the_country(
    db_conn: asyncpg.Connection, releases: str
) -> None:
    await import_cities(db_conn, "ES", RELEASE, releases)
    # The release has no locality of Belgium: nothing is imported, no release stored.
    await import_cities(db_conn, "BE", RELEASE, releases)

    rows = await db_conn.fetch(
        "SELECT iso, cities_release, geometry IS NOT NULL FROM countries"
        " WHERE iso IN ('BE', 'ES') ORDER BY iso"
    )
    assert [tuple(r) for r in rows] == [("BE", None, False), ("ES", RELEASE, True)]


def _wikidata(
    populations: dict[str, int], requests: list[httpx.Request]
) -> Callable[[httpx.Request], httpx.Response]:
    """A Wikidata Query Service that answers *populations* for the ids a query names."""

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        query = parse_qs(request.content.decode())["query"][0]
        bindings = [
            {
                "item": {"type": "uri", "value": f"http://www.wikidata.org/entity/{item}"},
                "max": {"type": "literal", "value": str(populations[item])},
            }
            for item in re.findall(r"wd:(Q\d+)", query)
            if item in populations
        ]
        return httpx.Response(200, json={"results": {"bindings": bindings}})

    return handler


def _belgian_release(root: Path) -> str:
    return str(
        write_localities_release(
            root,
            RELEASE,
            [
                OvertureLocality(
                    "div-roeselare", "Roeselare", 3.12, 50.94, "BE", wikidata="Q211037"
                ),
                OvertureLocality(
                    "div-beveren", "Beveren", 4.25, 51.21, "BE", 0.05, 20078, "Q270644", "town"
                ),
                OvertureLocality(
                    "div-brugge", "Brugge", 3.22, 51.21, "BE", 0.05, 117639, "Q12994", "city"
                ),
                OvertureLocality(
                    "div-ottignies",
                    "Ottignies",
                    4.57,
                    50.67,
                    "BE",
                    0.05,
                    9000,
                    "Q329642",
                    "village",
                ),
                OvertureLocality(
                    "div-arrondissement",
                    "Arrondissement Roeselare",
                    3.12,
                    50.94,
                    "BE",
                    half=0.2,
                    wikidata="Q91439",
                    division_class=None,
                ),
                OvertureLocality(
                    "div-rumbeke",
                    "Rumbeke",
                    3.16,
                    50.92,
                    "BE",
                    wikidata="Q1704244",
                    division_class="village",
                ),
                OvertureLocality("div-tielt", "Tielt", 3.33, 51.0, "BE"),
                OvertureLocality("div-izegem", "Izegem", 3.21, 50.91, "BE", wikidata="Q1 }"),
            ],
        )
    )


WIKIDATA_POPULATIONS = {
    "Q211037": 64495,
    "Q270644": 50281,
    "Q12994": 110000,
    "Q329642": 31385,
    "Q91439": 150000,
    "Q1704244": 12000,
}


async def _populations(conn: asyncpg.Connection) -> dict[str, int | None]:
    rows = await conn.fetch("SELECT slug, population FROM cities WHERE country = 'BE'")
    return {r["slug"]: r["population"] for r in rows}


async def test_import_cities_takes_populations_from_wikidata(
    db_conn: asyncpg.Connection, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A missing population is filled, a village's too; a town's or city's raised, never lowered.

    A village with a population keeps it, and an administrative area without
    a class stays without one; their ids are not asked, nor an id of another
    form.
    """
    requests: list[httpx.Request] = []
    handler = _wikidata(WIKIDATA_POPULATIONS, requests)
    caplog.set_level(logging.INFO, logger="agency_audit.cities")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await import_cities(db_conn, "BE", RELEASE, _belgian_release(tmp_path), client)

    assert await _populations(db_conn) == {
        "roeselare": 64495,
        "beveren": 50281,
        "brugge": 117639,
        "ottignies": 9000,
        "rumbeke": 12000,
        "arrondissement-roeselare": None,
        "tielt": None,
        "izegem": None,
    }
    assert len(requests) == 1
    assert requests[0].method == "POST"
    assert requests[0].headers["User-Agent"] == (
        f"{settings.user_agent} (https://github.com/code-lab-eu/agency-audit)"
    )
    query = parse_qs(requests[0].content.decode())["query"][0]
    assert re.findall(r"wd:(\S+)", query) == ["Q12994", "Q1704244", "Q211037", "Q270644"]
    assert "3 populations from Wikidata" in caplog.text


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(503),
        httpx.Response(200, text="<html>Service unavailable</html>"),
        httpx.Response(200, json={}),
        httpx.Response(200, json=[]),
        httpx.Response(
            200, json={"results": {"bindings": [{"item": {"value": 5}, "max": {"value": "1"}}]}}
        ),
    ],
    ids=["error", "not-json", "not-a-sparql-result", "not-an-object", "not-an-entity"],
)
async def test_import_cities_goes_on_when_wikidata_fails(
    db_conn: asyncpg.Connection,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    response: httpx.Response,
) -> None:
    """A failed Wikidata read leaves the populations to Overture and imports the cities."""
    transport = httpx.MockTransport(lambda request: response)

    async with httpx.AsyncClient(transport=transport) as client:
        result = await import_cities(db_conn, "BE", RELEASE, _belgian_release(tmp_path), client)

    assert result.stored == StoredCities(created=8)
    populations = await _populations(db_conn)
    assert populations["roeselare"] is None
    assert populations["beveren"] == 20078
    assert "The Wikidata populations of BE could not be read" in caplog.text
    release = await db_conn.fetchval("SELECT cities_release FROM countries WHERE iso = 'BE'")
    assert release == RELEASE


async def test_wikidata_client_waits_past_the_query_limit() -> None:
    """The Query Service stops a query after 60 s; the client waits longer for its answer."""
    async with wikidata_client() as client:
        assert client.timeout.read == 90


async def test_fetch_populations_sends_the_ids_in_batches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agency_audit.cities.WIKIDATA_BATCH", 2)
    requests: list[httpx.Request] = []
    handler = _wikidata({"Q1": 10, "Q2": 20, "Q3": 30}, requests)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await fetch_populations([], client) == {}
        assert requests == []
        populations = await fetch_populations(["Q3", "Q1", "Q2", "Q1"], client)

    assert populations == {"Q1": 10, "Q2": 20, "Q3": 30}
    assert len(requests) == 2


async def test_ensure_cities_imports_missing_and_older_cities(
    db_conn: asyncpg.Connection, releases: str
) -> None:
    """A read of the unreadable directory would raise: current cities are not read again."""
    unreadable = "/nonexistent-releases"

    imported = await ensure_cities(db_conn, "es", RELEASE, releases)

    assert imported is not None
    assert imported.localities == 4
    assert await ensure_cities(db_conn, "ES", RELEASE, unreadable) is None
    assert await ensure_cities(db_conn, "ES", "2026-10-21.0", unreadable) is None

    # The cities are from an older release than the one asked for.
    await db_conn.execute("UPDATE countries SET cities_release = '2026-10-21.0' WHERE iso = 'ES'")
    assert await ensure_cities(db_conn, "ES", RELEASE, releases) is not None
    # The cities were imported before their release was stored.
    await db_conn.execute("UPDATE countries SET cities_release = NULL WHERE iso = 'ES'")
    assert await ensure_cities(db_conn, "ES", RELEASE, releases) is not None
    # The country lost its cities.
    await db_conn.execute("DELETE FROM cities WHERE country = 'ES'")
    assert await ensure_cities(db_conn, "ES", RELEASE, releases) is not None
    assert await db_conn.fetchval("SELECT count(*) FROM cities WHERE country = 'ES'") == 4


async def test_import_cities_command(
    fresh_db: asyncpg.Connection, releases: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``import-cities`` imports the localities of each country it is given."""
    monkeypatch.setattr("agency_audit.cities.OVERTURE_RELEASES", releases)

    result = await asyncio.to_thread(
        CliRunner().invoke, app, ["import-cities", "--countries", "es", "--release", RELEASE]
    )

    assert result.exit_code == 0, result.output
    assert "Cities from Overture" in result.output
    rows = await fresh_db.fetch("SELECT slug FROM cities WHERE country = 'ES' ORDER BY slug")
    assert [r["slug"] for r in rows] == ["aranjuez", "getafe", "madrid", "pinto"]


async def test_import_cities_command_refuses_a_malformed_release(
    pool_conn: asyncpg.Connection,
) -> None:
    result = await asyncio.to_thread(
        CliRunner().invoke, app, ["import-cities", "--countries", "es", "--release", "x'y"]
    )

    assert result.exit_code == 2
    assert 'Not an Overture release name (YYYY-MM-DD.N): "x\'y"' in result.output
    assert "Traceback" not in result.output
    assert await pool_conn.fetchval("SELECT count(*) FROM cities WHERE country = 'ES'") == 0

"""Tests for agency_audit.cities: Overture localities as cities, and the city of a place.

The Overture reads run against a local release directory laid out as the S3
bucket is (``{release}/theme=divisions/type=…/*.parquet``), written by DuckDB;
the Wikidata Query Service is served by :class:`FakeWikidata` over
``httpx.MockTransport``; the database tests use the real database.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from urllib.parse import parse_qs

import asyncpg
import httpx
import pytest
from typer.testing import CliRunner

from agency_audit.cities import (
    WIKIDATA_SPARQL_URL,
    WIKIDATA_USER_AGENT,
    Locality,
    StoredCities,
    WikidataError,
    assign_place_cities,
    check_release,
    connect_duckdb,
    ensure_cities,
    fetch_localities,
    fetch_populations,
    import_cities,
    latest_populations,
    latest_release,
    locate,
    retry_after,
    store_localities,
    unique_slugs,
)
from agency_audit.cli import app
from agency_audit.config import settings
from tests.db_helpers import insert_city, square_wkb
from tests.overture_helpers import OvertureLocality, write_localities_release

RELEASE = "2026-11-18.0"

NEXT_RELEASE = "2026-12-16.0"


# ---------------------------------------------------------------------------
# The Wikidata Query Service
# ---------------------------------------------------------------------------

Statement = tuple[int | str, str | None, str]
"""A ``P1082`` statement: value, ``P585`` date (``None`` for none) and rank."""


def statement(value: int | str, date: str | None = None, rank: str = "Normal") -> Statement:
    return (value, date, rank)


class FakeWikidata:
    """The Wikidata Query Service, served over ``httpx.MockTransport``.

    Answers a query of :func:`agency_audit.cities.population_query` with the
    statements of the ids it names, as the SPARQL JSON results format has them.
    The first requests get the responses, or raise the errors, of *failures*,
    one each, ``None`` answering as usual.  Then, with a *status* other than
    200, every query fails with it, and a query that names one of
    *failing_ids* fails with a 503.
    """

    def __init__(
        self,
        statements: dict[str, list[Statement]] | None = None,
        status: int = 200,
        failures: Sequence[httpx.Response | Exception | None] = (),
        failing_ids: Iterable[str] = (),
    ) -> None:
        self.statements = statements or {}
        self.status = status
        self.failures = list(failures)
        self.failing_ids = set(failing_ids)
        self.requests: list[httpx.Request] = []

    def ids(self, request: httpx.Request) -> list[str]:
        query = parse_qs(request.content.decode())["query"][0]
        return re.findall(r"wd:(Q\d+)", query)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.failures:
            failure = self.failures.pop(0)
            if isinstance(failure, Exception):
                raise failure
            if failure is not None:
                return failure
        if self.status != 200 or self.failing_ids & set(self.ids(request)):
            return httpx.Response(self.status if self.status != 200 else 503, text="Unavailable")
        bindings = []
        for wikidata_id in self.ids(request):
            for value, date, rank in self.statements.get(wikidata_id, []):
                binding = {
                    "item": {
                        "type": "uri",
                        "value": f"http://www.wikidata.org/entity/{wikidata_id}",
                    },
                    "population": {
                        "datatype": "http://www.w3.org/2001/XMLSchema#decimal",
                        "type": "literal",
                        "value": str(value),
                    }
                    if isinstance(value, int)
                    else {"type": "bnode", "value": value},
                    "rank": {"type": "uri", "value": f"http://wikiba.se/ontology#{rank}Rank"},
                }
                if date is not None:
                    binding["date"] = {
                        "datatype": "http://www.w3.org/2001/XMLSchema#dateTime",
                        "type": "literal",
                        "value": f"{date}T00:00:00Z",
                    }
                bindings.append(binding)
        return httpx.Response(
            200,
            json={
                "head": {"vars": ["item", "population", "date", "rank"]},
                "results": {"bindings": bindings},
            },
        )

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handle))


@pytest.fixture(autouse=True)
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The waits before another try of a Wikidata query, which take no time here."""
    recorded: list[float] = []

    async def wait(seconds: float) -> None:
        recorded.append(seconds)

    monkeypatch.setattr("agency_audit.cities.wikidata_wait", wait)
    return recorded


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
    locality are left out; Aranjuez has no division row.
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


class TestFetchLocalities:
    def test_reads_the_localities_with_an_area_of_the_country(self, releases: str) -> None:
        localities = fetch_localities("es", RELEASE, releases)

        assert [loc.division_id for loc in localities] == [
            "div-aranjuez",
            "div-getafe",
            "div-madrid",
            "div-pinto",
        ]

    def test_takes_population_wikidata_and_class_from_the_division(self, releases: str) -> None:
        madrid = next(
            loc for loc in fetch_localities("ES", RELEASE, releases) if loc.label == "Madrid"
        )

        assert madrid.population == 3477497
        assert madrid.wikidata == "Q2807"
        assert madrid.division_class == "city"

    def test_keeps_the_land_area_of_a_division(self, releases: str) -> None:
        madrid = next(
            loc for loc in fetch_localities("ES", RELEASE, releases) if loc.label == "Madrid"
        )

        assert (madrid.bbox_xmin, madrid.bbox_ymin) == pytest.approx((-3.8, 40.3))
        assert (madrid.bbox_xmax, madrid.bbox_ymax) == pytest.approx((-3.6, 40.5))
        assert madrid.geometry[:1] in (b"\x00", b"\x01")  # WKB byte order mark

    def test_name_falls_back_to_the_division(self, releases: str) -> None:
        pinto = next(
            loc
            for loc in fetch_localities("ES", RELEASE, releases)
            if loc.division_id == "div-pinto"
        )

        assert pinto.label == "Pinto"

    def test_locality_without_division_row_has_no_population(self, releases: str) -> None:
        aranjuez = next(
            loc for loc in fetch_localities("ES", RELEASE, releases) if loc.label == "Aranjuez"
        )

        assert aranjuez.population is None
        assert aranjuez.wikidata is None
        assert aranjuez.division_class is None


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


def test_fetch_localities_refuses_a_release_with_a_quote(releases: str) -> None:
    with pytest.raises(ValueError, match="Not an Overture release name"):
        fetch_localities("ES", "2026-11-18.0' --", releases)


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

    async def test_city_keeps_its_id_and_discovery_state(self, db_conn: asyncpg.Connection) -> None:
        await store_localities(db_conn, "ES", [_locality("d-1", "Getafe", 185180)])
        city_id = await db_conn.fetchval("SELECT id FROM cities WHERE division_id = 'd-1'")
        await db_conn.execute("UPDATE cities SET discovery_status = 'done' WHERE id = $1", city_id)

        stored = await store_localities(db_conn, "ES", [_locality("d-1", "Getafe", 190000)])

        assert stored == StoredCities(updated=1)
        row = await db_conn.fetchrow(
            "SELECT id, population, discovery_status FROM cities WHERE division_id = 'd-1'"
        )
        assert tuple(row) == (city_id, 190000, "done")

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

    async with FakeWikidata().client() as client:
        result = await import_cities(db_conn, "ES", RELEASE, releases, client)

    assert result.localities == 4
    assert result.stored == StoredCities(created=4)
    assert result.places_located == 1
    city = await db_conn.fetchrow(
        "SELECT c.label, c.slug, c.population, c.wikidata FROM places p "
        "JOIN cities c ON c.id = p.city_id WHERE p.id = $1",
        in_getafe,
    )
    assert tuple(city) == ("Getafe", "getafe", 185180, "Q8807")


async def test_import_cities_stores_the_release_of_the_cities(
    db_conn: asyncpg.Connection, releases: str
) -> None:
    async with FakeWikidata().client() as client:
        await import_cities(db_conn, "ES", RELEASE, releases, client)
        # The release has no locality of Belgium: nothing is imported, no release stored.
        await import_cities(db_conn, "BE", RELEASE, releases, client)

    rows = await db_conn.fetch(
        "SELECT iso, cities_release FROM countries WHERE iso IN ('BE', 'ES') ORDER BY iso"
    )
    assert [tuple(r) for r in rows] == [("BE", None), ("ES", RELEASE)]


async def test_ensure_cities_imports_missing_and_older_cities(
    db_conn: asyncpg.Connection, releases: str
) -> None:
    """A read of the unreadable directory would raise: current cities are not read again."""
    unreadable = "/nonexistent-releases"
    wikidata = FakeWikidata()
    client = wikidata.client()

    imported = await ensure_cities(db_conn, "es", RELEASE, releases, client)

    assert imported is not None
    assert imported.localities == 4
    assert await ensure_cities(db_conn, "ES", RELEASE, unreadable, client) is None
    assert await ensure_cities(db_conn, "ES", "2026-10-21.0", unreadable, client) is None
    assert len(wikidata.requests) == 1

    # The cities are from an older release than the one asked for.
    await db_conn.execute("UPDATE countries SET cities_release = '2026-10-21.0' WHERE iso = 'ES'")
    assert await ensure_cities(db_conn, "ES", RELEASE, releases, client) is not None
    # The cities were imported before their release was stored.
    await db_conn.execute("UPDATE countries SET cities_release = NULL WHERE iso = 'ES'")
    assert await ensure_cities(db_conn, "ES", RELEASE, releases, client) is not None
    # The country lost its cities.
    await db_conn.execute("DELETE FROM cities WHERE country = 'ES'")
    assert await ensure_cities(db_conn, "ES", RELEASE, releases, client) is not None
    assert await db_conn.fetchval("SELECT count(*) FROM cities WHERE country = 'ES'") == 4
    await client.aclose()


async def test_import_cities_command(
    fresh_db: asyncpg.Connection, releases: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``import-cities`` imports the localities of each country it is given."""
    monkeypatch.setattr("agency_audit.cities.OVERTURE_RELEASES", releases)
    monkeypatch.setattr("agency_audit.cities.wikidata_client", FakeWikidata().client)

    result = await asyncio.to_thread(
        CliRunner().invoke, app, ["import-cities", "--countries", "es", "--release", RELEASE]
    )

    assert result.exit_code == 0, result.output
    assert "Cities from Overture" in result.output
    rows = await fresh_db.fetch("SELECT slug FROM cities WHERE country = 'ES' ORDER BY slug")
    assert [r["slug"] for r in rows] == ["aranjuez", "getafe", "madrid", "pinto"]


async def test_import_cities_command_refuses_a_malformed_release(
    fresh_db: asyncpg.Connection,
) -> None:
    result = await asyncio.to_thread(
        CliRunner().invoke, app, ["import-cities", "--countries", "es", "--release", "x'y"]
    )

    assert result.exit_code == 2
    assert 'Not an Overture release name (YYYY-MM-DD.N): "x\'y"' in result.output
    assert "Traceback" not in result.output
    assert await fresh_db.fetchval("SELECT count(*) FROM cities WHERE country = 'ES'") == 0


async def test_import_cities_command_keeps_the_cities_of_a_country_without_wikidata(
    fresh_db: asyncpg.Connection, releases: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed Wikidata read fails the import of that country only; the command exits with 1."""
    async with FakeWikidata({"Q2807": [statement(3300000, "2024-01-01")]}).client() as client:
        await import_cities(fresh_db, "ES", RELEASE, releases, client)
    spain = await _cities(fresh_db, "ES")
    assert len(spain) == 4
    await fresh_db.execute("UPDATE countries SET cities_release = '2026-10-21.0' WHERE iso = 'ES'")
    monkeypatch.setattr("agency_audit.cities.OVERTURE_RELEASES", releases)
    # The queries of Spain name Madrid (Q2807) and fail; that of Portugal names Lisboa (Q597).
    wikidata = FakeWikidata({"Q597": [statement(567131, "2024-01-01")]}, failing_ids={"Q2807"})
    monkeypatch.setattr("agency_audit.cities.wikidata_client", wikidata.client)

    result = await asyncio.to_thread(
        CliRunner().invoke, app, ["import-cities", "--countries", "es,pt", "--release", RELEASE]
    )

    assert result.exit_code == 1, result.output
    assert "Wikidata populations could not be read" in result.output
    assert "ES:" in result.output
    assert await _cities(fresh_db, "ES") == spain
    assert await fresh_db.fetchval("SELECT cities_release FROM countries WHERE iso = 'ES'") == (
        "2026-10-21.0"
    )
    assert await _cities(fresh_db, "PT") == [("div-lisboa", "Lisboa", 567131, "Q597")]
    assert await fresh_db.fetchval("SELECT cities_release FROM countries WHERE iso = 'PT'") == (
        RELEASE
    )


# ---------------------------------------------------------------------------
# Populations from Wikidata
# ---------------------------------------------------------------------------


def _binding(
    item: str, value: str | None, date: str | None = None, rank: str = "Normal"
) -> dict[str, dict[str, str]]:
    binding = {
        "item": {"type": "uri", "value": f"http://www.wikidata.org/entity/{item}"},
        "rank": {"type": "uri", "value": f"http://wikiba.se/ontology#{rank}Rank"},
    }
    if value is not None:
        binding["population"] = {"type": "literal", "value": value}
    else:
        binding["population"] = {"type": "bnode", "value": "t1"}
    if date is not None:
        binding["date"] = {"type": "literal", "value": f"{date}T00:00:00Z"}
    return binding


class TestLatestPopulations:
    def test_statement_with_the_latest_point_in_time_counts(self) -> None:
        bindings = [
            _binding("Q1", "64495", "2024-01-01"),
            _binding("Q1", "70000", "2011-01-01"),
            _binding("Q2", "100", "2001-03-01"),
        ]

        assert latest_populations(bindings) == {"Q1": 64495, "Q2": 100}

    def test_deprecated_statement_is_skipped(self) -> None:
        bindings = [
            _binding("Q1", "64495", "2024-01-01"),
            _binding("Q1", "99999", "2025-01-01", rank="Deprecated"),
            _binding("Q2", "5", "2025-01-01", rank="Deprecated"),
        ]

        assert latest_populations(bindings) == {"Q1": 64495}

    def test_undated_statement_comes_before_a_dated_one(self) -> None:
        bindings = [
            _binding("Q1", "500"),
            _binding("Q1", "400", "1990-01-01"),
            _binding("Q2", "300"),
        ]

        assert latest_populations(bindings) == {"Q1": 400, "Q2": 300}

    def test_preferred_statement_comes_first_of_the_same_date(self) -> None:
        bindings = [
            _binding("Q1", "500", "2024-01-01", rank="Preferred"),
            _binding("Q1", "600", "2024-01-01"),
        ]

        assert latest_populations(bindings) == {"Q1": 500}

    def test_statement_without_a_value_is_skipped(self) -> None:
        bindings = [
            _binding("Q1", None, "2025-01-01"),
            _binding("Q1", "1200.0", "2020-01-01"),
            _binding("Q2", "not a number", "2020-01-01"),
            _binding("Q3", "-5", "2020-01-01"),
            _binding("Q4", "3000000000", "2020-01-01"),
        ]

        assert latest_populations(bindings) == {"Q1": 1200}


class TestFetchPopulations:
    async def test_posts_the_query_with_the_user_agent(self) -> None:
        wikidata = FakeWikidata({"Q211037": [statement(64495, "2024-01-01")]})

        async with wikidata.client() as client:
            populations = await fetch_populations(["Q211037", "Q1"], client)

        assert populations == {"Q211037": 64495}
        [request] = wikidata.requests
        assert request.method == "POST"
        assert str(request.url) == WIKIDATA_SPARQL_URL
        assert request.headers["User-Agent"] == WIKIDATA_USER_AGENT
        assert WIKIDATA_USER_AGENT == "agency-audit (https://github.com/code-lab-eu/agency-audit)"
        assert request.headers["Accept"] == "application/sparql-results+json"
        assert sorted(wikidata.ids(request)) == ["Q1", "Q211037"]

    async def test_reads_the_ids_in_batches(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("agency_audit.cities.WIKIDATA_BATCH", 2)
        wikidata = FakeWikidata({f"Q{n}": [statement(n * 1000, "2024-01-01")] for n in (1, 2, 3)})

        async with wikidata.client() as client:
            populations = await fetch_populations(["Q3", "Q1", "Q2", "Q1"], client)

        assert populations == {"Q1": 1000, "Q2": 2000, "Q3": 3000}
        assert [wikidata.ids(r) for r in wikidata.requests] == [["Q1", "Q2"], ["Q3"]]

    async def test_no_id_makes_no_request(self) -> None:
        wikidata = FakeWikidata()

        async with wikidata.client() as client:
            assert await fetch_populations([], client) == {}
            # An id of another form never reaches the query.
            assert await fetch_populations(["Q1 } ?x ?y ?z {", "P1082", "q5"], client) == {}

        assert wikidata.requests == []

    @pytest.mark.parametrize(
        "failure",
        [
            httpx.Response(503),
            httpx.Response(429),
            httpx.Response(502),
            httpx.ReadTimeout("timed out"),
            httpx.ConnectError("refused"),
        ],
    )
    async def test_transient_failure_is_tried_again(
        self, failure: httpx.Response | Exception, waits: list[float]
    ) -> None:
        wikidata = FakeWikidata({"Q1": [statement(1000, "2024-01-01")]}, failures=[failure])

        async with wikidata.client() as client:
            assert await fetch_populations(["Q1"], client) == {"Q1": 1000}

        assert len(wikidata.requests) == 2
        assert waits == [5.0]

    async def test_waits_grow_and_follow_retry_after(self, waits: list[float]) -> None:
        wikidata = FakeWikidata(
            {"Q1": [statement(1000, "2024-01-01")]},
            failures=[
                httpx.Response(503),
                httpx.Response(429, headers={"Retry-After": "30"}),
                httpx.Response(429, headers={"Retry-After": "1"}),
            ],
        )

        async with wikidata.client() as client:
            assert await fetch_populations(["Q1"], client) == {"Q1": 1000}

        assert waits == [5.0, 30.0, 20.0]

    async def test_failed_read_raises_after_the_last_try(self, waits: list[float]) -> None:
        wikidata = FakeWikidata(status=503)

        async with wikidata.client() as client:
            with pytest.raises(WikidataError, match="503"):
                await fetch_populations(["Q1"], client)

        assert len(wikidata.requests) == 4
        assert waits == [5.0, 10.0, 20.0]

    async def test_batches_read_before_a_failure_are_not_read_again(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("agency_audit.cities.WIKIDATA_BATCH", 1)
        wikidata = FakeWikidata(
            {f"Q{n}": [statement(n, "2024-01-01")] for n in (1, 2)},
            failures=[None, httpx.Response(503)],
        )

        async with wikidata.client() as client:
            assert await fetch_populations(["Q1", "Q2"], client) == {"Q1": 1, "Q2": 2}

        assert [wikidata.ids(r) for r in wikidata.requests] == [["Q1"], ["Q2"], ["Q2"]]

    @pytest.mark.parametrize("status", [400, 403, 404])
    async def test_client_error_fails_at_once(self, status: int, waits: list[float]) -> None:
        wikidata = FakeWikidata(status=status)

        async with wikidata.client() as client:
            with pytest.raises(WikidataError, match=str(status)):
                await fetch_populations(["Q1"], client)

        assert len(wikidata.requests) == 1
        assert waits == []

    async def test_retry_after_longer_than_the_longest_wait_fails_at_once(
        self, waits: list[float]
    ) -> None:
        wikidata = FakeWikidata(failures=[httpx.Response(429, headers={"Retry-After": "3600"})])

        async with wikidata.client() as client:
            with pytest.raises(WikidataError, match="Retry-After asks for 3600 s"):
                await fetch_populations(["Q1"], client)

        assert len(wikidata.requests) == 1
        assert waits == []

    async def test_response_other_than_a_sparql_result_raises(self) -> None:
        requests = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, text="<html>Query timeout</html>")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(WikidataError):
                await fetch_populations(["Q1"], client)

        assert len(requests) == 1


class TestRetryAfter:
    def test_seconds(self) -> None:
        assert retry_after(httpx.Response(429, headers={"Retry-After": " 42 "})) == 42.0

    def test_http_date(self) -> None:
        when = format_datetime(datetime.now(UTC) + timedelta(seconds=90), usegmt=True)
        seconds = retry_after(httpx.Response(429, headers={"Retry-After": when}))
        assert seconds is not None and 85 <= seconds <= 90

    def test_date_in_the_past_asks_for_no_wait(self) -> None:
        response = httpx.Response(429, headers={"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"})
        assert retry_after(response) == 0.0

    @pytest.mark.parametrize("value", [None, "", "soon", "-5", "1.5"])
    def test_none_or_unreadable(self, value: str | None) -> None:
        headers = {} if value is None else {"Retry-After": value}
        assert retry_after(httpx.Response(429, headers=headers)) is None


async def _cities(conn: asyncpg.Connection, country: str) -> list[tuple[object, ...]]:
    rows = await conn.fetch(
        "SELECT division_id, label, population, wikidata FROM cities WHERE country = $1"
        " ORDER BY division_id",
        country,
    )
    return [tuple(r) for r in rows]


async def test_import_cities_takes_the_latest_wikidata_population(
    db_conn: asyncpg.Connection, tmp_path: Path
) -> None:
    """Roeselare has no population in Overture: OpenStreetMap has no tag for it."""
    releases = write_localities_release(
        tmp_path,
        RELEASE,
        [OvertureLocality("div-roeselare", "Roeselare", 3.12, 50.94, "BE", wikidata="Q211037")],
    )
    wikidata = FakeWikidata(
        {"Q211037": [statement(64495, "2024-01-01"), statement(61000, "2011-01-01")]}
    )

    async with wikidata.client() as client:
        result = await import_cities(db_conn, "BE", RELEASE, str(releases), client)

    assert await _cities(db_conn, "BE") == [("div-roeselare", "Roeselare", 64495, "Q211037")]
    assert (result.wikidata_populations, result.overture_populations) == (1, 0)


async def test_import_cities_prefers_wikidata_to_overture(
    db_conn: asyncpg.Connection, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A Wikidata population replaces Overture's; without one, Overture's stays."""
    releases = write_localities_release(
        tmp_path,
        RELEASE,
        [
            OvertureLocality(
                "div-brugge", "Brugge", 3.22, 51.21, "BE", population=117639, wikidata="Q12994"
            ),
            OvertureLocality(
                "div-deinze", "Deinze", 3.53, 50.98, "BE", population=43000, wikidata="Q379484"
            ),
            OvertureLocality("div-tielt", "Tielt", 3.33, 51.0, "BE", population=20000),
            OvertureLocality("div-hamlet", "Hamlet", 3.7, 51.1, "BE", wikidata="Q99"),
        ],
    )
    wikidata = FakeWikidata({"Q12994": [statement(119485, "2024-01-01")]})

    with caplog.at_level("INFO", logger="agency_audit.cities"):
        async with wikidata.client() as client:
            result = await import_cities(db_conn, "BE", RELEASE, str(releases), client)

    assert await _cities(db_conn, "BE") == [
        ("div-brugge", "Brugge", 119485, "Q12994"),
        ("div-deinze", "Deinze", 43000, "Q379484"),
        ("div-hamlet", "Hamlet", None, "Q99"),
        ("div-tielt", "Tielt", 20000, None),
    ]
    assert (result.wikidata_populations, result.overture_populations) == (1, 2)
    assert "populations: 1 from Wikidata, 2 from Overture" in caplog.text


async def test_import_cities_survives_a_transient_wikidata_failure(
    db_conn: asyncpg.Connection, tmp_path: Path
) -> None:
    releases = write_localities_release(
        tmp_path,
        RELEASE,
        [OvertureLocality("div-roeselare", "Roeselare", 3.12, 50.94, "BE", wikidata="Q211037")],
    )
    wikidata = FakeWikidata(
        {"Q211037": [statement(64495, "2024-01-01")]}, failures=[httpx.Response(503)]
    )

    async with wikidata.client() as client:
        result = await ensure_cities(db_conn, "BE", RELEASE, str(releases), client)

    assert result is not None
    assert await _cities(db_conn, "BE") == [("div-roeselare", "Roeselare", 64495, "Q211037")]
    assert len(wikidata.requests) == 2


async def test_failed_wikidata_read_leaves_the_cities_unchanged(
    db_conn: asyncpg.Connection, tmp_path: Path
) -> None:
    write_localities_release(
        tmp_path,
        RELEASE,
        [
            OvertureLocality(
                "div-brugge", "Brugge", 3.22, 51.21, "BE", population=117639, wikidata="Q12994"
            )
        ],
    )
    write_localities_release(
        tmp_path,
        NEXT_RELEASE,
        [
            OvertureLocality(
                "div-brugge", "Brugge", 3.22, 51.21, "BE", population=118000, wikidata="Q12994"
            ),
            OvertureLocality("div-roeselare", "Roeselare", 3.12, 50.94, "BE", wikidata="Q211037"),
        ],
    )
    async with FakeWikidata({"Q12994": [statement(119485, "2024-01-01")]}).client() as client:
        await import_cities(db_conn, "BE", RELEASE, str(tmp_path), client)
    before = await _cities(db_conn, "BE")

    async with FakeWikidata(status=503).client() as client:
        with pytest.raises(WikidataError):
            await ensure_cities(db_conn, "BE", NEXT_RELEASE, str(tmp_path), client)

    assert await _cities(db_conn, "BE") == before == [("div-brugge", "Brugge", 119485, "Q12994")]
    assert await db_conn.fetchval("SELECT cities_release FROM countries WHERE iso = 'BE'") == (
        RELEASE
    )

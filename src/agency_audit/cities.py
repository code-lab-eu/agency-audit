"""Cities: the localities of Overture Maps divisions.

A city is an Overture locality: a division of subtype ``locality`` that has an
area (``division_area``), with the population and Wikidata id of the division,
both from OpenStreetMap.  :func:`import_cities` reads every locality of a
country from an Overture release on S3 with DuckDB, replaces the cities of the
country with them, and gives the places of the country their city again.

The population of a city comes from Wikidata where Wikidata has one, else from
Overture (:func:`fetch_populations`): OpenStreetMap has no ``population`` tag
for many towns (Belgium, release 2026-11-18.0: 147 of 347 towns, Roeselare with
64,495 inhabitants among them), and the tags it has can be old.  Of the
``P1082`` (population) statements of a Wikidata item, the one with the latest
``P585`` (point in time) counts.  A query that meets a 429, a 5xx or a network
error is tried again after a growing wait (:data:`WIKIDATA_ATTEMPTS`); a read
that still fails fails the import of the country and changes none of its
cities.

A place gets its city by its coordinates: the locality whose polygon contains
it (:func:`assign_place_cities`).  Localities overlap: Overture files some
administrative areas as localities too, without a class, such as the comarca
Barcelonès around Barcelona or the districts of Sofia.  A locality with a class
(city, town, village, hamlet) is preferred, then the smallest one.  A place
that no polygon contains gets the nearest locality within 20 km
(:data:`NEAREST_WITHIN`): the polygon of a city ends at the coastline, and an
agency on a pier or in a marina lies some metres outside it (Spain, release
2026-11-18.0: 18 of 50,115 places, 1 to 312 m outside).

The point-in-polygon test runs in DuckDB ``spatial``, the engine the Overture
data is read with: PostgreSQL stores the polygons as WKB and needs no PostGIS.

Every locality is imported, whatever its population; ``city_min_population``
only selects the cities that come first in the audit order, that the dashboard
lists and that Google discovery claims.
"""

from __future__ import annotations

import asyncio
import logging
import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime

import asyncpg
import duckdb
import httpx

from agency_audit.config import settings

logger = logging.getLogger(__name__)

OVERTURE_RELEASES = "s3://overturemaps-us-west-2/release"
"""The Overture releases bucket, readable without credentials."""

OVERTURE_REGION = "us-west-2"

STAC_CATALOG_URL = "https://stac.overturemaps.org/catalog.json"
"""The catalog of the Overture releases; ``latest`` names the newest one."""

RELEASE_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}\.\d+")
"""The form of an Overture release name, e.g. ``2026-11-18.0``."""

NEAREST_WITHIN = 20_000
"""Metres within which a point that no area contains gets the nearest area."""

SAME_DISTANCE = 100
"""Metres by which two areas may differ in distance to a point and count as equally near."""

METRIC_CRS = "EPSG:3035"
"""ETRS89-extended / LAEA Europe: coordinates in metres, for the distance to an area."""

WIKIDATA_SPARQL_URL = "https://query.wikidata.org/sparql"
"""The Wikidata Query Service."""

WIKIDATA_USER_AGENT = "agency-audit (https://github.com/code-lab-eu/agency-audit)"
"""The User-Agent of the Wikidata reads, by the Wikimedia User-Agent policy."""

WIKIDATA_HEADERS = {
    "User-Agent": WIKIDATA_USER_AGENT,
    "Accept": "application/sparql-results+json",
}

WIKIDATA_BATCH = 4000
"""Wikidata ids per query.

One query for the 8,455 ids of Spain took 11.8 s and returned 15.6 MB
(measured on 2026-12-04); the service stops a query after 60 s, so a country
with several times as many localities, such as France, is read in batches.
"""

WIKIDATA_ATTEMPTS = 4
"""Tries of a Wikidata query that meets a 429, a 5xx or a network error.

The Query Service answers such errors now and then; without a retry one of them
would fail the import of the country, and with it its Overture refresh, which
is tried again only a week later.
"""

WIKIDATA_BACKOFF = 5.0
"""Seconds before the second try of a Wikidata query; each later wait doubles."""

WIKIDATA_MAX_WAIT = 120.0
"""The longest wait before another try; a longer ``Retry-After`` fails the read."""

WIKIDATA_ID = re.compile(r"Q[1-9]\d*")
"""The form of a Wikidata item id, e.g. ``Q211037``."""

MAX_POPULATION = 2**31 - 1
"""The largest value of ``cities.population``, a PostgreSQL ``INTEGER``."""

DEPRECATED_RANK = "http://wikiba.se/ontology#DeprecatedRank"
PREFERRED_RANK = "http://wikiba.se/ontology#PreferredRank"
ENTITY_PREFIX = "http://www.wikidata.org/entity/"


class WikidataError(Exception):
    """The Wikidata Query Service could not be read, or returned an unexpected response."""


@dataclass(frozen=True)
class Locality:
    """An Overture locality with its area.

    ``geometry`` is the polygon or multipolygon as WKB, in longitude and
    latitude; the bounding box is that of the geometry.  ``division_class`` is
    the Overture class of the division (``city``, ``town``, ``village``,
    ``hamlet``), ``None`` for an administrative area filed as a locality.
    """

    division_id: str
    label: str
    population: int | None
    wikidata: str | None
    division_class: str | None
    geometry: bytes
    bbox_xmin: float
    bbox_ymin: float
    bbox_xmax: float
    bbox_ymax: float


@dataclass(frozen=True)
class StoredCities:
    """What :func:`store_localities` changed in the cities of a country."""

    created: int = 0
    updated: int = 0
    deleted: int = 0


@dataclass(frozen=True)
class CityImport:
    """The outcome of :func:`import_cities` for one country."""

    country: str
    release: str
    localities: int
    stored: StoredCities
    places_located: int
    wikidata_populations: int = 0
    """Localities whose population came from Wikidata."""
    overture_populations: int = 0
    """Localities whose population came from Overture, Wikidata having none."""


def connect_duckdb() -> duckdb.DuckDBPyConnection:
    """An in-memory DuckDB connection with ``httpfs`` and ``spatial`` loaded.

    The image build installs both extensions (``Dockerfile``), so ``INSTALL``
    downloads nothing there; elsewhere it downloads them once.  Its memory and
    threads are limited to ``AGENCY_AUDIT_DUCKDB_MEMORY_LIMIT`` and
    ``AGENCY_AUDIT_DUCKDB_THREADS``: by default DuckDB takes 80% of the RAM and
    every core.
    """
    con = duckdb.connect()
    con.execute("INSTALL httpfs; LOAD httpfs; INSTALL spatial; LOAD spatial;")
    con.execute(f"SET s3_region = '{OVERTURE_REGION}'")
    con.execute(f"SET memory_limit = '{settings.duckdb_memory_limit}'")
    con.execute(f"SET threads = {settings.duckdb_threads}")
    return con


def check_release(release: str) -> str:
    """Return *release* if it is an Overture release name, e.g. ``2026-11-18.0``.

    The release goes into the paths that DuckDB reads, so anything else, such
    as a quote, is refused.

    Raises:
        ValueError: *release* is not of the form ``YYYY-MM-DD.N``.
    """
    if not RELEASE_PATTERN.fullmatch(release):
        raise ValueError(f"Not an Overture release name (YYYY-MM-DD.N): {release!r}")
    return release


async def latest_release(client: httpx.AsyncClient | None = None) -> str:
    """The newest Overture release, e.g. ``2026-11-18.0``, by the STAC catalog.

    Raises:
        ValueError: The catalog names a release of another form.
    """
    if client is None:
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as own_client:
            return await latest_release(own_client)
    response = await client.get(STAC_CATALOG_URL)
    response.raise_for_status()
    return check_release(str(response.json()["latest"]))


def fetch_localities(country: str, release: str, releases: str | None = None) -> list[Locality]:
    """Read every locality with an area of *country* from an Overture release.

    A division with several areas (a land area and a territorial one on a
    coast) keeps its land area.  A locality without a name is left out.

    Args:
        country: ISO code, e.g. ``ES``.
        release: The release, e.g. ``2026-11-18.0``.
        releases: The directory of the releases; :data:`OVERTURE_RELEASES` by default.

    Raises:
        ValueError: *release* is not an Overture release name (:func:`check_release`).
    """
    check_release(release)
    divisions = f"{releases or OVERTURE_RELEASES}/{release}/theme=divisions"
    con = connect_duckdb()
    try:
        rows = con.execute(
            f"""
            WITH area AS (
                SELECT division_id, names."primary" AS name, geometry
                FROM read_parquet('{divisions}/type=division_area/*', hive_partitioning = 1)
                WHERE country = $country AND subtype = 'locality'
                QUALIFY row_number() OVER (
                    PARTITION BY division_id ORDER BY is_land DESC NULLS LAST, id
                ) = 1
            ),
            division AS (
                SELECT id, names."primary" AS name, population, wikidata, class
                FROM read_parquet('{divisions}/type=division/*', hive_partitioning = 1)
                WHERE country = $country AND subtype = 'locality'
            )
            SELECT a.division_id,
                   coalesce(a.name, d.name) AS label,
                   d.population,
                   d.wikidata,
                   d.class,
                   ST_AsWKB(a.geometry) AS geometry,
                   ST_XMin(a.geometry), ST_YMin(a.geometry),
                   ST_XMax(a.geometry), ST_YMax(a.geometry)
            FROM area a
            LEFT JOIN division d ON d.id = a.division_id
            WHERE coalesce(a.name, d.name) IS NOT NULL
            ORDER BY a.division_id
            """,
            {"country": country.upper()},
        ).fetchall()
    finally:
        con.close()
    return [
        Locality(
            division_id=row[0],
            label=row[1],
            population=row[2],
            wikidata=row[3],
            division_class=row[4],
            geometry=bytes(row[5]),
            bbox_xmin=row[6],
            bbox_ymin=row[7],
            bbox_xmax=row[8],
            bbox_ymax=row[9],
        )
        for row in rows
    ]


def wikidata_client() -> httpx.AsyncClient:
    """An HTTP client for the Wikidata Query Service, which stops a query after 60 s."""
    return httpx.AsyncClient(timeout=90, follow_redirects=True)


def population_query(ids: Sequence[str]) -> str:
    """The SPARQL query of every ``P1082`` statement of *ids*, with its rank and ``P585``."""
    values = " ".join(f"wd:{wikidata_id}" for wikidata_id in ids)
    return f"""SELECT ?item ?population ?date ?rank WHERE {{
  VALUES ?item {{ {values} }}
  ?item p:P1082 ?statement .
  ?statement ps:P1082 ?population ; wikibase:rank ?rank .
  OPTIONAL {{ ?statement pq:P585 ?date }}
}}"""


def latest_populations(bindings: Iterable[dict[str, dict[str, str]]]) -> dict[str, int]:
    """The population of each item of a SPARQL result of :func:`population_query`.

    Of the statements of an item that are not deprecated, the one with the
    latest point in time counts; an undated statement comes before every dated
    one, and of statements of the same date a preferred one comes first, then
    the larger value.  A statement without a numeric value (``unknown value``)
    or with one that ``cities.population`` cannot hold is skipped.
    """
    best: dict[str, tuple[str, bool, int]] = {}
    for binding in bindings:
        rank = binding.get("rank", {}).get("value")
        if rank == DEPRECATED_RANK:
            continue
        item = binding["item"]["value"].removeprefix(ENTITY_PREFIX)
        value = binding.get("population", {})
        if value.get("type") != "literal":
            continue
        try:
            population = int(Decimal(value["value"]))
        except InvalidOperation, ValueError:
            continue
        if not 0 <= population <= MAX_POPULATION:
            continue
        date = binding.get("date", {})
        when = date["value"] if date.get("type") == "literal" else ""
        key = (when, rank == PREFERRED_RANK, population)
        if item not in best or key > best[item]:
            best[item] = key
    return {item: key[2] for item, key in best.items()}


def retry_after(response: httpx.Response) -> float | None:
    """The seconds the ``Retry-After`` header of *response* asks to wait, if it has one."""
    value = response.headers.get("Retry-After", "").strip()
    if not value:
        return None
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except TypeError, ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


def transient(exc: httpx.HTTPError) -> bool:
    """Whether a query that failed with *exc* may succeed when tried again."""
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return status == httpx.codes.TOO_MANY_REQUESTS or status >= 500
    return isinstance(exc, httpx.TransportError)


async def wikidata_wait(seconds: float) -> None:
    """Wait *seconds* before another try of a Wikidata query."""
    await asyncio.sleep(seconds)


async def query_populations(client: httpx.AsyncClient, ids: Sequence[str]) -> dict[str, int]:
    """The populations of *ids* by one query, tried up to :data:`WIKIDATA_ATTEMPTS` times.

    A 429, a 5xx or a network error is tried again after :data:`WIKIDATA_BACKOFF`
    seconds, then twice as long each time, and at least as long as the
    ``Retry-After`` of the response says.  Any other error fails at once.

    Raises:
        WikidataError: The query failed or its response is not a SPARQL result.
    """
    query = population_query(ids)
    for attempt in range(1, WIKIDATA_ATTEMPTS + 1):
        try:
            response = await client.post(
                WIKIDATA_SPARQL_URL, data={"query": query}, headers=WIKIDATA_HEADERS
            )
            response.raise_for_status()
            return latest_populations(response.json()["results"]["bindings"])
        except httpx.HTTPError as exc:
            if attempt == WIKIDATA_ATTEMPTS or not transient(exc):
                raise WikidataError(f"Wikidata populations could not be read: {exc!r}") from exc
            wait = WIKIDATA_BACKOFF * 2 ** (attempt - 1)
            if isinstance(exc, httpx.HTTPStatusError):
                wait = max(wait, retry_after(exc.response) or 0.0)
            if wait > WIKIDATA_MAX_WAIT:
                raise WikidataError(
                    f"Wikidata populations could not be read: {exc!r}; "
                    f"Retry-After asks for {wait:.0f} s"
                ) from exc
            logger.warning(
                "Wikidata query %d/%d failed: %r; trying again in %.0f s",
                attempt,
                WIKIDATA_ATTEMPTS,
                exc,
                wait,
            )
            await wikidata_wait(wait)
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise WikidataError(f"Wikidata populations could not be read: {exc!r}") from exc
    raise AssertionError("unreachable: the last attempt returns or raises")


async def fetch_populations(
    ids: Iterable[str], client: httpx.AsyncClient | None = None
) -> dict[str, int]:
    """The Wikidata population (``P1082``) of each item of *ids* that has one.

    The ids are sent in batches of :data:`WIKIDATA_BATCH` in the body of a POST,
    the list being too long for a GET URL; an id of another form than
    ``Q<number>`` is left out.  No id makes no request.  A batch that meets a
    transient error is tried again (:func:`query_populations`).

    Raises:
        WikidataError: A query failed after its tries, or its response is not a
            SPARQL result.
    """
    wanted = sorted({i for i in ids if WIKIDATA_ID.fullmatch(i)}, key=lambda i: int(i[1:]))
    if not wanted:
        return {}
    if client is None:
        async with wikidata_client() as own_client:
            return await fetch_populations(wanted, own_client)
    populations: dict[str, int] = {}
    for start in range(0, len(wanted), WIKIDATA_BATCH):
        batch = wanted[start : start + WIKIDATA_BATCH]
        populations.update(await query_populations(client, batch))
    return populations


def slugify(name: str) -> str:
    """A URL slug of a city name: lower case, words joined by ``-``.

    Accents are dropped from Latin letters (``Málaga`` → ``malaga``); the
    letters of other scripts stay as they are (``Район`` → ``район``).
    """
    letters = []
    for char in unicodedata.normalize("NFC", name.lower()):
        decomposed = unicodedata.normalize("NFKD", char)
        base = "".join(c for c in decomposed if not unicodedata.combining(c))
        letters.append(base if base.isascii() else char)
    slug = re.sub(r"[^\w\s-]", "", "".join(letters))
    return re.sub(r"[\s_-]+", "-", slug).strip("-")


def unique_slugs(localities: Sequence[Locality]) -> dict[str, str]:
    """The slug of each locality by division id, unique among *localities*.

    The most populous locality of a name takes the plain slug; the others take
    ``-2``, ``-3``… in order of population, then of division id.
    """
    ordered = sorted(
        localities,
        key=lambda loc: (loc.population is None, -(loc.population or 0), loc.division_id),
    )
    taken: set[str] = set()
    slugs: dict[str, str] = {}
    for locality in ordered:
        base = slugify(locality.label) or "locality"
        slug = base
        number = 1
        while slug in taken:
            number += 1
            slug = f"{base}-{number}"
        taken.add(slug)
        slugs[locality.division_id] = slug
    return slugs


async def store_localities(
    conn: asyncpg.Connection, country: str, localities: Sequence[Locality]
) -> StoredCities:
    """Make the cities of *country* the given localities.

    A city keeps its id and discovery state when its division is still there;
    the cities of divisions no longer there are deleted (AGENTS.md, "Data is
    disposable"), and their places lose their city.  No locality at all is
    taken for a failed read and changes nothing.
    """
    country = country.upper()
    if not localities:
        logger.warning("No localities for %s; its cities are left as they are", country)
        return StoredCities()

    slugs = unique_slugs(localities)
    async with conn.transaction():
        await conn.execute(
            """
            CREATE TEMPORARY TABLE import_localities (
                division_id TEXT, label TEXT, slug TEXT, population INTEGER, wikidata TEXT,
                division_class TEXT, geometry BYTEA,
                bbox_xmin DOUBLE PRECISION, bbox_ymin DOUBLE PRECISION,
                bbox_xmax DOUBLE PRECISION, bbox_ymax DOUBLE PRECISION
            ) ON COMMIT DROP
            """
        )
        await conn.copy_records_to_table(
            "import_localities",
            records=[
                (
                    loc.division_id,
                    loc.label,
                    slugs[loc.division_id],
                    loc.population,
                    loc.wikidata,
                    loc.division_class,
                    loc.geometry,
                    loc.bbox_xmin,
                    loc.bbox_ymin,
                    loc.bbox_xmax,
                    loc.bbox_ymax,
                )
                for loc in localities
            ],
        )
        deleted = await conn.execute(
            """
            DELETE FROM cities c
            WHERE c.country = $1
              AND NOT EXISTS (SELECT 1 FROM import_localities i
                              WHERE i.division_id = c.division_id)
            """,
            country,
        )
        # Slugs move between localities when names or populations change; park
        # the old ones so the upsert never meets a slug that is about to change.
        await conn.execute(
            "UPDATE cities SET slug = '~' || division_id WHERE country = $1", country
        )
        upserted = await conn.fetch(
            """
            INSERT INTO cities (country, division_id, label, slug, population, wikidata,
                                division_class, geometry,
                                bbox_xmin, bbox_ymin, bbox_xmax, bbox_ymax)
            SELECT $1, division_id, label, slug, population, wikidata,
                   division_class, geometry, bbox_xmin, bbox_ymin, bbox_xmax, bbox_ymax
            FROM import_localities
            ON CONFLICT (division_id) DO UPDATE SET
                country    = EXCLUDED.country,
                label      = EXCLUDED.label,
                slug       = EXCLUDED.slug,
                population = EXCLUDED.population,
                wikidata   = EXCLUDED.wikidata,
                division_class = EXCLUDED.division_class,
                geometry   = EXCLUDED.geometry,
                bbox_xmin  = EXCLUDED.bbox_xmin,
                bbox_ymin  = EXCLUDED.bbox_ymin,
                bbox_xmax  = EXCLUDED.bbox_xmax,
                bbox_ymax  = EXCLUDED.bbox_ymax
            RETURNING (xmax = 0) AS created
            """,
            country,
        )
        # ON COMMIT DROP does not fire when the caller's transaction goes on.
        await conn.execute("DROP TABLE import_localities")
    created = sum(1 for row in upserted if row["created"])
    return StoredCities(
        created=created,
        updated=len(upserted) - created,
        deleted=int(deleted.rsplit(" ", 1)[-1]),
    )


def locate(
    points: Sequence[tuple[int, float, float]],
    areas: Sequence[tuple[int, bytes, bool]],
) -> dict[int, int]:
    """The area that contains each point, by point id.

    Args:
        points: ``(id, longitude, latitude)`` of each point.
        areas: ``(id, WKB geometry, preferred)`` of each area.

    Returns:
        The id of the area that contains each point that one contains.  Of
        several, a preferred area comes first, then the smallest.  A point
        that no area contains, such as an agency on a pier, gets the nearest
        area within :data:`NEAREST_WITHIN`; of the areas no more than
        :data:`SAME_DISTANCE` farther than the nearest, as overlapping areas
        with the same coastline are, a preferred one comes first, then the
        smallest.  A point farther from every area gets none.
    """
    if not points or not areas:
        return {}
    con = connect_duckdb()
    try:
        con.execute(
            """
            CREATE TABLE area AS
            SELECT id, geometry, preferred, ST_Area(geometry) AS size
            FROM (SELECT unnest($ids) AS id,
                         ST_GeomFromWKB(unnest($wkb)) AS geometry,
                         unnest($preferred) AS preferred)
            """,
            {
                "ids": [a[0] for a in areas],
                "wkb": [a[1] for a in areas],
                "preferred": [a[2] for a in areas],
            },
        )
        con.execute(
            """
            CREATE TABLE point AS
            SELECT unnest($ids) AS id, ST_Point(unnest($lng), unnest($lat)) AS geometry
            """,
            {
                "ids": [p[0] for p in points],
                "lng": [p[1] for p in points],
                "lat": [p[2] for p in points],
            },
        )
        located = dict(
            con.execute(
                """
                SELECT p.id, a.id
                FROM point p
                JOIN area a ON ST_Contains(a.geometry, p.geometry)
                QUALIFY row_number() OVER (
                    PARTITION BY p.id ORDER BY a.preferred DESC, a.size, a.id
                ) = 1
                """
            ).fetchall()
        )
        if len(located) < len(points):
            located.update(_nearest(con, list(located)))
    finally:
        con.close()
    return located


def _nearest(con: duckdb.DuckDBPyConnection, located: Sequence[int]) -> dict[int, int]:
    """The nearest area within :data:`NEAREST_WITHIN` of each point not in *located*.

    Reads the tables ``point`` and ``area`` of :func:`locate`.  Distances are
    in metres, in :data:`METRIC_CRS`.
    """
    transform = f"ST_Transform(geometry, 'EPSG:4326', '{METRIC_CRS}', always_xy := true)"
    con.execute(
        f"""
        CREATE TABLE outside AS
        SELECT id, geometry, ST_X(geometry) AS x, ST_Y(geometry) AS y
        FROM (SELECT id, {transform} AS geometry FROM point WHERE id NOT IN (SELECT unnest($ids)))
        """,
        {"ids": list(located)},
    )
    con.execute(
        f"""
        CREATE TABLE metric AS
        SELECT id, preferred, size, geometry,
               ST_XMin(geometry) AS xmin, ST_XMax(geometry) AS xmax,
               ST_YMin(geometry) AS ymin, ST_YMax(geometry) AS ymax
        FROM (SELECT id, preferred, size, {transform} AS geometry FROM area)
        """
    )
    rows = con.execute(
        """
        WITH near AS (
            SELECT o.id AS point_id, a.id AS area_id, a.preferred, a.size,
                   ST_Distance(a.geometry, o.geometry) AS metres
            FROM outside o
            JOIN metric a ON o.x BETWEEN a.xmin - $within AND a.xmax + $within
                         AND o.y BETWEEN a.ymin - $within AND a.ymax + $within
        ),
        within AS (
            SELECT *, min(metres) OVER (PARTITION BY point_id) AS least
            FROM near
            WHERE metres <= $within
        )
        SELECT point_id, area_id
        FROM within
        WHERE metres <= least + $same
        QUALIFY row_number() OVER (
            PARTITION BY point_id ORDER BY preferred DESC, size, area_id
        ) = 1
        """,
        {"within": NEAREST_WITHIN, "same": SAME_DISTANCE},
    ).fetchall()
    return dict(rows)


async def assign_place_cities(conn: asyncpg.Connection, country: str) -> int:
    """Give each place with coordinates in *country* the city that contains it.

    The places tested are those inside the bounding box of the cities of the
    country that have no city or a city of the country; one that no city of
    the country contains gets the nearest one within :data:`NEAREST_WITHIN`
    (:func:`locate`), and is left without a city when none is that near.

    Returns:
        The number of places whose city changed.
    """
    country = country.upper()
    areas = await conn.fetch(
        "SELECT id, geometry, division_class IS NOT NULL AS preferred FROM cities"
        " WHERE country = $1",
        country,
    )
    if not areas:
        return 0
    places = await conn.fetch(
        """
        WITH extent AS (
            SELECT min(bbox_xmin) AS xmin, min(bbox_ymin) AS ymin,
                   max(bbox_xmax) AS xmax, max(bbox_ymax) AS ymax
            FROM cities
            WHERE country = $1
        )
        SELECT p.id, p.lng, p.lat, p.city_id
        FROM places p
        CROSS JOIN extent e
        LEFT JOIN cities c ON c.id = p.city_id
        WHERE p.lng BETWEEN e.xmin AND e.xmax
          AND p.lat BETWEEN e.ymin AND e.ymax
          AND (p.city_id IS NULL OR c.country = $1)
        """,
        country,
    )
    located = await asyncio.to_thread(
        locate,
        [(p["id"], p["lng"], p["lat"]) for p in places],
        [(a["id"], a["geometry"], a["preferred"]) for a in areas],
    )
    changes = [
        (p["id"], located.get(p["id"])) for p in places if located.get(p["id"]) != p["city_id"]
    ]
    if changes:
        await conn.execute(
            """
            UPDATE places p SET city_id = m.city_id
            FROM unnest($1::int[], $2::int[]) AS m (place_id, city_id)
            WHERE p.id = m.place_id
            """,
            [c[0] for c in changes],
            [c[1] for c in changes],
        )
    return len(changes)


async def import_cities(
    conn: asyncpg.Connection,
    country: str,
    release: str,
    releases: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> CityImport:
    """Import the localities of *country* from an Overture release as its cities.

    A locality takes the Wikidata population of its Wikidata id where there is
    one, else that of Overture (:func:`fetch_populations`, with *client* when
    given).  The places of the country then get their city by their
    coordinates (:func:`assign_place_cities`), and *release* is stored as the
    release of the cities of the country (``countries.cities_release``),
    unless the release has no locality of it.

    Raises:
        WikidataError: The Wikidata read failed; the cities are left as they are.
    """
    country = country.upper()
    localities = await asyncio.to_thread(fetch_localities, country, release, releases)
    populations = await fetch_populations(
        (loc.wikidata for loc in localities if loc.wikidata), client
    )
    localities = [
        replace(loc, population=populations[loc.wikidata]) if loc.wikidata in populations else loc
        for loc in localities
    ]
    from_wikidata = sum(1 for loc in localities if loc.wikidata in populations)
    from_overture = sum(
        1 for loc in localities if loc.wikidata not in populations and loc.population is not None
    )
    stored = await store_localities(conn, country, localities)
    if localities:
        await conn.execute(
            "UPDATE countries SET cities_release = $2 WHERE iso = $1", country, release
        )
    located = await assign_place_cities(conn, country)
    logger.info(
        "Imported %d localities of %s from Overture %s: %d created, %d updated, %d deleted; "
        "populations: %d from Wikidata, %d from Overture; %d places got another city",
        len(localities),
        country,
        release,
        stored.created,
        stored.updated,
        stored.deleted,
        from_wikidata,
        from_overture,
        located,
    )
    return CityImport(
        country, release, len(localities), stored, located, from_wikidata, from_overture
    )


async def ensure_cities(
    conn: asyncpg.Connection,
    country: str,
    release: str,
    releases: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> CityImport | None:
    """Import the cities of *country* from *release* unless it has them from it or a later one.

    A country without cities is imported, and one whose cities have no stored
    release: they were imported before the release was stored.

    Returns:
        The import, or ``None`` when the cities were current.
    """
    country = country.upper()
    row = await conn.fetchrow(
        "SELECT cities_release,"
        " EXISTS (SELECT 1 FROM cities WHERE country = countries.iso) AS has_cities"
        " FROM countries WHERE iso = $1",
        country,
    )
    current = row is not None and row["cities_release"] is not None
    if current and row["has_cities"] and row["cities_release"] >= release:
        return None
    return await import_cities(conn, country, release, releases, client)

"""Discovery sources: each refreshes the places of a country at once.

A source has a ``name``, the ``places.source`` of its places, the name of its
latest release (``latest_release``), and ``refresh``, which reads every place
of a country from that release and makes them the places of the source in the
country (:func:`agency_audit.places.refresh_places`).  :data:`SOURCES` holds
the sources by name; ``AGENCY_AUDIT_DISCOVERY_SOURCES`` names those that run.

The release a source last refreshed in a country is stored in
``place_refreshes``, with the refresh time: the tick refreshes an active
country whose stored release is older than the latest, the one refreshed the
longest ago first (:func:`due_refresh`).  A failed refresh is stored in
``place_refresh_failures``: a country whose refresh of a release failed is
tried again only after :data:`RETRY_AFTER`, and after the countries that did
not fail, so it holds up no other country.  A person can ask on the dashboard
to retry a failed refresh at the next tick (``retry_requested_at``): the
failure is then due before every other refresh, and a new failure waits
:data:`RETRY_AFTER` again.  :func:`run_refresh` runs a refresh
and stores its failure; :func:`refresh_country` refreshes one country by every
source whose latest release it does not have yet (``agency-audit discover`` and
the discovery phase of ``agency-audit run``).

The Overture Maps Places source (:class:`OvertureSource`) reads a country with
DuckDB, pushed down to the Parquet files on S3: the places in the bounding box
of the cities of the country with that country in their first address, in the
real-estate categories, and not permanently closed.  The refresh imports the
cities of the country from the release first, when it has none or they are
from an older release: a country without cities is not read.

The OpenStreetMap source (:class:`OsmSource`) downloads the Geofabrik extract
of a country, reads its real-estate agencies with pyosmium
(:mod:`agency_audit.osm`) and deletes the file.  Its release is the month, e.g.
``2026-12``: an active country is refreshed once a month.  An extract reaches
past the border of its country, so the refresh keeps the places inside the
area of the country, which the import of its cities stores.  A country without
an area has its cities imported from the latest Overture release first, as the
Overture refresh does, so neither source waits for the other.
"""

from __future__ import annotations

import asyncio
import logging
import tempfile
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import asyncpg
import httpx

from agency_audit import cities
from agency_audit.cities import OVERTURE_RELEASES, check_release, connect_duckdb, ensure_cities
from agency_audit.config import settings
from agency_audit.osm import download_extract, extract_url, read_osm_places
from agency_audit.places import Place, PlaceRefresh, refresh_places
from agency_audit.urls import IdentityRules, is_excluded, load_identity_rules

logger = logging.getLogger(__name__)

OVERTURE_CATEGORIES = (
    "real_estate_agent",
    "apartment_agent",
    "real_estate_service",
    "commercial_real_estate",
)
"""The Overture ``taxonomy.primary`` categories of real-estate agencies.

``real_estate_service`` and ``commercial_real_estate`` hold agencies too, such
as the branch pages of chains, so all four are read.
"""


RETRY_AFTER = timedelta(days=7)
"""How long a country whose refresh of a release failed waits before the next try."""


@dataclass(frozen=True)
class Bbox:
    """A bounding box in degrees of longitude and latitude."""

    xmin: float
    ymin: float
    xmax: float
    ymax: float


@dataclass(frozen=True)
class SourceRefresh:
    """The outcome of the refresh of a country by a source."""

    source: str
    country: str
    release: str
    found: int
    places: PlaceRefresh


class RefreshError(Exception):
    """A refresh failed.

    :func:`run_refresh` stores the failure (:func:`store_failure`), or logs
    that it could not.  The message is the error of the refresh, or the name of its exception
    class when the error has no message.
    """


@dataclass
class CountryRefresh:
    """The outcome of the refresh of a country by the configured sources.

    ``refreshed`` holds the refreshes that succeeded, ``current`` the sources
    whose latest release the country already has, and ``errors`` one message
    per source whose latest release could not be read or whose refresh failed.
    """

    country: str
    refreshed: list[SourceRefresh] = field(default_factory=list)
    current: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def found(self) -> int:
        """The number of places the refreshes found."""
        return sum(refresh.found for refresh in self.refreshed)

    @property
    def websites_created(self) -> int:
        """The number of websites the refreshes created."""
        return sum(refresh.places.websites.websites_created for refresh in self.refreshed)


class PlaceSource(Protocol):
    """A discovery source that refreshes the places of a country at once."""

    @property
    def name(self) -> str:
        """The ``places.source`` of the places of this source."""
        ...

    async def latest_release(self) -> str:
        """The name of the latest release of the source."""
        ...

    async def refresh(self, conn: asyncpg.Connection, country: str, release: str) -> SourceRefresh:
        """Make the places of *country* in *release* the places of this source there.

        A refresh that fails changes nothing and stores no release.  The
        release is stored (:func:`store_refresh`) in the transaction of
        :func:`agency_audit.places.refresh_places`: a place that the refresh
        kept without finding it is told by a ``last_seen`` older than the
        refresh time.
        """
        ...


async def country_bbox(conn: asyncpg.Connection, country: str) -> Bbox | None:
    """The bounding box of the cities of *country*; ``None`` when it has none."""
    row = await conn.fetchrow(
        "SELECT min(bbox_xmin) AS xmin, min(bbox_ymin) AS ymin,"
        " max(bbox_xmax) AS xmax, max(bbox_ymax) AS ymax FROM cities WHERE country = $1",
        country.upper(),
    )
    if row is None or row["xmin"] is None:
        return None
    return Bbox(row["xmin"], row["ymin"], row["xmax"], row["ymax"])


async def store_refresh(
    conn: asyncpg.Connection, source: str, country: str, release: str, places: int
) -> None:
    """Store *release* as the release of *source* last refreshed in *country*, now.

    A failed refresh of *source* in *country* stored before is forgotten.
    """
    await conn.execute(
        """
        INSERT INTO place_refreshes (source, country, release, places)
        VALUES ($1, $2, $3, $4)
        ON CONFLICT (source, country) DO UPDATE SET
            release      = EXCLUDED.release,
            places       = EXCLUDED.places,
            refreshed_at = now()
        """,
        source,
        country.upper(),
        release,
        places,
    )
    await conn.execute(
        "DELETE FROM place_refresh_failures WHERE source = $1 AND country = $2",
        source,
        country.upper(),
    )


async def store_failure(
    conn: asyncpg.Connection, source: str, country: str, release: str, error: str
) -> None:
    """Store that the refresh of *release* by *source* in *country* failed, now, with *error*.

    A retry requested before (``retry_requested_at``) is forgotten: the next
    try waits :data:`RETRY_AFTER` again, unless a person asks again.
    """
    await conn.execute(
        """
        INSERT INTO place_refresh_failures (source, country, release, error)
        VALUES ($1, $2, $3, $4)
        ON CONFLICT (source, country) DO UPDATE SET
            release            = EXCLUDED.release,
            error              = EXCLUDED.error,
            failed_at          = now(),
            retry_requested_at = NULL
        """,
        source,
        country.upper(),
        release,
        error,
    )


async def due_refresh(
    conn: asyncpg.Connection, releases: Mapping[str, str], countries: Sequence[str]
) -> tuple[str, str] | None:
    """The source and the country of *countries* whose refresh has been due the longest.

    *releases* maps each source to its latest release.  A country is due for a
    source when its stored release of that source is older, or when the source
    never refreshed it.  The release names of a source sort by date (Overture
    ``YYYY-MM-DD.N``, OpenStreetMap ``YYYY-MM``), so the comparison is that of
    the names.

    Of the due, a country never refreshed comes first, then the one refreshed
    the longest ago, whatever the source: no country and no source waits for
    the others forever.  The order of *countries*, then that of *releases*,
    decides between equals.  A country whose refresh of the release failed less
    than :data:`RETRY_AFTER` ago is not due; one whose refresh failed longer
    ago is due after every refresh that did not fail.  A failure whose retry a
    person requested (``retry_requested_at``) is due at once, before every
    other refresh, the one requested first first; when the source has a newer
    release since, the retry refreshes that release.
    """
    row = await conn.fetchrow(
        """
        SELECT s.source, c.country
        FROM unnest($1::text[], $2::text[]) WITH ORDINALITY AS s(source, release, position)
        CROSS JOIN unnest($3::text[]) WITH ORDINALITY AS c(country, rank)
        LEFT JOIN place_refreshes r ON r.source = s.source AND r.country = c.country
        LEFT JOIN place_refresh_failures f ON f.source = s.source AND f.country = c.country
        WHERE (r.release IS NULL OR r.release < s.release COLLATE "C")
          -- A failure of an older release does not count.
          AND (f.release IS DISTINCT FROM s.release
               OR f.retry_requested_at IS NOT NULL
               OR f.failed_at <= now() - $4::interval)
        ORDER BY f.retry_requested_at NULLS LAST,
                 f.release IS NOT DISTINCT FROM s.release,
                 r.refreshed_at NULLS FIRST, c.rank, s.position
        LIMIT 1
        """,
        list(releases),
        list(releases.values()),
        [country.upper() for country in countries],
        RETRY_AFTER,
    )
    return None if row is None else (row["source"], row["country"])


def _address(address: Mapping[str, Any] | None) -> str | None:
    """One line of an Overture address: the street, then the postcode and locality."""
    if not address:
        return None
    town = " ".join(p for p in (address.get("postcode"), address.get("locality")) if p)
    line = ", ".join(p for p in (address.get("freeform"), town) if p)
    return line or None


def _website(websites: Sequence[str] | None, rules: IdentityRules) -> str | None:
    """The first of *websites* that is not on an excluded domain by *rules*."""
    return next((url for url in websites or () if url and not is_excluded(url, rules=rules)), None)


def fetch_overture_places(
    country: str, release: str, bbox: Bbox, rules: IdentityRules, releases: str | None = None
) -> list[Place]:
    """Read the real-estate places of *country* from an Overture release.

    A place is read when its first address is in *country*, its primary
    category is one of :data:`OVERTURE_CATEGORIES` and it is not permanently
    closed; its URL is its first website not on an excluded domain, ``None``
    when it has none.  The bounding box lets DuckDB skip the Parquet row
    groups of other areas: without it, every row group of the release would
    be read.

    Args:
        country: ISO code, e.g. ``ES``.
        release: The release, e.g. ``2026-11-18.0``.
        bbox: The bounding box of the country.
        rules: The identity overrides, for the excluded domains.
        releases: The directory of the releases; :data:`OVERTURE_RELEASES` by default.

    Raises:
        ValueError: *release* is not an Overture release name.
    """
    check_release(release)
    country = country.upper()
    places = f"{releases or OVERTURE_RELEASES}/{release}/theme=places/type=place"
    parameters: dict[str, Any] = {
        "country": country,
        "categories": list(OVERTURE_CATEGORIES),
        "xmin": bbox.xmin,
        "ymin": bbox.ymin,
        "xmax": bbox.xmax,
        "ymax": bbox.ymax,
    }
    con = connect_duckdb()
    try:
        rows = con.execute(
            f"""
            SELECT id, names."primary", websites, phones, addresses[1], confidence,
                   ST_X(geometry), ST_Y(geometry), taxonomy."primary", operating_status
            FROM read_parquet('{places}/*', hive_partitioning = 1)
            WHERE addresses[1].country = $country
              AND list_contains($categories, taxonomy."primary")
              AND operating_status IS DISTINCT FROM 'permanently_closed'
              AND bbox.xmax >= $xmin AND bbox.xmin <= $xmax
              AND bbox.ymax >= $ymin AND bbox.ymin <= $ymax
            ORDER BY id
            """,
            parameters,
        ).fetchall()
    finally:
        con.close()
    return [
        Place(
            source=OvertureSource.name,
            source_id=row[0],
            url=_website(row[2], rules),
            name=row[1],
            address=_address(row[4]),
            phone=row[3][0] if row[3] else None,
            lat=row[7],
            lng=row[6],
            confidence=row[5],
            country=country,
            raw={
                "release": release,
                "category": row[8],
                "operating_status": row[9],
                "websites": row[2],
                "phones": row[3],
                "address": row[4],
            },
        )
        for row in rows
    ]


class OvertureSource:
    """Overture Maps Places, read per country with DuckDB from S3.

    Args:
        releases: The directory of the releases; :data:`OVERTURE_RELEASES` by default.
    """

    name = "overture"

    def __init__(self, releases: str | None = None) -> None:
        self.releases = releases

    async def latest_release(self) -> str:
        """The newest Overture release, by the STAC catalog."""
        release: str = await cities.latest_release()
        return release

    async def refresh(self, conn: asyncpg.Connection, country: str, release: str) -> SourceRefresh:
        """Make the Overture places of *country* in *release* its ``overture`` places.

        The cities of the country are imported from *release* first when it has
        none or they are from an older release
        (:func:`agency_audit.cities.ensure_cities`): they give the read its
        bounding box and the places their city.  The import is not undone when
        the refresh of the places fails after it.

        Raises:
            ValueError: *release* has no city of *country*, so no bounding box to read.
        """
        country = country.upper()
        await ensure_cities(conn, country, release, self.releases)
        bbox = await country_bbox(conn, country)
        if bbox is None:
            raise ValueError(f"{country} has no cities in Overture release {release}")
        rules = await load_identity_rules(conn)
        places = await asyncio.to_thread(
            fetch_overture_places, country, release, bbox, rules, self.releases
        )
        async with conn.transaction():
            refreshed = await refresh_places(conn, self.name, country, places)
            await store_refresh(conn, self.name, country, release, len(places))
        return SourceRefresh(self.name, country, release, len(places), refreshed)


class OsmSource:
    """OpenStreetMap, read per country from its Geofabrik extract.

    Args:
        client: The HTTP client of the Geofabrik index and download; one of its
            own by default.
        releases: The directory of the Overture releases that the area of a
            country is imported from; :data:`OVERTURE_RELEASES` by default.
    """

    name = "osm"

    def __init__(
        self, client: httpx.AsyncClient | None = None, releases: str | None = None
    ) -> None:
        self.client = client
        self.releases = releases

    async def latest_release(self) -> str:
        """The current month in UTC, e.g. ``2026-12``: a country is refreshed once a month."""
        return datetime.now(UTC).strftime("%Y-%m")

    @asynccontextmanager
    async def _client(self) -> AsyncIterator[httpx.AsyncClient]:
        if self.client is not None:
            yield self.client
            return
        timeout = httpx.Timeout(60, connect=30)
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            yield client

    async def refresh(self, conn: asyncpg.Connection, country: str, release: str) -> SourceRefresh:
        """Make the OpenStreetMap places of the Geofabrik extract of *country* its ``osm`` places.

        The extract is downloaded to ``AGENCY_AUDIT_OSM_DOWNLOAD_DIR`` and
        deleted once read, whether the read succeeds or fails.  An extract
        reaches past the border, e.g. that of Ireland holds Northern Ireland,
        so :func:`agency_audit.places.refresh_places` leaves out a place
        outside the area of the country (``countries.geometry``), or without
        coordinates.  A country without an area has its cities and its area
        imported from the latest Overture release first
        (:func:`agency_audit.cities.ensure_cities`); the import is not undone
        when the refresh fails after it.

        Raises:
            ValueError: The latest Overture release has no area of *country*,
                or Geofabrik has no extract of it.
        """
        country = country.upper()
        area = await self._area(conn, country)
        rules = await load_identity_rules(conn)
        async with self._client() as client:
            url = await extract_url(client, country)
            with tempfile.TemporaryDirectory(
                prefix="agency-audit-osm-", dir=settings.osm_download_dir or None
            ) as directory:
                path = Path(directory) / f"{country.lower()}.osm.pbf"
                size = await download_extract(client, url, path)
                logger.info("Downloaded %s: %d bytes", url, size)
                read = await asyncio.to_thread(read_osm_places, path, country, rules, release)
        async with conn.transaction():
            refreshed = await refresh_places(conn, self.name, country, read, area=area)
            found = len(read) - refreshed.outside
            await store_refresh(conn, self.name, country, release, found)
        return SourceRefresh(self.name, country, release, found, refreshed)

    async def _area(self, conn: asyncpg.Connection, country: str) -> bytes:
        """The area of *country*; imported with its cities from the latest Overture release if none.

        Raises:
            ValueError: The latest Overture release has no area of *country*.
        """
        query = "SELECT geometry FROM countries WHERE iso = $1"
        area: bytes | None = await conn.fetchval(query, country)
        if area is not None:
            return area
        release = await cities.latest_release()
        await ensure_cities(conn, country, release, self.releases)
        area = await conn.fetchval(query, country)
        if area is None:
            raise ValueError(f"Overture release {release} has no area of {country}")
        return area


SOURCES: dict[str, Callable[[], PlaceSource]] = {
    OvertureSource.name: OvertureSource,
    OsmSource.name: OsmSource,
}
"""The discovery sources by name."""


async def run_refresh(
    pool: asyncpg.Pool, source: PlaceSource, country: str, release: str
) -> SourceRefresh:
    """Refresh the places of *country* from *release* of *source*; store a failure.

    Raises:
        RefreshError: The refresh failed.  The failure is stored on a fresh
            connection, since the refresh may have failed because its own
            connection died; a failure to store it is logged.
    """
    country = country.upper()
    try:
        async with pool.acquire() as conn:
            return await source.refresh(conn, country, release)
    except Exception as exc:
        logger.exception("The %s refresh of %s failed", source.name, country)
        error = str(exc) or type(exc).__name__
        try:
            async with pool.acquire() as conn:
                await store_failure(conn, source.name, country, release, error)
        except Exception:
            logger.exception(
                "The failed %s refresh of %s could not be stored", source.name, country
            )
        raise RefreshError(error) from exc


async def refresh_country(pool: asyncpg.Pool, country: str) -> CountryRefresh:
    """Refresh *country* by each configured source whose latest release it does not have.

    The sources of ``AGENCY_AUDIT_DISCOVERY_SOURCES`` run in its order; a source
    whose release stored for the country (``place_refreshes``) is its latest is
    left out, as is one whose stored release is newer (release names sort by
    date).  Unlike the tick (:func:`due_refresh`), a refresh that failed is
    tried again at once.  A source that fails does not stop the others.
    """
    country = country.upper()
    result = CountryRefresh(country)
    for source in configured_sources():
        try:
            release = await source.latest_release()
        except Exception as exc:
            logger.exception("The latest release of %s could not be read", source.name)
            result.errors.append(f"latest {source.name} release unknown: {exc}")
            continue
        stored = await pool.fetchval(
            "SELECT release FROM place_refreshes WHERE source = $1 AND country = $2",
            source.name,
            country,
        )
        if stored is not None and stored >= release:
            logger.info("%s has the latest %s release, %s", country, source.name, release)
            result.current.append(source.name)
            continue
        logger.info("Refreshing the %s places of %s from release %s", source.name, country, release)
        try:
            result.refreshed.append(await run_refresh(pool, source, country, release))
        except RefreshError as exc:
            result.errors.append(f"{source.name} refresh of {country} from {release} failed: {exc}")
    return result


def configured_sources() -> list[PlaceSource]:
    """The sources of ``AGENCY_AUDIT_DISCOVERY_SOURCES``, in its order.

    A name without a source in :data:`SOURCES` is skipped with a warning.
    """
    sources = []
    for name in settings.discovery_sources:
        factory = SOURCES.get(name)
        if factory is None:
            logger.warning("Discovery source %r is not available; skipped", name)
            continue
        sources.append(factory())
    return sources

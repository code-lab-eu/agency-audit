"""Discovery sources: each refreshes the places of a country at once.

A source has a ``name``, the ``places.source`` of its places, the name of its
latest release (``latest_release``), and ``refresh``, which reads every place
of a country from that release and makes them the places of the source in the
country (:func:`agency_audit.places.refresh_places`).  :data:`SOURCES` holds
the sources by name; ``AGENCY_AUDIT_DISCOVERY_SOURCES`` names those that run.

The release a source last refreshed in a country is stored in
``place_refreshes``, with the refresh time: the daily run refreshes an active
country whose stored release is older than the latest (:func:`due_country`).
A failed refresh is stored in ``place_refresh_failures``: a country whose
refresh of a release failed is tried again only after :data:`RETRY_AFTER`,
and after the countries that did not fail, so it holds up no other country.

The Overture Maps Places source (:class:`OvertureSource`) reads a country with
DuckDB, pushed down to the Parquet files on S3: the places in the bounding box
of the cities of the country with that country in their first address, in the
real-estate categories, and not permanently closed.  The cities must be
imported first: a country without them is not read.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Protocol

import asyncpg

from agency_audit import cities
from agency_audit.cities import OVERTURE_RELEASES, check_release, connect_duckdb
from agency_audit.config import settings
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

        A refresh that fails changes nothing and stores no release.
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
    """Store that the refresh of *release* by *source* in *country* failed, now, with *error*."""
    await conn.execute(
        """
        INSERT INTO place_refresh_failures (source, country, release, error)
        VALUES ($1, $2, $3, $4)
        ON CONFLICT (source, country) DO UPDATE SET
            release   = EXCLUDED.release,
            error     = EXCLUDED.error,
            failed_at = now()
        """,
        source,
        country.upper(),
        release,
        error,
    )


async def due_country(
    conn: asyncpg.Connection, source: str, release: str, countries: Sequence[str]
) -> str | None:
    """The first of *countries* whose stored release of *source* is older than *release*.

    A country never refreshed by the source is due.  Release names sort by
    date (``YYYY-MM-DD.N``), so the comparison is that of the names.  A
    country whose refresh of *release* failed less than :data:`RETRY_AFTER`
    ago is not due; one whose refresh failed longer ago is due after every
    country whose refresh of *release* did not fail.
    """
    stored = {
        row["country"]: row["release"]
        for row in await conn.fetch(
            "SELECT country, release FROM place_refreshes WHERE source = $1", source
        )
    }
    failed = {
        row["country"]: row["waiting"]
        for row in await conn.fetch(
            "SELECT country, failed_at > now() - $3::interval AS waiting"
            " FROM place_refresh_failures WHERE source = $1 AND release = $2",
            source,
            release,
            RETRY_AFTER,
        )
    }
    due = []
    for country in (c.upper() for c in countries):
        last = stored.get(country)
        if (last is None or last < release) and not failed.get(country, False):
            due.append(country)
    return min(due, key=lambda country: country in failed, default=None)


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

        Raises:
            ValueError: *country* has no cities, so no bounding box to read.
        """
        country = country.upper()
        bbox = await country_bbox(conn, country)
        if bbox is None:
            raise ValueError(
                f"{country} has no cities: import them first with agency-audit import-cities"
            )
        rules = await load_identity_rules(conn)
        places = await asyncio.to_thread(
            fetch_overture_places, country, release, bbox, rules, self.releases
        )
        async with conn.transaction():
            refreshed = await refresh_places(conn, self.name, country, places)
            await store_refresh(conn, self.name, country, release, len(places))
        return SourceRefresh(self.name, country, release, len(places), refreshed)


SOURCES: dict[str, Callable[[], PlaceSource]] = {
    OvertureSource.name: OvertureSource,
}
"""The discovery sources by name."""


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

"""Database helpers shared by tests."""

from __future__ import annotations

import struct

import asyncpg


def square_wkb(lng: float, lat: float, half: float = 0.05) -> bytes:
    """A square polygon centred on (*lng*, *lat*) as little-endian WKB."""
    ring = [
        (lng - half, lat - half),
        (lng + half, lat - half),
        (lng + half, lat + half),
        (lng - half, lat + half),
        (lng - half, lat - half),
    ]
    return struct.pack("<BIII", 1, 3, 1, len(ring)) + b"".join(
        struct.pack("<dd", x, y) for x, y in ring
    )


async def insert_city(
    conn: asyncpg.Connection,
    slug: str,
    population: int | None = None,
    *,
    country: str = "BG",
    label: str | None = None,
    lng: float = 0.0,
    lat: float = 0.0,
    half: float = 0.05,
    division_class: str | None = "city",
) -> int:
    """Insert a city as ``agency-audit import-cities`` does, with a square area.

    The area is a square of side ``2 * half`` degrees centred on (*lng*, *lat*);
    the division id is ``test-{country}-{slug}``.  A city with this country and
    slug is returned as it is.

    Returns:
        The city id.
    """
    city_id: int = await conn.fetchval(
        """
        INSERT INTO cities (country, division_id, label, slug, population,
                            division_class, geometry,
                            bbox_xmin, bbox_ymin, bbox_xmax, bbox_ymax)
        VALUES ($1, 'test-' || $1 || '-' || $2, $3, $2, $4, $5, $6,
                $7::float8 - $9::float8, $8::float8 - $9::float8,
                $7::float8 + $9::float8, $8::float8 + $9::float8)
        ON CONFLICT (country, slug) DO UPDATE SET slug = EXCLUDED.slug
        RETURNING id
        """,
        country,
        slug,
        label if label is not None else slug.replace("-", " ").title(),
        population,
        division_class,
        square_wkb(lng, lat, half),
        lng,
        lat,
        half,
    )
    return city_id


async def set_country_geometry(
    conn: asyncpg.Connection, country: str, lng: float, lat: float, half: float
) -> None:
    """Make the area of *country* a square of side ``2 * half`` degrees centred on (*lng*, *lat*).

    The import of the cities stores the area with them (``countries.geometry``).
    """
    await conn.execute(
        "UPDATE countries SET geometry = $2 WHERE iso = $1", country, square_wkb(lng, lat, half)
    )


async def link_city(conn: asyncpg.Connection, website_id: int, city_id: int) -> None:
    """Link a website to a city as discovery does: with an active place of the website there.

    The cities of a website are the cities of its active places (the
    ``website_cities`` view).  Linking the same website and city twice is a no-op.
    """
    await conn.execute(
        """
        INSERT INTO places (source, source_id, url, url_key, name, city_id)
        SELECT 'osm', 'test-' || w.id || '-' || $2::int, w.url, w.url_key, w.label, $2
        FROM websites w
        WHERE w.id = $1
        ON CONFLICT (source, source_id) DO NOTHING
        """,
        website_id,
        city_id,
    )

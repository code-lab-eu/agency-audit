"""Place records: one ``places`` row per (source, source id).

A discovery source (Overture Maps Places, OpenStreetMap, and the Google Places
pipeline until it is removed) delivers place records with its own ids.  A place
belongs to the website whose ``url_key`` it carries (:func:`agency_audit.urls.website_key`
of the place URL and the country of its city); the ``websites`` row holds the
identity and the audit.  A place keeps its own URL, e.g. a branch page, while
its website is the registrable domain, with the home page of a place host as
its URL (:func:`agency_audit.urls.website_url`).  A place whose URL is on an excluded
domain (a portal or a social network) is not recorded.

The cities of a website are the cities of its active places (the
``website_cities`` view); its display name, phone and address come from its
active place with the highest confidence, OpenStreetMap records last (the
``website_place`` view).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import asyncpg

from agency_audit.urls import is_excluded, is_home_host, website_key, website_url

PLACE_SOURCES = ("overture", "osm", "google")
"""The values of ``places.source``, as its CHECK constraint allows them."""


@dataclass(frozen=True)
class Place:
    """A place record as a source delivers it.

    ``url`` is the URL as the source gives it, e.g. the branch URL
    ``https://www.redpiso.es/oficina/madrid-retiro``; ``raw`` is the source record.
    """

    source: str
    source_id: str
    url: str
    name: str | None = None
    address: str | None = None
    phone: str | None = None
    lat: float | None = None
    lng: float | None = None
    confidence: float | None = None
    city_id: int | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RecordedPlace:
    """The rows :func:`record_place` wrote."""

    place_id: int
    website_id: int
    website_created: bool


async def record_place(conn: asyncpg.Connection, place: Place) -> RecordedPlace | None:
    """Store a place and make sure its website exists.

    A place seen before is updated with the new record, marked seen now and
    active again; it keeps the city it was first recorded with, so a place
    found by the searches of two cities stays in the first one.  A website is
    created, with the place name as its label and the home page of the place
    host as its URL, when no website has the ``url_key`` of the place: the key
    of its URL for the country of its city.  A website whose URL is on a branch
    subdomain takes the home page of a place on the registrable domain itself.

    Returns:
        The rows written, or ``None`` when the place URL is on an excluded
        domain (:func:`agency_audit.urls.is_excluded`): such a place and its
        website are left out.

    Raises:
        ValueError: The source is not one of :data:`PLACE_SOURCES`, or the
            source id is empty.
    """
    if place.source not in PLACE_SOURCES:
        raise ValueError(f"unknown place source: {place.source!r}")
    if not place.source_id:
        raise ValueError("empty place source id")

    if is_excluded(place.url):
        return None

    async with conn.transaction():
        # The city of a place seen before stays the one it was first recorded with.
        country: str | None = await conn.fetchval(
            """
            SELECT country FROM cities
            WHERE id = coalesce(
                (SELECT city_id FROM places WHERE source = $1 AND source_id = $2), $3
            )
            """,
            place.source,
            place.source_id,
            place.city_id,
        )
        url_key = website_key(place.url, country)
        place_id: int = await conn.fetchval(
            """
            INSERT INTO places (source, source_id, url, url_key, name, address, phone,
                                lat, lng, confidence, city_id, raw)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12::jsonb)
            ON CONFLICT (source, source_id) DO UPDATE SET
                url        = EXCLUDED.url,
                url_key    = EXCLUDED.url_key,
                name       = EXCLUDED.name,
                address    = EXCLUDED.address,
                phone      = EXCLUDED.phone,
                lat        = EXCLUDED.lat,
                lng        = EXCLUDED.lng,
                confidence = EXCLUDED.confidence,
                city_id    = coalesce(places.city_id, EXCLUDED.city_id),
                raw        = EXCLUDED.raw,
                last_seen  = now(),
                retired_at = NULL
            RETURNING id
            """,
            place.source,
            place.source_id,
            place.url,
            url_key,
            place.name,
            place.address,
            place.phone,
            place.lat,
            place.lng,
            place.confidence,
            place.city_id,
            json.dumps(dict(place.raw), default=str),
        )
        website_id: int | None = await conn.fetchval(
            """
            INSERT INTO websites (url, url_key, label)
            VALUES ($1, $2, $3)
            ON CONFLICT (url_key) DO NOTHING
            RETURNING id
            """,
            website_url(place.url),
            url_key,
            place.name,
        )
        created = website_id is not None
        if website_id is None:
            website = await conn.fetchrow(
                "SELECT id, url FROM websites WHERE url_key = $1", url_key
            )
            assert website is not None
            website_id = website["id"]
            if is_home_host(place.url) and not is_home_host(website["url"]):
                await conn.execute(
                    "UPDATE websites SET url = $2 WHERE id = $1",
                    website_id,
                    website_url(place.url),
                )
    assert website_id is not None
    return RecordedPlace(place_id=place_id, website_id=website_id, website_created=created)


async def log_found(
    conn: asyncpg.Connection, place: Place, recorded: RecordedPlace, search_query: str
) -> None:
    """Add the ``found`` row of a recorded place to ``discovery_log``; its agent is the source."""
    await conn.execute(
        """
        INSERT INTO discovery_log (city_id, website_id, place_id, agent, search_query, status)
        VALUES ($1, $2, $3, $4, $5, 'found')
        """,
        place.city_id,
        recorded.website_id,
        recorded.place_id,
        place.source,
        search_query,
    )

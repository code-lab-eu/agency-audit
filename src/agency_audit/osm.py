"""OpenStreetMap places from the Geofabrik country extracts.

The public Overpass API is meant for interactive use, and fails on country
queries; the country extracts of Geofabrik (``.osm.pbf``, e.g. Spain 1.5 GB,
Germany 4.9 GB) are downloaded instead and read locally with pyosmium.

:func:`extract_url` finds the extract of a country in the Geofabrik index,
:func:`download_extract` downloads it, and :func:`read_osm_places` reads the
real-estate agencies from it: the objects tagged ``office=estate_agent`` or
``shop=estate_agent`` (deprecated, still used).  A node is a place at its
location; a way or a relation is a place at the centroid of its nodes, the
nodes of its member ways included.  The source id of a place is its OSM type
and id: ``n<id>``, ``w<id>`` or ``r<id>``.

The read takes several passes over the file instead of a location index of
every node, which would take gigabytes for a large country: the tagged
objects first, then the member ways of the tagged relations, then the nodes of
the tagged and member ways.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

import httpx
import osmium
import osmium.filter

from agency_audit.places import Place
from agency_audit.urls import IdentityRules, is_excluded

logger = logging.getLogger(__name__)

GEOFABRIK_INDEX_URL = "https://download.geofabrik.de/index-v1-nogeom.json"
"""The index of the Geofabrik extracts, without their polygons."""

GEOFABRIK_IDS = {"XK": "kosovo"}
"""The Geofabrik extract of a country that the index lists without its ISO code.

San Marino has no extract of its own: it is in the one of Italy.
"""

AGENCY_TAGS = (("office", "estate_agent"), ("shop", "estate_agent"))
"""The tags of a real-estate agency; ``shop=estate_agent`` is deprecated, still used."""

WEBSITE_KEYS = ("website", "contact:website", "url", "brand:website")
"""The tags of the website of a place, in the order they are read."""

PHONE_KEYS = ("phone", "contact:phone")
"""The tags of the phone number of a place, in the order they are read."""

_TYPES = {"n": "node", "w": "way", "r": "relation"}


async def extract_url(client: httpx.AsyncClient, country: str) -> str:
    """The URL of the ``.osm.pbf`` extract of *country* by the Geofabrik index.

    The extract is the one whose ISO 3166-1 codes are those of *country*
    alone, or the one named in :data:`GEOFABRIK_IDS`.

    Raises:
        ValueError: Geofabrik has no extract of *country* alone.
    """
    country = country.upper()
    response = await client.get(GEOFABRIK_INDEX_URL)
    response.raise_for_status()
    for feature in response.json()["features"]:
        properties = feature["properties"]
        url = properties.get("urls", {}).get("pbf")
        if url and (
            properties.get("iso3166-1:alpha2") == [country]
            or properties.get("id") == GEOFABRIK_IDS.get(country)
        ):
            return str(url)
    raise ValueError(f"Geofabrik has no extract of {country}")


async def download_extract(client: httpx.AsyncClient, url: str, path: Path) -> int:
    """Download the extract at *url* to *path*; return its size in bytes.

    Raises:
        httpx.HTTPError: The download failed.
        ValueError: The download ended before the size the server announced.
    """
    async with client.stream("GET", url) as response:
        response.raise_for_status()
        expected = response.headers.get("content-length")
        size = 0
        with path.open("wb") as file:
            async for chunk in response.aiter_bytes(1 << 20):
                file.write(chunk)
                size += len(chunk)
    if expected is not None and size != int(expected):
        raise ValueError(f"download of {url} ended after {size} of {expected} bytes")
    return size


def _values(tags: Mapping[str, str], keys: Iterable[str]) -> list[str]:
    """The values of *keys* in *tags*, in their order; ``;`` separates the values of a key."""
    return [
        value.strip() for key in keys for value in tags.get(key, "").split(";") if value.strip()
    ]


def _website(tags: Mapping[str, str], rules: IdentityRules) -> str | None:
    """The first website of :data:`WEBSITE_KEYS` in *tags* not on an excluded domain."""
    return next(
        (url for url in _values(tags, WEBSITE_KEYS) if not is_excluded(url, rules=rules)), None
    )


def _address(tags: Mapping[str, str]) -> str | None:
    """One line of the address tags: the street and number, then the postcode and city."""
    if tags.get("addr:full"):
        return tags["addr:full"]
    street = " ".join(p for p in (tags.get("addr:street"), tags.get("addr:housenumber")) if p)
    town = " ".join(p for p in (tags.get("addr:postcode"), tags.get("addr:city")) if p)
    return ", ".join(p for p in (street, town) if p) or None


def _centroid(points: Iterable[tuple[float, float]]) -> tuple[float, float] | None:
    """The mean of the distinct *points*; ``None`` when there are none."""
    unique = list(dict.fromkeys(points))
    if not unique:
        return None
    return (
        sum(p[0] for p in unique) / len(unique),
        sum(p[1] for p in unique) / len(unique),
    )


def read_osm_places(path: Path, country: str, rules: IdentityRules, release: str) -> list[Place]:
    """Read the real-estate agencies of *country* from the extract at *path*.

    A place is an object with one of :data:`AGENCY_TAGS`, unless its
    ``addr:country`` names another country: an extract reaches past the
    border.  Its URL is its first website of :data:`WEBSITE_KEYS` not on an
    excluded domain, ``None`` when it has none.  A way or a relation is at the
    centroid of its distinct nodes; one whose nodes are all outside the
    extract has no coordinates.  A member relation of a relation is not read.

    Args:
        path: The ``.osm.pbf`` file.
        country: ISO code, e.g. ``ES``.
        rules: The identity overrides, for the excluded domains.
        release: The release of the refresh, kept in the raw record.
    """
    country = country.upper()
    # The tagged objects: (type, id) -> tags, with the node locations, way
    # nodes and relation members they need.
    tagged: dict[tuple[str, int], dict[str, str]] = {}
    locations: dict[int, tuple[float, float]] = {}
    way_nodes: dict[int, list[int]] = {}
    members: dict[int, list[tuple[str, int]]] = {}
    for obj in osmium.FileProcessor(str(path)).with_filter(osmium.filter.TagFilter(*AGENCY_TAGS)):
        tags = {tag.k: tag.v for tag in obj.tags}
        if tags.get("addr:country", country).strip().upper() != country:
            continue
        if isinstance(obj, osmium.osm.Node):
            tagged[("n", obj.id)] = tags
            if obj.location.valid():
                locations[obj.id] = (obj.location.lon, obj.location.lat)
        elif isinstance(obj, osmium.osm.Way):
            tagged[("w", obj.id)] = tags
            way_nodes[obj.id] = [node.ref for node in obj.nodes]
        elif isinstance(obj, osmium.osm.Relation):
            tagged[("r", obj.id)] = tags
            members[obj.id] = [(m.type, m.ref) for m in obj.members if m.type in ("n", "w")]

    member_ways = {ref for refs in members.values() for kind, ref in refs if kind == "w"}
    missing_ways = member_ways - way_nodes.keys()
    if missing_ways:
        for way in osmium.FileProcessor(str(path), osmium.osm.WAY).with_filter(
            osmium.filter.IdFilter(missing_ways)
        ):
            if isinstance(way, osmium.osm.Way):
                way_nodes[way.id] = [node.ref for node in way.nodes]

    needed = {ref for refs in way_nodes.values() for ref in refs}
    needed |= {ref for refs in members.values() for kind, ref in refs if kind == "n"}
    needed -= locations.keys()
    if needed:
        for node in osmium.FileProcessor(str(path), osmium.osm.NODE).with_filter(
            osmium.filter.IdFilter(needed)
        ):
            if isinstance(node, osmium.osm.Node) and node.location.valid():
                locations[node.id] = (node.location.lon, node.location.lat)

    def _nodes(kind: str, ref: int) -> list[int]:
        return [ref] if kind == "n" else way_nodes.get(ref, [])

    places = []
    for (kind, osm_id), tags in sorted(tagged.items()):
        if kind == "n":
            refs = [osm_id]
        elif kind == "w":
            refs = way_nodes[osm_id]
        else:
            refs = [node for member in members[osm_id] for node in _nodes(*member)]
        point = _centroid(locations[ref] for ref in refs if ref in locations)
        phones = _values(tags, PHONE_KEYS)
        raw: dict[str, Any] = {"release": release, "type": _TYPES[kind], "tags": tags}
        places.append(
            Place(
                source="osm",
                source_id=f"{kind}{osm_id}",
                url=_website(tags, rules),
                name=tags.get("name") or tags.get("brand"),
                address=_address(tags),
                phone=phones[0] if phones else None,
                lat=point[1] if point else None,
                lng=point[0] if point else None,
                country=country,
                raw=raw,
            )
        )
    return places

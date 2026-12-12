"""A local Geofabrik extract and index for tests.

:func:`write_extract` writes an ``.osm.pbf`` file with pyosmium, as Geofabrik
serves it; :func:`geofabrik` answers the requests of the OpenStreetMap source,
the index and the extracts, so that a test never downloads from Geofabrik.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import osmium
from osmium.osm.mutable import Node, Relation, Way

from agency_audit.osm import GEOFABRIK_INDEX_URL


@dataclass(frozen=True)
class OsmNode:
    """A node at (*lng*, *lat*) with *tags*."""

    id: int
    lng: float
    lat: float
    tags: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class OsmWay:
    """A way through the nodes *nodes*, with *tags*."""

    id: int
    nodes: Sequence[int]
    tags: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class OsmRelation:
    """A relation of *members*, each ``(type, id)`` with type ``n``, ``w`` or ``r``."""

    id: int
    members: Sequence[tuple[str, int]]
    tags: Mapping[str, str] = field(default_factory=dict)


def agency(id: int, lng: float, lat: float, **tags: str) -> OsmNode:
    """A node tagged ``office=estate_agent``, with *tags*, ``:`` written ``__`` in their keys."""
    return OsmNode(
        id,
        lng,
        lat,
        {"office": "estate_agent", **{k.replace("__", ":"): v for k, v in tags.items()}},
    )


def write_extract(
    path: Path,
    nodes: Sequence[OsmNode],
    ways: Sequence[OsmWay] = (),
    relations: Sequence[OsmRelation] = (),
) -> Path:
    """Write the objects to the ``.osm.pbf`` file *path*, in the order of an extract; return it."""
    writer = osmium.SimpleWriter(str(path), overwrite=True)
    try:
        for node in sorted(nodes, key=lambda n: n.id):
            writer.add_node(Node(id=node.id, location=(node.lng, node.lat), tags=dict(node.tags)))
        for way in sorted(ways, key=lambda w: w.id):
            writer.add_way(Way(id=way.id, nodes=list(way.nodes), tags=dict(way.tags)))
        for relation in sorted(relations, key=lambda r: r.id):
            writer.add_relation(
                Relation(
                    id=relation.id,
                    members=[(kind, ref, "") for kind, ref in relation.members],
                    tags=dict(relation.tags),
                )
            )
    finally:
        writer.close()
    return path


def served_url(country: str) -> str:
    """The URL of the test extract of *country*."""
    return f"https://download.geofabrik.de/europe/{country.lower()}-latest.osm.pbf"


def geofabrik_index(countries: Sequence[str]) -> dict[str, object]:
    """A Geofabrik index with an extract of each of *countries*, and one of two countries."""
    features: list[dict[str, object]] = [
        {
            "type": "Feature",
            "properties": {
                "id": country.lower(),
                "name": country,
                "iso3166-1:alpha2": [country],
                "parent": "europe",
                "urls": {"pbf": served_url(country)},
            },
        }
        for country in countries
    ]
    features.append(
        {
            "type": "Feature",
            "properties": {
                "id": "israel-and-palestine",
                "iso3166-1:alpha2": ["PS", "IL"],
                "urls": {"pbf": "https://download.geofabrik.de/asia/israel-and-palestine.osm.pbf"},
            },
        }
    )
    return {"type": "FeatureCollection", "features": features}


def geofabrik(
    extracts: Mapping[str, Path], requests: list[str] | None = None
) -> Callable[[httpx.Request], httpx.Response]:
    """A handler of ``httpx.MockTransport`` that serves Geofabrik: the index and *extracts*.

    *extracts* maps a country to its ``.osm.pbf`` file; the URL of each
    request goes to *requests*, when given.
    """
    by_url = {served_url(country): path for country, path in extracts.items()}

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if requests is not None:
            requests.append(url)
        if url == GEOFABRIK_INDEX_URL:
            return httpx.Response(200, json=geofabrik_index(list(extracts)))
        if url in by_url:
            return httpx.Response(200, content=by_url[url].read_bytes())
        return httpx.Response(404)

    return handle

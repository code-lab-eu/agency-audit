"""Tests for agency_audit.osm: OpenStreetMap places from the Geofabrik extracts.

The extracts are written with pyosmium (``tests/osm_helpers.py``) and served
by ``httpx.MockTransport``: a test never downloads from Geofabrik.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from agency_audit.osm import download_extract, extract_url, read_osm_places
from agency_audit.places import Place
from agency_audit.urls import IdentityRules
from tests.osm_helpers import (
    OsmNode,
    OsmRelation,
    OsmWay,
    agency,
    geofabrik,
    served_url,
    write_extract,
)

RULES = IdentityRules(excluded_domains=frozenset({"facebook.com"}))
RELEASE = "2026-12"


def _read(path: Path, country: str = "ES") -> dict[str, Place]:
    return {p.source_id: p for p in read_osm_places(path, country, RULES, RELEASE)}


# --- the read ---------------------------------------------------------------------


def test_read_osm_places_reads_an_agency_node(tmp_path: Path) -> None:
    path = write_extract(
        tmp_path / "es.osm.pbf",
        [
            agency(
                1,
                -3.70,
                40.41,
                name="Agencia Retiro",
                website="https://www.retiro-test.es/oficina",
                phone="+34 91 000; +34 91 001",
                addr__street="Calle Retiro",
                addr__housenumber="1",
                addr__postcode="28009",
                addr__city="Madrid",
            )
        ],
    )

    [place] = read_osm_places(path, "es", RULES, RELEASE)

    assert place.source == "osm"
    assert place.source_id == "n1"
    assert place.url == "https://www.retiro-test.es/oficina"
    assert place.name == "Agencia Retiro"
    assert place.address == "Calle Retiro 1, 28009 Madrid"
    assert place.phone == "+34 91 000"
    assert (place.lng, place.lat) == pytest.approx((-3.70, 40.41))
    assert place.country == "ES"
    assert place.confidence is None
    assert place.raw["release"] == RELEASE
    assert place.raw["type"] == "node"
    assert place.raw["tags"]["office"] == "estate_agent"  # type: ignore[index]


def test_read_osm_places_reads_both_agency_tags_only(tmp_path: Path) -> None:
    path = write_extract(
        tmp_path / "es.osm.pbf",
        [
            OsmNode(1, -3.70, 40.41, {"office": "estate_agent"}),
            OsmNode(2, -3.70, 40.41, {"shop": "estate_agent"}),
            OsmNode(3, -3.70, 40.41, {"office": "lawyer"}),
            OsmNode(4, -3.70, 40.41, {"disused:office": "estate_agent"}),
            OsmNode(5, -3.70, 40.41),
        ],
    )

    assert sorted(_read(path)) == ["n1", "n2"]


def test_read_osm_places_takes_the_website_keys_in_order(tmp_path: Path) -> None:
    path = write_extract(
        tmp_path / "es.osm.pbf",
        [
            agency(1, 0, 0, url="https://url-test.es", website="https://website-test.es"),
            agency(2, 0, 0, **{"contact__website": "https://contact-test.es", "url": "u-test.es"}),
            agency(3, 0, 0, brand__website="https://brand-test.es"),
            # An excluded domain is skipped, in a key and between the values of a key.
            agency(4, 0, 0, website="https://www.facebook.com/x", url="https://own-test.es"),
            agency(5, 0, 0, website="https://facebook.com/x;www.second-test.es"),
            agency(6, 0, 0, website="https://facebook.com/x"),
            agency(7, 0, 0),
        ],
    )

    urls = {source_id: p.url for source_id, p in _read(path).items()}

    assert urls == {
        "n1": "https://website-test.es",
        "n2": "https://contact-test.es",
        "n3": "https://brand-test.es",
        "n4": "https://own-test.es",
        "n5": "www.second-test.es",
        "n6": None,
        "n7": None,
    }


def test_read_osm_places_skips_an_agency_of_another_country(tmp_path: Path) -> None:
    path = write_extract(
        tmp_path / "es.osm.pbf",
        [
            agency(1, 0, 0, addr__country="es"),
            agency(2, 0, 0, addr__country="PT"),
            agency(3, 0, 0),
        ],
    )

    assert sorted(_read(path)) == ["n1", "n3"]


def test_read_osm_places_puts_a_way_at_the_centroid_of_its_nodes(tmp_path: Path) -> None:
    # A closed way: its first node is its last too, and counts once.
    path = write_extract(
        tmp_path / "es.osm.pbf",
        [
            OsmNode(1, 0.0, 0.0),
            OsmNode(2, 2.0, 0.0),
            OsmNode(3, 2.0, 2.0),
            OsmNode(4, 0.0, 2.0),
        ],
        ways=[
            OsmWay(10, [1, 2, 3, 4, 1], {"shop": "estate_agent", "name": "Edificio"}),
            # Its nodes are outside the extract.
            OsmWay(11, [98, 99], {"office": "estate_agent"}),
        ],
    )

    places = _read(path)

    building = places["w10"]
    assert (building.lng, building.lat) == pytest.approx((1.0, 1.0))
    assert building.raw["type"] == "way"
    assert (places["w11"].lng, places["w11"].lat) == (None, None)


def test_read_osm_places_puts_a_relation_at_the_centroid_of_its_members(tmp_path: Path) -> None:
    """The member ways of a relation are read in a pass of their own, then their nodes."""
    path = write_extract(
        tmp_path / "es.osm.pbf",
        [
            OsmNode(1, 0.0, 0.0),
            OsmNode(2, 4.0, 0.0),
            OsmNode(3, 4.0, 4.0),
            OsmNode(4, 0.0, 4.0),
            OsmNode(5, 2.0, 8.0),
        ],
        ways=[OsmWay(10, [1, 2, 3, 4, 1])],
        relations=[
            OsmRelation(100, [("w", 10), ("n", 5), ("r", 101)], {"office": "estate_agent"}),
            OsmRelation(101, [("n", 1)]),
        ],
    )

    [relation] = read_osm_places(path, "ES", RULES, RELEASE)

    assert relation.source_id == "r100"
    assert (relation.lng, relation.lat) == pytest.approx((2.0, 3.2))
    assert relation.raw["type"] == "relation"


def test_read_osm_places_names_a_place_by_its_brand_without_a_name(tmp_path: Path) -> None:
    path = write_extract(
        tmp_path / "es.osm.pbf",
        [agency(1, 0, 0, brand="Tecnocasa"), agency(2, 0, 0, addr__full="Gran Vía 1, Madrid")],
    )

    places = _read(path)

    assert places["n1"].name == "Tecnocasa"
    assert places["n2"].address == "Gran Vía 1, Madrid"
    assert places["n2"].name is None


# --- the index and the download -----------------------------------------------------


async def test_extract_url_is_the_extract_of_the_country_alone(tmp_path: Path) -> None:
    transport = httpx.MockTransport(geofabrik({"ES": tmp_path / "es", "PT": tmp_path / "pt"}))
    async with httpx.AsyncClient(transport=transport) as client:
        assert await extract_url(client, "es") == served_url("ES")
        # Israel is in an extract with Palestine only.
        with pytest.raises(ValueError, match="Geofabrik has no extract of IL"):
            await extract_url(client, "IL")


async def test_extract_url_of_kosovo_is_named() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "features": [
                    {
                        "properties": {
                            "id": "kosovo",
                            "iso3166-2": ["RS-KM"],
                            "urls": {"pbf": "https://download.geofabrik.de/europe/kosovo.osm.pbf"},
                        }
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        assert (
            await extract_url(client, "XK") == "https://download.geofabrik.de/europe/kosovo.osm.pbf"
        )


async def test_download_extract_writes_the_file(tmp_path: Path) -> None:
    content = b"x" * (3 << 20)

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=content)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        size = await download_extract(client, "https://example.test/x.pbf", tmp_path / "x.pbf")

    assert size == len(content)
    assert (tmp_path / "x.pbf").read_bytes() == content


async def test_download_extract_refuses_a_short_download(tmp_path: Path) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-length": "10"}, content=b"short")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(ValueError, match="ended after 5 of 10 bytes"):
            await download_extract(client, "https://example.test/x.pbf", tmp_path / "x.pbf")


async def test_download_extract_fails_on_an_http_error(tmp_path: Path) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await download_extract(client, "https://example.test/x.pbf", tmp_path / "x.pbf")

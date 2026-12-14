"""A local Overture Maps release for tests.

:func:`write_places_release` lays out ``{release}/theme=places/type=place/*.parquet``
as the S3 bucket is, with the columns that :mod:`agency_audit.sources` reads,
written by DuckDB.  :func:`write_localities_release` does the same for the
divisions theme that :mod:`agency_audit.cities` reads: a refresh imports the
cities of its country from the release first, so a release that a refresh
reads needs that theme too, if only without rows.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from agency_audit.cities import connect_duckdb


@dataclass(frozen=True)
class OverturePlace:
    """A row of the Overture places theme, with the fields discovery reads."""

    id: str
    lng: float
    lat: float
    name: str | None = None
    websites: tuple[str, ...] = ()
    phones: tuple[str, ...] = ()
    country: str = "ES"
    category: str = "real_estate_agent"
    operating_status: str | None = "open"
    freeform: str | None = None
    locality: str | None = None
    postcode: str | None = None
    confidence: float | None = 0.9


@dataclass(frozen=True)
class OvertureLocality:
    """A division of the Overture divisions theme: a square area around a point.

    A locality, or with ``subtype="country"`` the area of its country.
    """

    id: str
    name: str
    lng: float
    lat: float
    country: str = "ES"
    half: float = 0.05
    population: int | None = None
    wikidata: str | None = None
    division_class: str | None = "city"
    subtype: str = "locality"


def write_localities_release(
    root: Path, release: str, localities: Sequence[OvertureLocality] = ()
) -> Path:
    """Write *localities* as the divisions theme of *release* under *root*; return *root*.

    The theme also holds a locality of the country ``XX``, which no test has:
    DuckDB writes the geometry type of a Parquet file only when it has a row.
    Without *localities* the release has no city of any country of the tests,
    so an import of cities from it changes nothing.
    """
    localities = [*localities, OvertureLocality("div-nowhere", "Nowhere", 0.0, 0.0, country="XX")]
    divisions = root / release / "theme=divisions"
    (divisions / "type=division_area").mkdir(parents=True, exist_ok=True)
    (divisions / "type=division").mkdir(parents=True, exist_ok=True)
    con = connect_duckdb()
    try:
        con.execute(
            "CREATE TABLE locality (id VARCHAR, name VARCHAR, country VARCHAR, subtype VARCHAR,"
            " population INTEGER, wikidata VARCHAR, class VARCHAR, wkt VARCHAR)"
        )
        rows = [
            (
                loc.id,
                loc.name,
                loc.country,
                loc.subtype,
                loc.population,
                loc.wikidata,
                loc.division_class,
                f"POLYGON(({loc.lng - loc.half} {loc.lat - loc.half},"
                f" {loc.lng + loc.half} {loc.lat - loc.half},"
                f" {loc.lng + loc.half} {loc.lat + loc.half},"
                f" {loc.lng - loc.half} {loc.lat + loc.half},"
                f" {loc.lng - loc.half} {loc.lat - loc.half}))",
            )
            for loc in localities
        ]
        con.executemany("INSERT INTO locality VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
        con.execute(
            f"""
            COPY (SELECT 'area-' || id AS id, id AS division_id, {{'primary': name}} AS names,
                         country, subtype, true AS is_land,
                         ST_GeomFromText(wkt) AS geometry
                  FROM locality)
            TO '{divisions}/type=division_area/part-0.parquet'
            """
        )
        con.execute(
            f"""
            COPY (SELECT id, {{'primary': name}} AS names, country, subtype,
                         population, wikidata, class,
                         ST_GeomFromText('POINT(0 0)') AS geometry
                  FROM locality)
            TO '{divisions}/type=division/part-0.parquet'
            """
        )
    finally:
        con.close()
    return root


def write_places_release(root: Path, release: str, places: list[OverturePlace]) -> Path:
    """Write *places* as the places theme of *release* under *root*; return *root*."""
    directory = root / release / "theme=places" / "type=place"
    directory.mkdir(parents=True, exist_ok=True)
    con = connect_duckdb()
    try:
        con.execute(
            "CREATE TABLE place (id VARCHAR, name VARCHAR, websites VARCHAR[], phones VARCHAR[],"
            " freeform VARCHAR, locality VARCHAR, postcode VARCHAR, country VARCHAR,"
            " confidence DOUBLE, category VARCHAR, operating_status VARCHAR,"
            " lng DOUBLE, lat DOUBLE)"
        )
        con.executemany(
            "INSERT INTO place VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    p.id,
                    p.name,
                    list(p.websites) or None,
                    list(p.phones) or None,
                    p.freeform,
                    p.locality,
                    p.postcode,
                    p.country,
                    p.confidence,
                    p.category,
                    p.operating_status,
                    p.lng,
                    p.lat,
                )
                for p in places
            ],
        )
        con.execute(
            f"""
            COPY (
                SELECT id,
                       {{'primary': name}} AS names,
                       websites,
                       phones,
                       [{{'freeform': freeform, 'locality': locality, 'postcode': postcode,
                          'region': NULL::VARCHAR, 'country': country}}] AS addresses,
                       confidence,
                       {{'primary': category, 'hierarchy': [category]}} AS taxonomy,
                       operating_status,
                       {{'xmin': lng, 'xmax': lng, 'ymin': lat, 'ymax': lat}} AS bbox,
                       ST_Point(lng, lat) AS geometry
                FROM place
            ) TO '{directory}/part-0.parquet'
            """
        )
    finally:
        con.close()
    return root

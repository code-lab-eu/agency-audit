"""A local Overture Maps Places release for tests.

:func:`write_places_release` lays out ``{release}/theme=places/type=place/*.parquet``
as the S3 bucket is, with the columns that :mod:`agency_audit.sources` reads,
written by DuckDB.
"""

from __future__ import annotations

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

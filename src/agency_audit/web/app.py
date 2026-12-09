"""FastAPI + HTMX web dashboard for agency-audit."""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import asyncpg
import httpx
from fastapi import BackgroundTasks, FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from markupsafe import Markup

from agency_audit import phorge
from agency_audit.config import settings
from agency_audit.db import get_pool
from agency_audit.places import (
    RebuildResult,
    ScraperPlannedError,
    add_identity_override,
    link_phorge_task,
    remove_identity_override,
)
from agency_audit.urls import OVERRIDE_RULES

logger = logging.getLogger(__name__)

# --- App setup -----------------------------------------------------------------

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

app = FastAPI(title="Agency Audit Dashboard", docs_url="/api/docs", redoc_url=None)


# --- Template helpers ----------------------------------------------------------


def _score_color(score: int) -> str:
    """Map a score to a CSS color class."""
    if score >= 50:
        return "text-success"
    if score >= 20:
        return "text-warning"
    if score >= 0:
        return "text-secondary"
    return "text-danger"


templates.env.filters["score_color"] = _score_color


def _status_badge(status: str) -> str:
    """Map a status string to a Bootstrap badge class."""
    mapping = {
        "pending": "bg-secondary",
        "in_progress": "bg-info",
        "auditing": "bg-info",
        "audited": "bg-success",
        "done": "bg-success",
        "failed": "bg-danger",
        "skipped": "bg-warning",
        "found": "bg-primary",
        "searched": "bg-secondary",
    }
    css = mapping.get(status, "bg-secondary")
    label = status.replace("_", " ").title()
    return Markup(f'<span class="badge {css}">{label}</span>')


templates.env.filters["status_badge"] = _status_badge


def _population(population: int | None) -> str:
    """A city population with thousands separators; a dash when Overture has none."""
    return "—" if population is None else f"{population:,}"


templates.env.filters["population"] = _population

#: The discovery sources as the dashboard names them, by ``places.source``.
SOURCE_NAMES = {"overture": "Overture Maps", "osm": "OpenStreetMap", "google": "Google Maps"}


def _source_name(source: str) -> str:
    """The name of a discovery source for a reader, e.g. ``Overture Maps`` for ``overture``."""
    return SOURCE_NAMES.get(source, source)


templates.env.filters["source_name"] = _source_name
templates.env.globals["phorge_task_url"] = phorge.task_url


# --- Query helpers -------------------------------------------------------------


async def _overview_stats(pool: asyncpg.Pool) -> dict[str, Any]:
    async with pool.acquire() as conn:
        countries = await conn.fetchval("SELECT COUNT(*) FROM countries WHERE active")
        # Discovery progress counts only the cities that discovery claims: those at
        # or above the population threshold, not every imported locality.
        cities_total = await conn.fetchval(
            "SELECT COUNT(*) FROM cities WHERE population >= $1",
            settings.city_min_population,
        )
        cities_done = await conn.fetchval(
            "SELECT COUNT(*) FROM cities WHERE discovery_status = 'done' AND population >= $1",
            settings.city_min_population,
        )
        cities_in_progress = await conn.fetchval(
            "SELECT COUNT(*) FROM cities"
            " WHERE discovery_status = 'in_progress' AND population >= $1",
            settings.city_min_population,
        )
        cities_pending = await conn.fetchval(
            "SELECT COUNT(*) FROM cities WHERE discovery_status = 'pending' AND population >= $1",
            settings.city_min_population,
        )
        websites_total = await conn.fetchval("SELECT COUNT(*) FROM websites")
        websites_audited = await conn.fetchval(
            "SELECT COUNT(*) FROM websites WHERE audit_status = 'audited'"
        )
        websites_pending = await conn.fetchval(
            "SELECT COUNT(*) FROM websites WHERE audit_status = 'pending'"
        )
        avg_score = await conn.fetchval(
            "SELECT COALESCE(AVG(score), 0)::numeric(10,2) "
            "FROM websites WHERE audit_status = 'audited'"
        )
        # Score distribution buckets
        dist = await conn.fetch(
            """
            SELECT
                CASE
                    WHEN score >= 50 THEN '50+'
                    WHEN score >= 20 THEN '20-49'
                    WHEN score >= 0  THEN '0-19'
                    ELSE 'negative'
                END AS bucket,
                COUNT(*) AS cnt
            FROM websites
            WHERE audit_status = 'audited'
            GROUP BY bucket
            ORDER BY bucket
            """
        )

    return {
        "countries": countries,
        "cities_total": cities_total,
        "cities_done": cities_done,
        "cities_in_progress": cities_in_progress,
        "cities_pending": cities_pending,
        "websites_total": websites_total,
        "websites_audited": websites_audited,
        "websites_pending": websites_pending,
        "avg_score": float(avg_score),
        "score_distribution": [dict(r) for r in dist],
    }


async def _country_list(pool: asyncpg.Pool) -> list[dict[str, Any]]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT
                c.iso,
                c.label,
                COUNT(DISTINCT CASE WHEN ci.population >= $1
                    THEN ci.id END) AS city_count,
                COUNT(DISTINCT CASE WHEN ci.discovery_status = 'done'
                    AND ci.population >= $1 THEN ci.id END) AS cities_done,
                COUNT(DISTINCT CASE WHEN ci.discovery_status = 'pending'
                    AND ci.population >= $1 THEN ci.id END) AS cities_pending,
                COUNT(DISTINCT w.id) AS websites_discovered,
                COUNT(DISTINCT CASE WHEN w.audit_status = 'audited'
                    THEN w.id END) AS websites_audited,
                COALESCE(AVG(CASE WHEN w.audit_status = 'audited'
                    THEN w.score END), 0)::numeric(10,2) AS avg_score
            FROM countries c
            LEFT JOIN cities ci ON ci.country = c.iso
            LEFT JOIN website_cities wc ON wc.city_id = ci.id
            LEFT JOIN websites w ON w.id = wc.website_id
            WHERE c.active = true
            GROUP BY c.iso, c.label
            ORDER BY c.label
            """,
            settings.city_min_population,
        )
        refreshes = await _refreshes(conn)
    return [{**dict(r), "refreshes": refreshes.get(r["iso"], [])} for r in rows]


async def _refreshes(
    conn: asyncpg.Connection, iso: str | None = None
) -> dict[str, list[dict[str, Any]]]:
    """The refresh state of each discovery source per country, of *iso* alone when given.

    An entry has the ``release`` and ``refreshed_at`` of the last refresh of
    the ``source``, ``None`` when it never refreshed the country, and the
    ``failed_release``, ``failed_at`` and ``error`` of the attempt that failed
    since, ``None`` when the last attempt succeeded: a refresh forgets the
    failure before it (:func:`agency_audit.sources.store_refresh`).
    """
    rows = await conn.fetch(
        """
        SELECT coalesce(r.country, f.country) AS country,
               coalesce(r.source, f.source) AS source,
               r.release, r.refreshed_at,
               f.release AS failed_release, f.failed_at, f.error
        FROM place_refreshes r
        FULL JOIN place_refresh_failures f ON f.source = r.source AND f.country = r.country
        WHERE $1::text IS NULL OR coalesce(r.country, f.country) = $1
        ORDER BY 1, 2
        """,
        iso,
    )
    by_country: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_country.setdefault(row["country"], []).append(dict(row))
    return by_country


WEBSITES_PER_PAGE = 50

# The websites of country $1, with a place there, or of its city with slug $2 when $2
# is not NULL, with their display places (wp).
_WEBSITES_OF_PLACE = """
    FROM websites w
    LEFT JOIN website_place wp ON wp.website_id = w.id
    WHERE EXISTS (
        SELECT 1 FROM places p
        LEFT JOIN cities ci ON ci.id = p.city_id
        WHERE p.url_key = w.url_key AND coalesce(p.country, ci.country) = $1
          AND ($2::text IS NULL OR ci.slug = $2)
    )
"""


@dataclass(frozen=True)
class WebsitesPage:
    """One page of a Websites table."""

    rows: list[dict[str, Any]]
    total: int
    page: int
    last_page: int

    @property
    def links(self) -> list[int | None]:
        """Page numbers of the pager: the first, the last and two on each side of the
        current page, with None for a gap of more than one page."""
        shown = {1, self.last_page, *range(self.page - 2, self.page + 3)}
        links: list[int | None] = []
        previous = 0
        for number in sorted(n for n in shown if 1 <= n <= self.last_page):
            if number - previous == 2:
                links.append(number - 1)
            elif number - previous > 2:
                links.append(None)
            links.append(number)
            previous = number
        return links


async def _country_websites(
    pool: asyncpg.Pool, iso: str, city_slug: str | None = None, page: int = 1
) -> WebsitesPage:
    """One page of the websites discovered for a country, or for one of its cities,
    highest score first. A page number out of range gives the nearest valid page."""
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        total: int = await conn.fetchval(
            "SELECT count(*) " + _WEBSITES_OF_PLACE, iso.upper(), city_slug
        )
        last_page = max(1, math.ceil(total / WEBSITES_PER_PAGE))
        page = min(max(page, 1), last_page)
        rows = await conn.fetch(
            "SELECT w.id, w.url, coalesce(wp.name, w.label) AS label, w.score, w.audit_status "
            + _WEBSITES_OF_PLACE
            + "ORDER BY w.score DESC, label, w.id LIMIT $3 OFFSET $4",
            iso.upper(),
            city_slug,
            WEBSITES_PER_PAGE,
            (page - 1) * WEBSITES_PER_PAGE,
        )
    return WebsitesPage([dict(r) for r in rows], total, page, last_page)


async def _city(pool: asyncpg.Pool, iso: str, city_slug: str) -> dict[str, Any] | None:
    """The city with this slug in this country, with its country, or None."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT ci.label, ci.slug, co.iso AS country_iso, co.label AS country_label
            FROM cities ci
            JOIN countries co ON co.iso = ci.country
            WHERE ci.country = $1 AND ci.slug = $2
            """,
            iso.upper(),
            city_slug,
        )
    return dict(row) if row else None


async def _website_row_data(pool: asyncpg.Pool, website_id: int, iso: str) -> dict[str, Any] | None:
    """One row of a country's Websites table, or None if the website is not in that country."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT w.id, w.url, coalesce(wp.name, w.label) AS label, w.score, w.audit_status
            FROM websites w
            LEFT JOIN website_place wp ON wp.website_id = w.id
            WHERE w.id = $1
              AND EXISTS (
                  SELECT 1 FROM places p
                  LEFT JOIN cities ci ON ci.id = p.city_id
                  WHERE p.url_key = w.url_key AND coalesce(p.country, ci.country) = $2
              )
            """,
            website_id,
            iso.upper(),
        )
    return dict(row) if row else None


async def _run_website_audit(website_id: int, url: str) -> None:
    """Background task: audit one website and store the result.

    ``audit_and_store_website`` marks the row ``audited`` or ``failed``. If even
    that bookkeeping raises (e.g. the database dropped), mark the row ``failed``
    so its polling row stops spinning instead of staying ``auditing`` forever.
    """
    from agency_audit.loop.orchestrator import audit_and_store_website

    pool = await get_pool()
    try:
        await audit_and_store_website(pool, website_id, url)
    except Exception as exc:
        logger.exception("Dashboard audit failed for website %d", website_id)
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE websites SET audit_status = 'failed', audit_last_error = $1 "
                "WHERE id = $2 AND audit_status = 'auditing'",
                str(exc)[:500],
                website_id,
            )


async def _country_detail(pool: asyncpg.Pool, iso: str) -> dict[str, Any] | None:
    async with pool.acquire() as conn:
        country = await conn.fetchrow(
            "SELECT iso, label FROM countries WHERE iso = $1", iso.upper()
        )
        if country is None:
            return None

        cities = await conn.fetch(
            """
            SELECT
                ci.id, ci.label, ci.slug, ci.population, ci.discovery_status,
                ci.discovery_error,
                COUNT(DISTINCT wc.website_id) AS website_count,
                COUNT(DISTINCT CASE WHEN w.audit_status = 'audited'
                    THEN wc.website_id END) AS audited_count
            FROM cities ci
            LEFT JOIN website_cities wc ON wc.city_id = ci.id
            LEFT JOIN websites w ON w.id = wc.website_id
            WHERE ci.country = $1 AND ci.population >= $2
            GROUP BY ci.id, ci.label, ci.slug, ci.population,
                     ci.discovery_status, ci.discovery_error
            ORDER BY ci.population DESC
            """,
            iso.upper(),
            settings.city_min_population,
        )
        refreshes = await _refreshes(conn, country["iso"])

    return {
        "country": dict(country),
        "cities": [dict(r) for r in cities],
        "min_population": settings.city_min_population,
        "refreshes": refreshes.get(country["iso"], []),
    }


async def _city_row_data(pool: asyncpg.Pool, city_id: int, iso: str) -> dict[str, Any] | None:
    """Fetch the single-city fields the cities table row needs (for HTMX re-render).

    Bound to ``iso`` so a city is only ever looked up in the country whose page
    it is rendered on — a request for a city that belongs to another country
    returns ``None`` (404) rather than rendering on the wrong page.
    """
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT
                ci.id, ci.label, ci.slug, ci.population, ci.discovery_status,
                ci.discovery_error,
                COUNT(DISTINCT wc.website_id) AS website_count,
                COUNT(DISTINCT CASE WHEN w.audit_status = 'audited'
                    THEN wc.website_id END) AS audited_count
            FROM cities ci
            LEFT JOIN website_cities wc ON wc.city_id = ci.id
            LEFT JOIN websites w ON w.id = wc.website_id
            WHERE ci.id = $1 AND ci.country = $2
            GROUP BY ci.id, ci.label, ci.slug, ci.population,
                     ci.discovery_status, ci.discovery_error
            """,
            city_id,
            iso.upper(),
        )
    return dict(row) if row else None


async def _run_city_discovery(city_id: int, iso: str) -> None:
    """Background task: run Google Maps discovery for a single city.

    ``DiscoveryPipeline.discover_claimed_city`` flips ``discovery_status`` to
    ``done`` when it finishes and to ``failed`` when it fails, so the polling
    row stops spinning. The city's own stored ``country`` is used for the
    discovery query templates — never the caller-supplied ISO — and the lookup
    is bound to that country so a mismatched request finds nothing.
    """
    from agency_audit.discovery import DiscoveryPipeline

    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, label, slug, country, bbox_xmin, bbox_ymin, bbox_xmax, bbox_ymax"
            " FROM cities WHERE id = $1 AND country = $2",
            city_id,
            iso.upper(),
        )
    if row is None:
        return

    pipeline = DiscoveryPipeline()
    try:
        await pipeline.discover_claimed_city(row)
    except Exception:
        logger.exception("Background discovery failed for city %s", city_id)
    finally:
        await pipeline.close()


async def _website_detail(pool: asyncpg.Pool, website_id: int) -> dict[str, Any] | None:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT w.id, w.url, w.url_key, coalesce(wp.name, w.label) AS label, w.score,
                   w.audit_data, w.audit_status, w.last_audited_at, w.created_at, wp.address,
                   wp.phone, w.phorge_task_id, w.phorge_task_phid
            FROM websites w
            LEFT JOIN website_place wp ON wp.website_id = w.id
            WHERE w.id = $1
            """,
            website_id,
        )
        if row is None:
            return None

        cities = await conn.fetch(
            """
            SELECT c.id, c.label, c.slug, c.country, c.population,
                   co.label AS country_label,
                   string_agg(DISTINCT p.source, ', ' ORDER BY p.source) AS sources
            FROM websites w
            JOIN places p ON p.url_key = w.url_key
            JOIN cities c ON c.id = p.city_id
            JOIN countries co ON co.iso = c.country
            WHERE w.id = $1
            GROUP BY c.id, co.label
            ORDER BY c.population DESC NULLS LAST, c.label
            """,
            website_id,
        )

        places = await conn.fetch(
            """
            SELECT p.id, p.source, p.source_id, p.url, p.name, p.address, p.phone,
                   p.confidence, p.last_seen, c.label AS city_label,
                   coalesce(p.last_seen < r.refreshed_at, false) AS not_found
            FROM websites w
            JOIN places p ON p.url_key = w.url_key
            LEFT JOIN cities c ON c.id = p.city_id
            -- A place older than the refresh of its source and country was not
            -- found by it: the refresh kept it for a website with a Phorge task.
            LEFT JOIN place_refreshes r ON r.source = p.source AND r.country = p.country
            WHERE w.id = $1
            ORDER BY p.source = 'osm', p.confidence DESC NULLS LAST, p.last_seen DESC, p.id
            """,
            website_id,
        )

        discovery_logs = await conn.fetch(
            """
            SELECT id, agent, search_query, status, created_at
            FROM discovery_log
            WHERE website_id = $1
            ORDER BY created_at DESC
            """,
            website_id,
        )

    import json

    audit_data = row["audit_data"]
    if isinstance(audit_data, str):
        audit_data = json.loads(audit_data)

    return {
        "website": {**dict(row), "audit_data": audit_data},
        "cities": [dict(c) for c in cities],
        "places": [dict(p) for p in places],
        "found": any(not p["not_found"] for p in places),
        "discovery_logs": [dict(d) for d in discovery_logs],
    }


async def _discovery_queue(pool: asyncpg.Pool) -> dict[str, Any]:
    async with pool.acquire() as conn:
        pending = await conn.fetch(
            """
            SELECT ci.id, ci.label, ci.slug, ci.country, ci.population,
                   co.label AS country_label
            FROM cities ci
            JOIN countries co ON co.iso = ci.country
            WHERE ci.discovery_status = 'pending'
              AND ci.population >= $1
            ORDER BY ci.population DESC
            LIMIT 50
            """,
            settings.city_min_population,
        )
        in_progress = await conn.fetch(
            """
            SELECT ci.id, ci.label, ci.slug, ci.country, ci.population,
                   co.label AS country_label
            FROM cities ci
            JOIN countries co ON co.iso = ci.country
            WHERE ci.discovery_status = 'in_progress'
            ORDER BY ci.population DESC NULLS LAST
            """
        )
        done = await conn.fetch(
            """
            SELECT ci.id, ci.label, ci.slug, ci.country, ci.population,
                   co.label AS country_label,
                   COUNT(DISTINCT wc.website_id) AS websites_found
            FROM cities ci
            JOIN countries co ON co.iso = ci.country
            LEFT JOIN website_cities wc ON wc.city_id = ci.id
            WHERE ci.discovery_status = 'done'
            GROUP BY ci.id, co.label
            ORDER BY ci.population DESC NULLS LAST
            LIMIT 50
            """
        )
        counts = await conn.fetchrow(
            """
            SELECT
                SUM(CASE WHEN discovery_status = 'pending' AND population >= $1
                    THEN 1 ELSE 0 END) AS pending,
                SUM(CASE WHEN discovery_status = 'in_progress' THEN 1 ELSE 0 END) AS in_progress,
                SUM(CASE WHEN discovery_status = 'done' THEN 1 ELSE 0 END) AS done,
                SUM(CASE WHEN discovery_status = 'skipped' THEN 1 ELSE 0 END) AS skipped,
                SUM(CASE WHEN population >= $1 THEN 1 ELSE 0 END) AS total
            FROM cities
            """,
            settings.city_min_population,
        )

    return {
        "pending": [dict(r) for r in pending],
        "in_progress": [dict(r) for r in in_progress],
        "done": [dict(r) for r in done],
        "counts": dict(counts) if counts else {},
    }


async def _recent_activity(pool: asyncpg.Pool, limit: int = 20) -> list[dict[str, Any]]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT dl.id, dl.city_id, dl.website_id, dl.agent, dl.search_query,
                   dl.status, dl.created_at,
                   ci.label AS city_label,
                   coalesce(wp.name, w.label) AS website_label, w.url AS website_url
            FROM discovery_log dl
            LEFT JOIN cities ci ON ci.id = dl.city_id
            LEFT JOIN websites w ON w.id = dl.website_id
            LEFT JOIN website_place wp ON wp.website_id = w.id
            ORDER BY dl.created_at DESC
            LIMIT $1
            """,
            limit,
        )
    return [dict(r) for r in rows]


#: The identity overrides as the dashboard shows them: title and meaning of each rule.
OVERRIDE_RULE_TEXT = {
    "excluded_domains": (
        "Excluded domains",
        "Portals and social networks, never an agency website: their places are not recorded.",
    ),
    "split_by_subdomain": (
        "Split by subdomain",
        "Hosting platforms missing from the Public Suffix List: each subdomain is a website.",
    ),
    "split_by_country": (
        "Split by country",
        "Groups whose country entities share one domain: one website per country"
        " of the places (key domain|CC).",
    ),
}


async def _identity_overrides(pool: asyncpg.Pool) -> dict[str, list[str]]:
    """The domains of each identity override, in the order of ``OVERRIDE_RULES``."""
    rows = await pool.fetch(
        "SELECT rule, domain FROM website_identity_overrides ORDER BY rule, domain"
    )
    overrides: dict[str, list[str]] = {rule: [] for rule in OVERRIDE_RULES}
    for row in rows:
        overrides[row["rule"]].append(row["domain"])
    return overrides


def _rebuild_summary(rebuilt: RebuildResult) -> str:
    return (
        f"Websites rebuilt: {rebuilt.places_rekeyed} places re-keyed, "
        f"{rebuilt.places_deleted} places on excluded domains deleted, "
        f"{rebuilt.websites_moved} websites with a Phorge task moved, "
        f"{rebuilt.websites_deleted} websites deleted, {rebuilt.websites_created} created."
    )


# --- Routes --------------------------------------------------------------------


@app.get("/", response_class=HTMLResponse)
async def overview(request: Request):
    pool = await get_pool()
    stats = await _overview_stats(pool)
    activity = await _recent_activity(pool, 15)
    return templates.TemplateResponse(
        request,
        "overview.html",
        {"stats": stats, "activity": activity, "page": "overview"},
    )


@app.get("/countries", response_class=HTMLResponse)
async def countries(request: Request):
    pool = await get_pool()
    countries_data = await _country_list(pool)
    return templates.TemplateResponse(
        request,
        "countries.html",
        {"countries": countries_data, "page": "countries"},
    )


@app.get("/country/{iso}", response_class=HTMLResponse)
async def country_detail(request: Request, iso: str, page: int = 1):
    pool = await get_pool()
    data = await _country_detail(pool, iso)
    if data is None:
        return HTMLResponse("<h1>Country not found</h1>", status_code=404)
    iso = data["country"]["iso"]
    return templates.TemplateResponse(
        request,
        "country_detail.html",
        {
            "data": data,
            "page": "countries",
            "websites_page": await _country_websites(pool, iso, page=page),
            "websites_url": f"/htmx/country/{iso}/websites",
            "pager_url": f"/country/{iso}",
        },
    )


@app.get("/country/{iso}/{city_slug}", response_class=HTMLResponse)
async def city_detail(request: Request, iso: str, city_slug: str, page: int = 1):
    pool = await get_pool()
    city = await _city(pool, iso, city_slug)
    if city is None:
        return HTMLResponse("<h1>City not found</h1>", status_code=404)
    iso = city["country_iso"]
    return templates.TemplateResponse(
        request,
        "city_detail.html",
        {
            "city": city,
            "iso": iso,
            "page": "countries",
            "websites_page": await _country_websites(pool, iso, city_slug, page),
            "websites_url": f"/htmx/country/{iso}/{city_slug}/websites",
            "pager_url": f"/country/{iso}/{city_slug}",
        },
    )


@app.get("/website/{website_id}", response_class=HTMLResponse)
async def website_detail(request: Request, website_id: int):
    pool = await get_pool()
    data = await _website_detail(pool, website_id)
    if data is None:
        return HTMLResponse("<h1>Website not found</h1>", status_code=404)
    return templates.TemplateResponse(
        request,
        "website_detail.html",
        {"data": data, "page": "websites", "phorge_enabled": bool(settings.phorge_api_token)},
    )


@app.get("/discovery", response_class=HTMLResponse)
async def discovery_queue(request: Request):
    pool = await get_pool()
    data = await _discovery_queue(pool)
    return templates.TemplateResponse(
        request,
        "discovery.html",
        {"data": data, "page": "discovery"},
    )


@app.get("/identity", response_class=HTMLResponse)
async def identity_overrides(request: Request):
    """The website identity overrides, with forms to change them."""
    pool = await get_pool()
    return templates.TemplateResponse(
        request,
        "identity.html",
        {
            "overrides": await _identity_overrides(pool),
            "rule_text": OVERRIDE_RULE_TEXT,
            "page": "identity",
        },
    )


# --- HTMX partials -------------------------------------------------------------


@app.get("/htmx/stats", response_class=HTMLResponse)
async def htmx_stats(request: Request):
    """Partial: overview stats card for HTMX refresh."""
    pool = await get_pool()
    stats = await _overview_stats(pool)
    return templates.TemplateResponse(
        request,
        "_stats.html",
        {"stats": stats},
    )


@app.get("/htmx/discovery/queue", response_class=HTMLResponse)
async def htmx_discovery_queue(request: Request):
    """Partial: discovery queue table for HTMX refresh."""
    pool = await get_pool()
    data = await _discovery_queue(pool)
    return templates.TemplateResponse(
        request,
        "_discovery_queue.html",
        {"data": data},
    )


@app.post(
    "/htmx/country/{iso}/cities/{city_id}/discover",
    response_class=HTMLResponse,
)
async def htmx_discover_city(
    request: Request,
    iso: str,
    city_id: int,
    background_tasks: BackgroundTasks,
):
    """Trigger discovery for a single city in the background and return its row."""
    pool = await get_pool()
    city = await _city_row_data(pool, city_id, iso)
    if city is None:
        return HTMLResponse("Not found", status_code=404)

    # Guard: a Maps API key is required, else discovery would mark the city
    # 'done' with zero results. Surface the misconfiguration instead.
    if not settings.google_maps_api_key:
        return templates.TemplateResponse(
            request,
            "_city_row.html",
            {"ci": city, "iso": iso, "error": "No Google Maps API key configured"},
        )

    # Atomic, idempotent transition: only the request that actually flips the row
    # out of 'in_progress' enqueues a discovery job. Concurrent double-clicks see
    # no rows updated and fall through to re-rendering the already-running row,
    # so we never enqueue duplicate Google Places runs for the same city.
    async with pool.acquire() as conn:
        transitioned = await conn.fetchval(
            "UPDATE cities SET discovery_status = 'in_progress', "
            "discovery_claimed_at = now(), discovery_error = NULL "
            "WHERE id = $1 AND country = $2 AND discovery_status <> 'in_progress' "
            "RETURNING id",
            city_id,
            iso.upper(),
        )
    if transitioned is not None:
        background_tasks.add_task(_run_city_discovery, city_id, iso)

    city["discovery_status"] = "in_progress"
    return templates.TemplateResponse(
        request,
        "_city_row.html",
        {"ci": city, "iso": iso},
    )


@app.get(
    "/htmx/country/{iso}/cities/{city_id}/row",
    response_class=HTMLResponse,
)
async def htmx_city_row(request: Request, iso: str, city_id: int):
    """Re-render a single city row. In-progress rows poll this to update status.

    When the city is no longer ``in_progress`` (discovery finished), emit an
    ``HX-Trigger: discoveryComplete`` header so the Websites table refreshes to
    show the newly discovered agencies. Polling stops on the same response.
    """
    pool = await get_pool()
    city = await _city_row_data(pool, city_id, iso)
    if city is None:
        return HTMLResponse("Not found", status_code=404)
    response = templates.TemplateResponse(
        request,
        "_city_row.html",
        {"ci": city, "iso": iso},
    )
    if city["discovery_status"] != "in_progress":
        response.headers["HX-Trigger"] = "discoveryComplete"
    return response


@app.get("/htmx/country/{iso}/websites", response_class=HTMLResponse)
async def htmx_country_websites(request: Request, iso: str, page: int = 1):
    """Partial: one page of the country's Websites table, refreshed when discovery completes."""
    pool = await get_pool()
    return templates.TemplateResponse(
        request,
        "_websites_table.html",
        {
            "iso": iso,
            "websites_page": await _country_websites(pool, iso, page=page),
            "websites_url": f"/htmx/country/{iso}/websites",
            "pager_url": f"/country/{iso}",
        },
    )


@app.get("/htmx/country/{iso}/{city_slug}/websites", response_class=HTMLResponse)
async def htmx_city_websites(request: Request, iso: str, city_slug: str, page: int = 1):
    """Partial: one page of the Websites table of one city."""
    pool = await get_pool()
    city = await _city(pool, iso, city_slug)
    if city is None:
        return HTMLResponse("Not found", status_code=404)
    iso = city["country_iso"]
    return templates.TemplateResponse(
        request,
        "_websites_table.html",
        {
            "iso": iso,
            "websites_page": await _country_websites(pool, iso, city_slug, page),
            "websites_url": f"/htmx/country/{iso}/{city_slug}/websites",
            "pager_url": f"/country/{iso}/{city_slug}",
        },
    )


@app.post(
    "/htmx/country/{iso}/websites/{website_id}/audit",
    response_class=HTMLResponse,
)
async def htmx_audit_website(
    request: Request,
    iso: str,
    website_id: int,
    background_tasks: BackgroundTasks,
):
    """Trigger an audit for a single website in the background and return its row."""
    pool = await get_pool()
    website = await _website_row_data(pool, website_id, iso)
    if website is None:
        return HTMLResponse("Not found", status_code=404)

    # Atomic, idempotent transition: only the request that flips the row into
    # 'auditing' enqueues an audit, so double-clicks never start two audits.
    async with pool.acquire() as conn:
        transitioned = await conn.fetchval(
            "UPDATE websites SET audit_status = 'auditing', audit_claimed_at = now() "
            "WHERE id = $1 AND audit_status <> 'auditing' RETURNING id",
            website_id,
        )
    if transitioned is not None:
        background_tasks.add_task(_run_website_audit, website_id, website["url"])

    website["audit_status"] = "auditing"
    return templates.TemplateResponse(
        request,
        "_website_row.html",
        {"w": website, "iso": iso},
    )


@app.get(
    "/htmx/country/{iso}/websites/{website_id}/row",
    response_class=HTMLResponse,
)
async def htmx_website_row(request: Request, iso: str, website_id: int):
    """Re-render a single website row. Auditing rows poll this until the audit ends."""
    pool = await get_pool()
    website = await _website_row_data(pool, website_id, iso)
    if website is None:
        return HTMLResponse("Not found", status_code=404)
    return templates.TemplateResponse(
        request,
        "_website_row.html",
        {"w": website, "iso": iso},
    )


@app.post("/htmx/website/{website_id}/phorge-task", response_class=HTMLResponse)
async def htmx_phorge_task(request: Request, website_id: int):
    """Link the website to its Phorge scraping task: find the existing one, else create it.

    Several matching tasks are listed for the developer to pick in Phorge; nothing
    is stored then.  A Conduit error stores nothing either.
    """
    pool = await get_pool()
    data = await _website_detail(pool, website_id)
    if data is None:
        return HTMLResponse("Not found", status_code=404)
    website = data["website"]

    def render(**context: Any) -> HTMLResponse:
        return templates.TemplateResponse(
            request, "_phorge_task.html", {"website_id": website_id, **context}
        )

    if website["phorge_task_id"] is not None:
        return render(task_id=website["phorge_task_id"])
    if not settings.phorge_api_token:
        return render(error="No Phorge API token configured")
    if website["audit_status"] != "audited":
        return render(error="The website is not audited")

    client = phorge.conduit_client()
    try:
        matches = await phorge.find_tasks(client, phorge.website_name(website))
        if len(matches) > 1:
            return render(matches=[m.id for m in matches])
        if matches:
            task = matches[0]
        else:
            task = await phorge.create_task(
                client,
                phorge.task_title(website, data["cities"]),
                phorge.task_description(
                    website,
                    data["cities"],
                    f"{settings.base_url.rstrip('/')}/website/{website_id}",
                ),
            )
    except (phorge.ConduitError, httpx.HTTPError) as exc:
        logger.exception("Phorge task for website %d failed", website_id)
        return render(error=f"Phorge: {exc}")

    async with pool.acquire() as conn:
        linked = await link_phorge_task(conn, website_id, task.id, task.phid)
    if not linked:
        return render(
            error=f"T{task.id} is in Phorge, but the website was rebuilt meanwhile:"
            " link the task from its new website."
        )
    return render(task_id=task.id)


async def _render_identity_overrides(
    request: Request,
    message: str | None = None,
    error: str | None = None,
    *,
    notice: str | None = None,
    blocked: ScraperPlannedError | None = None,
) -> HTMLResponse:
    """Re-render the overrides with a *message* of success, an *error*, a
    *notice* that nothing changed, or the website that *blocked* an exclusion."""
    pool = await get_pool()
    return templates.TemplateResponse(
        request,
        "_identity_overrides.html",
        {
            "overrides": await _identity_overrides(pool),
            "rule_text": OVERRIDE_RULE_TEXT,
            "message": message,
            "error": error,
            "notice": notice,
            "blocked": blocked,
        },
    )


@app.post("/htmx/identity/add", response_class=HTMLResponse)
async def htmx_add_identity_override(
    request: Request, rule: str = Form(...), domain: str = Form(...)
):
    """Add a domain to an identity override, rebuild the websites, re-render the overrides."""
    pool = await get_pool()
    try:
        async with pool.acquire() as conn:
            stored, rebuilt = await add_identity_override(conn, rule, domain)
    except ScraperPlannedError as exc:
        return await _render_identity_overrides(request, blocked=exc)
    except ValueError as exc:
        return await _render_identity_overrides(request, error=str(exc))
    if rebuilt is None:
        return await _render_identity_overrides(
            request, notice=f"{stored} is already listed in {rule}: nothing changed."
        )
    return await _render_identity_overrides(
        request, message=f"Added {stored} to {rule}. {_rebuild_summary(rebuilt)}"
    )


@app.post("/htmx/identity/remove", response_class=HTMLResponse)
async def htmx_remove_identity_override(
    request: Request, rule: str = Form(...), domain: str = Form(...)
):
    """Remove a domain from an identity override, rebuild the websites, re-render the overrides."""
    pool = await get_pool()
    try:
        async with pool.acquire() as conn:
            rebuilt = await remove_identity_override(conn, rule, domain)
    except ValueError as exc:
        return await _render_identity_overrides(request, error=str(exc))
    if rebuilt is None:
        return await _render_identity_overrides(
            request, notice=f"{domain} is not listed in {rule}: nothing changed."
        )
    message = f"Removed {domain} from {rule}. {_rebuild_summary(rebuilt)}"
    if rule == "excluded_domains":
        message += " Its places return with the next discovery."
    return await _render_identity_overrides(request, message=message)


@app.get("/htmx/recent-activity", response_class=HTMLResponse)
async def htmx_recent_activity(request: Request):
    """Partial: recent activity table for HTMX refresh."""
    pool = await get_pool()
    activity = await _recent_activity(pool, 15)
    return templates.TemplateResponse(
        request,
        "_recent_activity.html",
        {"activity": activity},
    )


# --- API endpoints -------------------------------------------------------------


@app.get("/api/stats")
async def api_stats():
    """JSON API for stats."""
    pool = await get_pool()
    return JSONResponse(await _overview_stats(pool))


@app.get("/health")
async def health():
    """Health check endpoint.

    Returns 200 with ``{"status": "healthy", "db": "connected"}`` when the
    service is ready and the database is reachable.  Returns 503 if the
    database cannot be reached, so orchestrators (Docker, K8s, load-balancers)
    can take the instance out of rotation.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.fetchval("SELECT 1")
    except Exception as exc:
        return JSONResponse(
            {"status": "unhealthy", "db": "disconnected", "detail": str(exc)},
            status_code=503,
        )
    return JSONResponse({"status": "healthy", "db": "connected"})

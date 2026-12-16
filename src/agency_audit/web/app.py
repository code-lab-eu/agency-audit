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
from agency_audit.loop.audits import audit_and_store_website
from agency_audit.mcp_server import mcp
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

# The MCP server, stateless with JSON responses: no session state and no
# server-sent events through the reverse proxy. Its lifespan runs the session
# manager of the MCP server; a Route whose endpoint is an ASGI app passes every
# method and the path unchanged, so /mcp needs no redirect to /mcp/.
mcp_app = mcp.http_app(path="/mcp", stateless_http=True, json_response=True)

app = FastAPI(
    title="Agency Audit Dashboard",
    docs_url="/api/docs",
    redoc_url=None,
    lifespan=mcp_app.lifespan,
)
app.add_route("/mcp", mcp_app, include_in_schema=False)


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
        "auditing": "bg-info",
        "audited": "bg-success",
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
SOURCE_NAMES = {"overture": "Overture Maps", "osm": "OpenStreetMap"}


def _source_name(source: str) -> str:
    """The name of a discovery source for a reader, e.g. ``Overture Maps`` for ``overture``."""
    return SOURCE_NAMES.get(source, source)


templates.env.filters["source_name"] = _source_name
templates.env.globals["phorge_task_url"] = phorge.task_url


# --- Query helpers -------------------------------------------------------------


async def _overview_stats(pool: asyncpg.Pool) -> dict[str, Any]:
    async with pool.acquire() as conn:
        countries = await conn.fetchval("SELECT COUNT(*) FROM countries WHERE active")
        # The cities the dashboard lists: those at or above the population
        # threshold, not every imported locality.
        cities_total = await conn.fetchval(
            "SELECT COUNT(*) FROM cities WHERE population >= $1",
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
        "websites_total": websites_total,
        "websites_audited": websites_audited,
        "websites_pending": websites_pending,
        "avg_score": float(avg_score),
        "score_distribution": [dict(r) for r in dist],
    }


CITY_COVERAGE_TARGET = 20
"""The percentage of a country's cities, of at least ``city_min_population``
inhabitants, that should be covered: have an agency in Real Estate Radar. The
Countries page marks this target; the team activates the next country when
the current one reaches it. Today a website with a Phorge task counts: the
task records the decision to include the agency."""


def _country_row_context() -> dict[str, int]:
    """The values the row of the Countries table shows next to its country's."""
    return {
        "coverage_target": CITY_COVERAGE_TARGET,
        "min_population": settings.city_min_population,
    }


async def _country_list(pool: asyncpg.Pool, iso: str | None = None) -> list[dict[str, Any]]:
    """Every country in ``discovery_rank`` order, or the country *iso* alone when given.

    A row has the rank, whether the country is active (``active``), its cities
    of at least ``city_min_population`` inhabitants (``cities``) with those that
    have a website with a Phorge task (``cities_covered``) and their percentage
    (``coverage``, None without cities), its websites (those with a place in the country, as
    on its page) with the audited ones and their average score, and the
    refresh state of its places.
    """
    async with pool.acquire() as conn:
        # A website linked to several cities of a country counts once in its
        # counts and average: country_websites holds the distinct (country, website) pairs.
        rows = await conn.fetch(
            """
            WITH country_websites AS (
                SELECT DISTINCT coalesce(p.country, ci.country) AS country,
                       w.id, w.audit_status, w.score
                FROM places p
                LEFT JOIN cities ci ON ci.id = p.city_id
                JOIN websites w ON w.url_key = p.url_key
                WHERE $1::text IS NULL OR coalesce(p.country, ci.country) = $1
            ),
            website_stats AS (
                SELECT country,
                       COUNT(*) AS websites_total,
                       COUNT(*) FILTER (WHERE audit_status = 'audited') AS websites_audited,
                       coalesce(AVG(score) FILTER (WHERE audit_status = 'audited'), 0)
                           ::numeric(10,2) AS avg_score
                FROM country_websites
                GROUP BY country
            ),
            city_stats AS (
                SELECT ci.country,
                       COUNT(*) AS cities,
                       COUNT(*) FILTER (WHERE EXISTS (
                           SELECT 1
                           FROM website_cities wc
                           JOIN websites w ON w.id = wc.website_id
                           WHERE wc.city_id = ci.id AND w.phorge_task_id IS NOT NULL
                       )) AS cities_covered
                FROM cities ci
                WHERE ci.population >= $2 AND ($1::text IS NULL OR ci.country = $1)
                GROUP BY ci.country
            )
            SELECT c.iso, c.label, c.slug, c.active, c.discovery_rank,
                   coalesce(cs.cities, 0) AS cities,
                   coalesce(cs.cities_covered, 0) AS cities_covered,
                   coalesce(ws.websites_total, 0) AS websites_total,
                   coalesce(ws.websites_audited, 0) AS websites_audited,
                   coalesce(ws.avg_score, 0) AS avg_score
            FROM countries c
            LEFT JOIN website_stats ws ON ws.country = c.iso
            LEFT JOIN city_stats cs ON cs.country = c.iso
            WHERE $1::text IS NULL OR c.iso = $1
            ORDER BY c.discovery_rank
            """,
            iso,
            settings.city_min_population,
        )
        refreshes = await _refreshes(conn, iso)
    countries = []
    for row in rows:
        of_country = refreshes.get(row["iso"], [])
        refreshed = [r["refreshed_at"] for r in of_country if r["refreshed_at"] is not None]
        countries.append(
            {
                **dict(row),
                # Unrounded, so that a coverage just below the target never reaches it.
                "coverage": 100 * row["cities_covered"] / row["cities"] if row["cities"] else None,
                # The latest refresh by any source, and whether an attempt failed since.
                "refreshed_at": max(refreshed, default=None),
                "refresh_failed": any(r["failed_at"] is not None for r in of_country),
            }
        )
    return countries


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
            "SELECT w.id, w.url, coalesce(wp.name, w.label) AS label, w.score, w.audit_status, "
            "w.audit_last_error "
            + _WEBSITES_OF_PLACE
            + "ORDER BY w.score DESC, label, w.id LIMIT $3 OFFSET $4",
            iso.upper(),
            city_slug,
            WEBSITES_PER_PAGE,
            (page - 1) * WEBSITES_PER_PAGE,
        )
    return WebsitesPage([dict(r) for r in rows], total, page, last_page)


async def _city(pool: asyncpg.Pool, country_slug: str, city_slug: str) -> dict[str, Any] | None:
    """The city with this slug in the country with this slug, with its country, or None."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT ci.label, ci.slug, co.iso AS country_iso, co.label AS country_label,
                   co.slug AS country_slug
            FROM cities ci
            JOIN countries co ON co.iso = ci.country
            WHERE co.slug = $1 AND ci.slug = $2
            """,
            country_slug,
            city_slug,
        )
    return dict(row) if row else None


async def _website_row_data(pool: asyncpg.Pool, website_id: int, iso: str) -> dict[str, Any] | None:
    """One row of a country's Websites table, or None if the website is not in that country."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT w.id, w.url, coalesce(wp.name, w.label) AS label, w.score, w.audit_status,
                   w.audit_last_error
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

    ``audit_and_store_website`` marks the row ``audited`` or ``failed``; a failed
    audit that keeps a previous result leaves the row ``audited`` with its old
    score, and the row shows the error of that audit (``audit_last_error``). If even
    that bookkeeping raises (e.g. the database dropped), record the error and end
    the claim by the same rule, ``failed`` for a website without a previous result
    or with 3 failed audits in a row, else ``audited``, so its polling row stops
    spinning instead of staying ``auditing`` forever.
    """
    pool = await get_pool()
    try:
        await audit_and_store_website(pool, website_id, url)
    except Exception as exc:
        logger.exception("Dashboard audit failed for website %d", website_id)
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE websites SET audit_status = CASE WHEN last_audited_at IS NULL"
                " OR audit_attempts >= 3 THEN 'failed' ELSE 'audited' END,"
                " audit_last_error = $1 WHERE id = $2 AND audit_status = 'auditing'",
                str(exc)[:500],
                website_id,
            )


async def _country_detail(pool: asyncpg.Pool, country_slug: str) -> dict[str, Any] | None:
    """The country with this slug, with its cities and refreshes, or None."""
    async with pool.acquire() as conn:
        country = await conn.fetchrow(
            "SELECT iso, label, slug FROM countries WHERE slug = $1", country_slug
        )
        if country is None:
            return None

        cities = await conn.fetch(
            """
            SELECT
                ci.id, ci.label, ci.slug, ci.population,
                COUNT(DISTINCT wc.website_id) AS website_count,
                COUNT(DISTINCT CASE WHEN w.audit_status = 'audited'
                    THEN wc.website_id END) AS audited_count
            FROM cities ci
            LEFT JOIN website_cities wc ON wc.city_id = ci.id
            LEFT JOIN websites w ON w.id = wc.website_id
            WHERE ci.country = $1 AND ci.population >= $2
            GROUP BY ci.id, ci.label, ci.slug, ci.population
            ORDER BY ci.population DESC
            """,
            country["iso"],
            settings.city_min_population,
        )
        refreshes = await _refreshes(conn, country["iso"])

    return {
        "country": dict(country),
        "cities": [dict(r) for r in cities],
        "min_population": settings.city_min_population,
        "refreshes": refreshes.get(country["iso"], []),
    }


async def _website_detail(pool: asyncpg.Pool, website_id: int) -> dict[str, Any] | None:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT w.id, w.url, w.url_key, coalesce(wp.name, w.label) AS label, w.score,
                   w.audit_data, w.audit_status, w.audit_last_error, w.last_audited_at,
                   w.created_at, wp.address,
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
        f"{rebuilt.websites_moved} websites of agencies in Real Estate Radar moved, "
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
        {"countries": countries_data, "page": "countries", **_country_row_context()},
    )


@app.get("/countries/{country_slug}", response_class=HTMLResponse)
async def country_detail(request: Request, country_slug: str, page: int = 1):
    pool = await get_pool()
    data = await _country_detail(pool, country_slug)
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
            "pager_url": f"/countries/{country_slug}",
        },
    )


@app.get("/countries/{country_slug}/{city_slug}", response_class=HTMLResponse)
async def city_detail(request: Request, country_slug: str, city_slug: str, page: int = 1):
    pool = await get_pool()
    city = await _city(pool, country_slug, city_slug)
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
            "pager_url": f"/countries/{country_slug}/{city_slug}",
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


@app.post("/htmx/country/{iso}/active", response_class=HTMLResponse)
async def htmx_country_active(request: Request, iso: str, active: bool = Form(...)):
    """Activate (*active* true) or deactivate the country, and return its row.

    The daily run refreshes and audits the active countries only.  The value
    is set, not flipped, so that a repeated request changes nothing.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        updated = await conn.fetchval(
            "UPDATE countries SET active = $2 WHERE iso = $1 RETURNING iso", iso.upper(), active
        )
    if updated is None:
        return HTMLResponse("Not found", status_code=404)
    logger.info("Country %s %s on the dashboard", updated, "activated" if active else "deactivated")
    (country,) = await _country_list(pool, updated)
    return templates.TemplateResponse(
        request, "_country_row.html", {"c": country, **_country_row_context()}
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
            error=f"T{task.id} exists, but the website was rebuilt meanwhile:"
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

    The 503 response leaves out the database error: the reverse proxy exempts
    ``/health`` from basic auth, so the error would show host names, ports and
    user names to anyone on the network. The error goes to the log instead.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.fetchval("SELECT 1")
    except Exception:
        logger.exception("Health check failed: the database is unreachable")
        return JSONResponse(
            {"status": "unhealthy", "db": "disconnected"},
            status_code=503,
        )
    return JSONResponse({"status": "healthy", "db": "connected"})

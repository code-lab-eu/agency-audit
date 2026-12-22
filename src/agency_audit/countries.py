"""The progress of each country: its cities, its websites in each audit state, its refreshes.

The Countries page of the dashboard (``web/app.py``), ``agency-audit progress``
(``loop/tracking.py``) and the MCP tool ``get_country_progress``
(``mcp_server.py``) read the same figures from :func:`country_list`.

A website counts in every country where it has a place: the country of the
place (``places.country``), else the country of its city, so a website whose
places have no city counts too. A website with places in several cities of a
country counts once in that country.
"""

from __future__ import annotations

from typing import Any

import asyncpg

from agency_audit.config import settings
from agency_audit.sources import RETRY_AFTER


async def country_list(
    pool: asyncpg.Pool, iso: str | None = None, *, active_only: bool = False
) -> list[dict[str, Any]]:
    """Every country in ``discovery_rank`` order, or the country *iso* alone when given.

    With *active_only*, the active countries alone.

    A row has the rank, whether the country is active (``active``), its cities
    of at least ``city_min_population`` inhabitants (``cities``) with those that
    have a website with a Phorge task (``cities_covered``) and their percentage
    (``coverage``, None without cities), its websites (``websites_total``: those
    with a place in the country, as on its page) with their count per audit
    state (``websites_pending``, ``websites_auditing``, ``websites_audited``,
    ``websites_failed``), the pending ones that will never be claimed
    (``websites_pending_exhausted``: 3 audit attempts or more, which
    :func:`agency_audit.claims.claim_websites` skips),
    the average score of the audited ones (``avg_score``), and the refresh state
    of its places: the latest refresh by any source (``refreshed_at``), whether
    an attempt failed since (``refresh_failed``) and the latest failure
    (``refresh_failed_at``, None without one).
    """
    async with pool.acquire() as conn:
        # A website linked to several cities of a country counts once in its
        # counts and average: country_websites holds the distinct (country, website) pairs.
        rows = await conn.fetch(
            """
            WITH country_websites AS (
                SELECT DISTINCT coalesce(p.country, ci.country) AS country,
                       w.id, w.audit_status, w.audit_attempts, w.score
                FROM places p
                LEFT JOIN cities ci ON ci.id = p.city_id
                JOIN websites w ON w.url_key = p.url_key
                WHERE $1::text IS NULL OR coalesce(p.country, ci.country) = $1
            ),
            website_stats AS (
                SELECT country,
                       COUNT(*) AS websites_total,
                       COUNT(*) FILTER (WHERE audit_status = 'pending') AS websites_pending,
                       COUNT(*) FILTER (WHERE audit_status = 'auditing') AS websites_auditing,
                       COUNT(*) FILTER (WHERE audit_status = 'audited') AS websites_audited,
                       COUNT(*) FILTER (WHERE audit_status = 'failed') AS websites_failed,
                       -- claim_websites skips them: they are never audited.
                       COUNT(*) FILTER (
                           WHERE audit_status = 'pending' AND audit_attempts >= 3
                       ) AS websites_pending_exhausted,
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
                   coalesce(ws.websites_pending, 0) AS websites_pending,
                   coalesce(ws.websites_auditing, 0) AS websites_auditing,
                   coalesce(ws.websites_audited, 0) AS websites_audited,
                   coalesce(ws.websites_failed, 0) AS websites_failed,
                   coalesce(ws.websites_pending_exhausted, 0) AS websites_pending_exhausted,
                   coalesce(ws.avg_score, 0) AS avg_score
            FROM countries c
            LEFT JOIN website_stats ws ON ws.country = c.iso
            LEFT JOIN city_stats cs ON cs.country = c.iso
            WHERE ($1::text IS NULL OR c.iso = $1) AND (c.active OR NOT $3)
            ORDER BY c.discovery_rank
            """,
            iso,
            settings.city_min_population,
            active_only,
        )
        of_countries = await refreshes(conn, iso)
    countries = []
    for row in rows:
        of_country = of_countries.get(row["iso"], [])
        refreshed = [r["refreshed_at"] for r in of_country if r["refreshed_at"] is not None]
        failed = [r["failed_at"] for r in of_country if r["failed_at"] is not None]
        countries.append(
            {
                **dict(row),
                # Unrounded, so that a coverage just below the target never reaches it.
                "coverage": 100 * row["cities_covered"] / row["cities"] if row["cities"] else None,
                # The latest refresh by any source, and whether an attempt failed since.
                "refreshed_at": max(refreshed, default=None),
                "refresh_failed": bool(failed),
                "refresh_failed_at": max(failed, default=None),
            }
        )
    return countries


async def refreshes(
    conn: asyncpg.Connection, iso: str | None = None
) -> dict[str, list[dict[str, Any]]]:
    """The refresh state of each discovery source per country, of *iso* alone when given.

    An entry has the ``country`` with its ``label``, whether it is ``active``, the ``release`` and
    ``refreshed_at`` of the last refresh of the ``source``, ``None`` when it
    never refreshed the country, and the ``failed_release``, ``failed_at`` and
    ``error`` of the attempt that failed since, ``None`` when the last attempt
    succeeded: a refresh forgets the failure before it
    (:func:`agency_audit.sources.store_refresh`).  A failure has the time a
    person asked to retry it at the next tick (``retry_requested_at``, else
    ``None``) and the time of the next automatic try (``next_try_at``:
    ``failed_at`` plus :data:`agency_audit.sources.RETRY_AFTER`).
    """
    rows = await conn.fetch(
        """
        SELECT coalesce(r.country, f.country) AS country,
               coalesce(r.source, f.source) AS source,
               c.label, c.active,
               r.release, r.refreshed_at,
               f.release AS failed_release, f.failed_at, f.error,
               f.retry_requested_at, f.failed_at + $2::interval AS next_try_at
        FROM place_refreshes r
        FULL JOIN place_refresh_failures f ON f.source = r.source AND f.country = r.country
        JOIN countries c ON c.iso = coalesce(r.country, f.country)
        WHERE $1::text IS NULL OR coalesce(r.country, f.country) = $1
        ORDER BY 1, 2
        """,
        iso,
        RETRY_AFTER,
    )
    by_country: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_country.setdefault(row["country"], []).append(dict(row))
    return by_country

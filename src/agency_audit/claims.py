"""Row claims: give each pending website or city to exactly one worker.

The orchestrator, the MCP server and the dashboard share the database, so a
worker claims the rows it works on: one statement moves a website to
``auditing`` or a city to ``in_progress`` and records the claim time. The
selection uses ``FOR UPDATE SKIP LOCKED``, so concurrent claims never return
the same row and never wait for each other.

A worker that is killed leaves its claims behind; ``release_stale_claims``
returns claims older than ``AGENCY_AUDIT_CLAIM_TIMEOUT_MINUTES`` to ``pending``.
"""

from __future__ import annotations

import logging

import asyncpg

from agency_audit.config import settings
from agency_audit.db import get_pool

logger = logging.getLogger(__name__)


async def claim_websites(limit: int, country: str | None = None) -> list[asyncpg.Record]:
    """Claim up to *limit* pending websites for audit.

    The websites in a city of at least ``AGENCY_AUDIT_CITY_MIN_POPULATION``
    come first, those of the most populous city first; then the other
    websites with a city, then those without a city, oldest first.

    Args:
        limit: Maximum number of websites to claim.
        country: ISO code; when given, only the websites with a place in that
            country are claimed, and those without any place: a website with a
            Phorge task that no source finds any more stays queued.

    Returns:
        The claimed rows (id, url, label), now
        ``auditing``; empty when no pending website is left.
    """
    pool = await get_pool()
    claimed: list[asyncpg.Record] = await pool.fetch(
        """
        UPDATE websites
        SET audit_status = 'auditing', audit_claimed_at = now()
        WHERE id IN (
            SELECT w.id
            FROM websites w
            LEFT JOIN LATERAL (
                SELECT max(c.population) FILTER (WHERE c.population >= $3) AS population,
                       count(c.id) > 0 AS has_city,
                       count(*) > 0 AS has_place
                FROM places p
                LEFT JOIN cities c ON c.id = p.city_id
                WHERE p.url_key = w.url_key
                  AND ($2::text IS NULL OR coalesce(p.country, c.country) = $2)
            ) wp ON true
            WHERE w.audit_status = 'pending'
              AND w.audit_attempts < 3
              AND ($2::text IS NULL OR wp.has_place OR NOT EXISTS (
                  SELECT 1 FROM places p WHERE p.url_key = w.url_key
              ))
            ORDER BY wp.population DESC NULLS LAST, wp.has_city DESC, w.id
            LIMIT $1
            FOR UPDATE OF w SKIP LOCKED
        )
        RETURNING id, url, label
        """,
        limit,
        country.upper() if country else None,
        settings.city_min_population,
    )
    return claimed


async def claim_next_city(
    country: str | None = None, among_largest: int | None = None
) -> asyncpg.Record | None:
    """Claim the largest pending city for discovery.

    Only a city with at least ``AGENCY_AUDIT_CITY_MIN_POPULATION`` people is
    claimed: the import takes every locality of a country, and Google
    discovery keeps to the large cities, one Places search each.

    Args:
        country: ISO code; when omitted, the largest pending city of any
            country is claimed.
        among_largest: When given, only a city among the *among_largest*
            most populous cities of its country is claimed.

    Returns:
        The claimed row (id, country, label, slug, population and the
        ``bbox_*`` columns of its area), now ``in_progress``; ``None`` when no
        pending city at or above the threshold is left.
    """
    pool = await get_pool()
    return await pool.fetchrow(
        """
        UPDATE cities
        SET discovery_status = 'in_progress', discovery_claimed_at = now()
        WHERE id = (
            SELECT c.id
            FROM cities c
            WHERE c.discovery_status = 'pending'
              AND c.population >= $3
              AND ($1::text IS NULL OR c.country = $1)
              AND ($2::int IS NULL OR c.id IN (
                  SELECT l.id
                  FROM cities l
                  WHERE l.country = c.country
                  ORDER BY l.population DESC NULLS LAST, l.id
                  LIMIT $2
              ))
            ORDER BY c.population DESC, c.id
            LIMIT 1
            FOR UPDATE OF c SKIP LOCKED
        )
        RETURNING id, country, label, slug, population,
                  bbox_xmin, bbox_ymin, bbox_xmax, bbox_ymax
        """,
        country.upper() if country else None,
        among_largest,
        settings.city_min_population,
    )


async def release_stale_claims(timeout_minutes: int | None = None) -> dict[str, int]:
    """Return claims older than the timeout to ``pending``.

    Args:
        timeout_minutes: Claim age limit; defaults to
            ``AGENCY_AUDIT_CLAIM_TIMEOUT_MINUTES``.

    Returns:
        ``{"websites": n, "cities": m}``: the number of claims released.
    """
    if timeout_minutes is None:
        timeout_minutes = settings.claim_timeout_minutes

    pool = await get_pool()
    async with pool.acquire() as conn:
        websites = await conn.execute(
            """
            UPDATE websites SET audit_status = 'pending'
            WHERE audit_status = 'auditing'
              AND audit_claimed_at < now() - make_interval(mins => $1)
            """,
            timeout_minutes,
        )
        cities = await conn.execute(
            """
            UPDATE cities SET discovery_status = 'pending'
            WHERE discovery_status = 'in_progress'
              AND discovery_claimed_at < now() - make_interval(mins => $1)
            """,
            timeout_minutes,
        )

    released = {"websites": _row_count(websites), "cities": _row_count(cities)}
    logger.info(
        "Released %d website and %d city claims older than %d minutes",
        released["websites"],
        released["cities"],
        timeout_minutes,
    )
    return released


def _row_count(status: str) -> int:
    """Return the row count of a command status such as ``UPDATE 3``."""
    return int(status.rsplit(" ", 1)[-1])

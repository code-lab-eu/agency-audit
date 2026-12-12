"""Row claims: give each pending website to exactly one worker.

The orchestrator, the MCP server and the dashboard share the database, so a
worker claims the rows it works on: one statement moves a website to
``auditing`` and records the claim time. The selection uses ``FOR UPDATE SKIP
LOCKED``, so concurrent claims never return the same row and never wait for
each other.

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


async def release_stale_claims(timeout_minutes: int | None = None) -> int:
    """Return claims older than the timeout to ``pending``.

    Args:
        timeout_minutes: Claim age limit; defaults to
            ``AGENCY_AUDIT_CLAIM_TIMEOUT_MINUTES``.

    Returns:
        The number of website claims released.
    """
    if timeout_minutes is None:
        timeout_minutes = settings.claim_timeout_minutes

    pool = await get_pool()
    status = await pool.execute(
        """
        UPDATE websites SET audit_status = 'pending'
        WHERE audit_status = 'auditing'
          AND audit_claimed_at < now() - make_interval(mins => $1)
        """,
        timeout_minutes,
    )
    released = _row_count(status)
    logger.info("Released %d website claims older than %d minutes", released, timeout_minutes)
    return released


def _row_count(status: str) -> int:
    """Return the row count of a command status such as ``UPDATE 3``."""
    return int(status.rsplit(" ", 1)[-1])

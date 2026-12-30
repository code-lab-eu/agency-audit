"""Row claims: give each pending website to exactly one worker.

The orchestrator, the tick and the dashboard share the database, so a
worker claims the rows it works on: one statement moves a website to
``auditing`` and records the claim time. The selection uses ``FOR UPDATE SKIP
LOCKED``, so concurrent claims never return the same row and never wait for
each other. It runs once, as a ``MATERIALIZED`` common table expression that
the UPDATE joins: as the subquery of ``WHERE id IN (...)``, a plan that scans
it again for each row of ``websites`` skips the rows the UPDATE has already
locked and claims more rows than its ``LIMIT``.

A re-audit claims an ``audited`` website the same way (``claim_reaudits``); its
previous score and ``last_audited_at`` stay until the new audit overwrites them.
A website has a previous result when its ``last_audited_at`` is set; only an
audit sets it.

A worker that is killed leaves its claims behind; ``release_stale_claims``
returns claims older than ``AGENCY_AUDIT_CLAIM_TIMEOUT_MINUTES`` to ``failed``
when the last 3 audits of the website failed, else to ``pending`` when it has no
previous result, else to ``audited``.
"""

from __future__ import annotations

import logging
from collections.abc import Collection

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
            country are claimed, and those without any place: a reviewed
            website that no source finds any more stays queued
            (:func:`agency_audit.places.rebuild_websites`).

    Returns:
        The claimed rows (id, url, label), now
        ``auditing``; empty when no pending website is left.
    """
    pool = await get_pool()
    claimed: list[asyncpg.Record] = await pool.fetch(
        """
        WITH claim AS MATERIALIZED (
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
        UPDATE websites w
        SET audit_status = 'auditing', audit_claimed_at = now()
        FROM claim
        WHERE w.id = claim.id
        RETURNING w.id, w.url, w.label
        """,
        limit,
        country.upper() if country else None,
        settings.city_min_population,
    )
    return claimed


REAUDIT_DUE = """
    w.audit_status = 'audited'
    AND NOT w.needs_review
    AND w.last_audited_at < now() - make_interval(days => {days})
    AND ({countries}::text[] IS NULL
         OR EXISTS (
             SELECT 1
             FROM places p
             LEFT JOIN cities c ON c.id = p.city_id
             WHERE p.url_key = w.url_key
               AND coalesce(p.country, c.country) = ANY({countries}::text[])
         )
         OR NOT EXISTS (SELECT 1 FROM places p WHERE p.url_key = w.url_key))
"""
"""The condition on ``websites w`` of a website due for a re-audit.

Format it with the placeholders of the parameters ``days``, the age in days of
the last audit, and ``countries``, the ISO codes of the countries whose
websites are due, or NULL for every website. As in :func:`claim_websites`, a
website without any place belongs to every country: a reviewed website that
no source finds any more is re-audited too.
"""


async def claim_reaudits(
    limit: int,
    countries: list[str] | None = None,
    days: int | None = None,
    exclude: Collection[int] = (),
) -> list[asyncpg.Record]:
    """Claim up to *limit* audited websites due for a re-audit, the oldest audit first.

    A website is due when it is ``audited``, not flagged for review and was last
    audited more than *days* ago. The claim moves it to ``auditing`` and keeps its
    score and ``last_audited_at``.

    Args:
        limit: Maximum number of websites to claim.
        countries: ISO codes; when given, only the websites with a place in one
            of these countries are claimed, and those without any place.
        days: Age of the last audit; defaults to ``AGENCY_AUDIT_REAUDIT_DAYS``.
        exclude: Ids of websites not to claim, such as those whose re-audit
            failed earlier in the same run: they stay due.

    Returns:
        The claimed rows (id, url, label), now ``auditing``.
    """
    if countries == []:
        return []
    if days is None:
        days = settings.reaudit_days
    pool = await get_pool()
    due = REAUDIT_DUE.format(days="$3", countries="$2")
    claimed: list[asyncpg.Record] = await pool.fetch(
        f"""
        WITH claim AS MATERIALIZED (
            SELECT w.id
            FROM websites w
            WHERE {due}
              AND w.id <> ALL($4::int[])
            ORDER BY w.last_audited_at, w.id
            LIMIT $1
            FOR UPDATE OF w SKIP LOCKED
        )
        UPDATE websites w
        SET audit_status = 'auditing', audit_claimed_at = now()
        FROM claim
        WHERE w.id = claim.id
        RETURNING w.id, w.url, w.label
        """,
        limit,
        [country.upper() for country in countries] if countries is not None else None,
        days,
        list(exclude),
    )
    return claimed


async def release_stale_claims(timeout_minutes: int | None = None) -> int:
    """Return claims older than the timeout to ``failed``, ``pending`` or ``audited``.

    A website whose last 3 audits failed (``audit_attempts`` of 3 or more)
    returns to ``failed``, as the failure rule of ``loop.audits`` marks it, and
    as ``claim_websites`` and ``claim_reaudits`` no longer take it. Any other
    website returns to ``pending`` when it has no previous result
    (``last_audited_at`` NULL), else to ``audited`` with that result.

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
        UPDATE websites
        SET audit_status = CASE WHEN audit_attempts >= 3 THEN 'failed'
                                WHEN last_audited_at IS NULL THEN 'pending'
                                ELSE 'audited' END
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

"""Re-audits of websites audited more than ``AGENCY_AUDIT_REAUDIT_DAYS`` ago.

Scores go stale: websites change, and every change of the audit code makes the
stored scores obsolete. A re-audit claims an ``audited`` website with
:func:`agency_audit.claims.claim_reaudits`, the oldest audit first, and audits
it again; it never sets the website back to ``pending``, so a re-audit does not
compete with the new websites in their queue. The previous score and
``last_audited_at`` stay until the new audit overwrites them; a failed re-audit
keeps them and records its error, and a stale claim returns to ``audited``. The
third failed audit in a row marks the website ``failed``.

``agency-audit tick`` re-audits with the part of its limit per run that the new
audits left (:func:`reaudit_websites`); ``agency-audit run`` and ``agency-audit
reaudit --action trigger`` re-audit up to their own limit and log the run
(:func:`run_reaudits`).
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

import asyncpg

from agency_audit.claims import REAUDIT_DUE, claim_reaudits
from agency_audit.config import settings
from agency_audit.db import get_pool
from agency_audit.loop.audits import audit_claimed_websites

logger = logging.getLogger(__name__)

# Max websites to list per re-audit queue query (prevent overwhelming the system)
MAX_REAUDIT_BATCH = 500


# ──────────────────────────────────────────────────────────────────────
# Re-audit queue
# ──────────────────────────────────────────────────────────────────────


async def get_reaudit_queue(
    interval_days: int | None = None,
    limit: int = MAX_REAUDIT_BATCH,
    country: str | None = None,
) -> list[dict[str, Any]]:
    """Get the websites due for a re-audit, in the order they are re-audited.

    The websites that :func:`agency_audit.claims.claim_reaudits` would claim.

    Args:
        interval_days: Number of days since last audit to trigger re-audit;
            defaults to ``AGENCY_AUDIT_REAUDIT_DAYS``.
        limit: Maximum number of websites to return.
        country: Optional country ISO code to filter by.

    Returns:
        List of website dicts with id, url, score, last_audited_at, age_days, country.
    """
    if interval_days is None:
        interval_days = settings.reaudit_days
    pool = await get_pool()

    query = f"""SELECT w.id, w.url, w.label, w.score,
                       w.last_audited_at,
                       EXTRACT(DAY FROM now() - w.last_audited_at)::int AS age_days,
                       (SELECT ci.country
                        FROM website_cities wc
                        JOIN cities ci ON ci.id = wc.city_id
                        WHERE wc.website_id = w.id
                        LIMIT 1) AS country
                FROM websites w
                WHERE {REAUDIT_DUE.format(days="$1", countries="$2")}
                ORDER BY w.last_audited_at, w.id
                LIMIT $3"""

    async with pool.acquire() as conn:
        rows = await conn.fetch(query, interval_days, [country.upper()] if country else None, limit)

    websites = [
        {
            "id": row["id"],
            "url": row["url"],
            "label": row["label"],
            "score": row["score"],
            "last_audited_at": row["last_audited_at"].isoformat()
            if row["last_audited_at"]
            else None,
            "age_days": int(row["age_days"]) if row["age_days"] else None,
            "country": row["country"] or "",
        }
        for row in rows
    ]

    logger.info("Re-audit queue: %d websites overdue (>%d days)", len(websites), interval_days)
    return websites


# ──────────────────────────────────────────────────────────────────────
# Re-audits
# ──────────────────────────────────────────────────────────────────────


async def reaudit_websites(
    limit: int,
    countries: list[str] | None = None,
    interval_days: int | None = None,
    concurrency: int | None = None,
) -> tuple[int, int]:
    """Re-audit up to *limit* websites due for a re-audit, the oldest audit first.

    Each website is re-audited at most once: a failed re-audit stays due for the
    next run, until the third failure in a row marks it ``failed``.

    Args:
        limit: Maximum number of websites to re-audit.
        countries: ISO codes; only the websites of these countries are
            re-audited (see :func:`agency_audit.claims.claim_reaudits`); None
            for every website.
        interval_days: Age in days of the last audit; defaults to
            ``AGENCY_AUDIT_REAUDIT_DAYS``.
        concurrency: Number of workers; defaults to
            ``AGENCY_AUDIT_AUDIT_CONCURRENCY``.

    Returns:
        The number of re-audits that succeeded and the number that failed.
    """
    budget = limit
    # A failed re-audit stays due: the run does not claim a website twice.
    claimed_ids: set[int] = set()

    async def _claim() -> asyncpg.Record | None:
        nonlocal budget
        if budget <= 0:
            return None
        budget -= 1
        claimed = await claim_reaudits(1, countries, interval_days, exclude=claimed_ids)
        if not claimed:
            return None
        claimed_ids.add(claimed[0]["id"])
        return claimed[0]

    succeeded, failed = await audit_claimed_websites(
        _claim, concurrency if concurrency is not None else settings.audit_concurrency
    )
    return succeeded, failed


async def run_reaudits(
    limit: int,
    country: str | None = None,
    interval_days: int | None = None,
    concurrency: int | None = None,
) -> dict[str, int]:
    """Re-audit up to *limit* websites due for a re-audit and log the run.

    Args:
        limit: Maximum number of websites to re-audit.
        country: Optional country ISO code to filter by.
        interval_days: Age in days of the last audit; defaults to
            ``AGENCY_AUDIT_REAUDIT_DAYS``.
        concurrency: Number of workers; defaults to
            ``AGENCY_AUDIT_AUDIT_CONCURRENCY``.

    Returns:
        The number of re-audits that ``succeeded`` and that ``failed``.
    """
    if interval_days is None:
        interval_days = settings.reaudit_days
    started_at = time.monotonic()
    succeeded, failed = await reaudit_websites(
        limit, [country] if country else None, interval_days, concurrency
    )

    # audit_log.country references countries: NULL for a run of every country,
    # as the tick logs a run that refreshed none.
    country_val = country.upper() if country else None
    pool = await get_pool()
    await pool.execute(
        """INSERT INTO audit_log
           (country, run_type, started_at, finished_at, duration_seconds,
            items_processed, items_succeeded, items_failed, summary)
           VALUES ($1, 'reaudit', now() - make_interval(secs => $2::numeric(8,2)), now(),
                   $2, $3, $4, $5, $6::jsonb)""",
        country_val,
        round(time.monotonic() - started_at, 2),
        succeeded + failed,
        succeeded,
        failed,
        _make_json(
            {
                "succeeded": succeeded,
                "failed": failed,
                "interval_days": interval_days,
                "country": country_val,
            }
        ),
    )

    logger.info(
        "Re-audits of %s: %d succeeded, %d failed",
        country_val or "all countries",
        succeeded,
        failed,
    )
    return {"succeeded": succeeded, "failed": failed}


def _make_json(obj: Any) -> str:
    return json.dumps(obj, default=str)

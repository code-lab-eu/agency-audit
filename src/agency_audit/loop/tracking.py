"""Progress tracking for the operational loop.

Logs discovery and audit runs to the audit_log table with timestamps,
durations, success/failure counts, and structured summaries.

Also provides overall progress queries (how many cities and websites, how
many websites audited, by country, with timing stats).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from agency_audit.config import settings
from agency_audit.db import get_pool

if TYPE_CHECKING:
    from agency_audit.loop.tick import TickResult

logger = logging.getLogger(__name__)


@dataclass
class AuditLogEntry:
    """Represents a row in the audit_log table."""

    id: int | None = None
    country: str | None = None
    run_type: str = "full_loop"
    started_at: datetime | None = None
    finished_at: datetime | None = None
    duration_seconds: float | None = None
    items_processed: int = 0
    items_succeeded: int = 0
    items_failed: int = 0
    summary: dict[str, Any] = field(default_factory=dict)
    error: str | None = None


# ──────────────────────────────────────────────────────────────────────
# Logging helpers
# ──────────────────────────────────────────────────────────────────────


async def log_discovery_run(
    country: str,
    sources_refreshed: int,
    places_found: int,
    duration_seconds: float,
    errors: list[str] | None = None,
) -> int:
    """Log a discovery run for a country: the refresh of its places by the sources.

    Each source counts as one item: a refresh that succeeded, or one of
    *errors*, a refresh that failed or a release that could not be read.

    Returns the audit_log ID.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        log_id = await conn.fetchval(
            """INSERT INTO audit_log
               (country, run_type, finished_at, duration_seconds,
                items_processed, items_succeeded, items_failed, summary)
               VALUES ($1, 'discovery', now(), $2, $3, $4, $5, $6::jsonb)
               RETURNING id""",
            country,
            round(duration_seconds, 2),
            sources_refreshed + len(errors or []),
            sources_refreshed,
            len(errors or []),
            _make_json(
                {
                    "sources_refreshed": sources_refreshed,
                    "places_found": places_found,
                    "errors": errors or [],
                }
            ),
        )
    logger.info(
        "Discovery run logged: %s — %d sources refreshed, %d places (%.1fs)",
        country,
        sources_refreshed,
        places_found,
        duration_seconds,
    )
    return int(log_id)


async def log_audit_run(
    website_id: int,
    score: int,
    duration_seconds: float,
    country: str | None = None,
    success: bool = True,
    error: str | None = None,
) -> int:
    """Log an individual website audit run.

    Returns the audit_log ID.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        # Resolve country if not provided
        if country is None:
            country = await conn.fetchval(
                """SELECT c.country
                   FROM website_cities wc
                   JOIN cities c ON c.id = wc.city_id
                   WHERE wc.website_id = $1
                   LIMIT 1""",
                website_id,
            )

        log_id = await conn.fetchval(
            """INSERT INTO audit_log
               (country, run_type, finished_at, duration_seconds,
                items_processed, items_succeeded, items_failed, summary, error)
               VALUES ($1, 'audit', now(), $2, 1, $3, $4, $5::jsonb, $6)
               RETURNING id""",
            country,
            round(duration_seconds, 2),
            1 if success else 0,
            0 if success else 1,
            _make_json({"website_id": website_id, "score": score}),
            error,
        )
    return int(log_id)


async def log_full_loop_run(
    country: str | None,
    sources_refreshed: int,
    places_found: int,
    websites_audited: int,
    audits_succeeded: int,
    audits_failed: int,
    qc_findings: int,
    reaudits_succeeded: int,
    reaudits_failed: int,
    duration_seconds: float,
    errors: list[str] | None = None,
    sources_failed: int = 0,
) -> int:
    """Log a full operational loop run.

    Each source counts as one item, as in :func:`log_discovery_run`: a refresh
    that succeeded, or one of the *sources_failed*, which are in *errors* too;
    so does each audit and re-audit.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        log_id = await conn.fetchval(
            """INSERT INTO audit_log
               (country, run_type, finished_at, duration_seconds,
                items_processed, items_succeeded, items_failed, summary)
               VALUES ($1, 'full_loop', now(), $2, $3, $4, $5, $6::jsonb)
               RETURNING id""",
            country,
            round(duration_seconds, 2),
            sources_refreshed
            + sources_failed
            + websites_audited
            + reaudits_succeeded
            + reaudits_failed,
            sources_refreshed + audits_succeeded + reaudits_succeeded,
            audits_failed + reaudits_failed + len(errors or []),
            _make_json(
                {
                    "sources_refreshed": sources_refreshed,
                    "places_found": places_found,
                    "websites_audited": websites_audited,
                    "audits_succeeded": audits_succeeded,
                    "audits_failed": audits_failed,
                    "qc_findings": qc_findings,
                    "reaudits_succeeded": reaudits_succeeded,
                    "reaudits_failed": reaudits_failed,
                    "errors": errors or [],
                }
            ),
        )
    return int(log_id)


async def log_tick_run(result: TickResult) -> int:
    """Log a tick (``agency-audit tick``); return the audit_log ID.

    Each audit and re-audit counts as one item; so does the refresh of the
    tick, if any, and its country is the country of the row.
    """
    attempted = result.country is not None
    refreshed = result.refresh is not None
    refresh = result.refresh
    pool = await get_pool()
    log_id = await pool.fetchval(
        """INSERT INTO audit_log
           (country, run_type, finished_at, duration_seconds,
            items_processed, items_succeeded, items_failed, summary, error)
           VALUES ($1, 'tick', now(), $2, $3, $4, $5, $6::jsonb, $7)
           RETURNING id""",
        result.country,
        result.duration_seconds,
        result.audited + result.failed + result.reaudited + result.reaudits_failed + attempted,
        result.audited + result.reaudited + refreshed,
        result.failed + result.reaudits_failed + (attempted and not refreshed),
        _make_json(
            {
                "line": result.summary(),
                "released_websites": result.released_websites,
                "audited": result.audited,
                "failed": result.failed,
                "reaudited": result.reaudited,
                "reaudits_failed": result.reaudits_failed,
                "source": result.source,
                "release": result.release,
                "places_found": refresh.found if refresh else None,
                "places_created": refresh.places.created if refresh else None,
                "places_deleted": refresh.places.deleted if refresh else None,
                "websites_created": refresh.places.websites.websites_created if refresh else None,
                "websites_deleted": refresh.places.websites.websites_deleted if refresh else None,
            }
        ),
        result.refresh_error,
    )
    return int(log_id)


# ──────────────────────────────────────────────────────────────────────
# Progress queries
# ──────────────────────────────────────────────────────────────────────


async def get_progress() -> dict[str, Any]:
    """Get overall progress across the entire pipeline.

    Returns:
        Dict with per-country and overall stats.
    """
    pool = await get_pool()

    async with pool.acquire() as conn:
        # Overall counts
        total_countries = await conn.fetchval("SELECT COUNT(*) FROM countries WHERE active = true")
        # The cities the dashboard lists: those at or above the population
        # threshold, not every imported locality.
        total_cities = await conn.fetchval(
            "SELECT COUNT(*) FROM cities WHERE population >= $1",
            settings.city_min_population,
        )

        # Website stats
        total_websites = await conn.fetchval("SELECT COUNT(*) FROM websites")
        websites_audited = await conn.fetchval(
            "SELECT COUNT(*) FROM websites WHERE audit_status = 'audited'"
        )
        websites_pending = await conn.fetchval(
            "SELECT COUNT(*) FROM websites WHERE audit_status = 'pending'"
        )
        websites_failed = await conn.fetchval(
            "SELECT COUNT(*) FROM websites WHERE audit_status = 'failed'"
        )
        websites_needing_review = await conn.fetchval(
            "SELECT COUNT(*) FROM websites WHERE needs_review = true"
        )

        # Average score
        avg_score = await conn.fetchval(
            "SELECT ROUND(AVG(score), 1) FROM websites WHERE audit_status = 'audited'"
        )

        # Per-country breakdown. A website linked to several cities of a country
        # counts once in its average: country_scores averages the distinct
        # (country, website) pairs.
        per_country = await conn.fetch(
            """WITH country_scores AS (
                   SELECT country, ROUND(AVG(score), 1) AS avg_score
                   FROM (
                       SELECT DISTINCT ci.country, w.id, w.score
                       FROM cities ci
                       JOIN website_cities wc ON wc.city_id = ci.id
                       JOIN websites w ON w.id = wc.website_id
                       WHERE w.audit_status = 'audited'
                   ) AS audited
                   GROUP BY country
               )
               SELECT
                   c.iso,
                   c.label,
                   COUNT(DISTINCT ci.id) FILTER (WHERE ci.population >= $1) AS total_cities,
                   COUNT(DISTINCT w.id) AS total_websites,
                   COUNT(DISTINCT w.id) FILTER (WHERE w.audit_status = 'audited')
                       AS websites_audited,
                   s.avg_score
               FROM countries c
               LEFT JOIN country_scores s ON s.country = c.iso
               LEFT JOIN cities ci ON ci.country = c.iso
               LEFT JOIN website_cities wc ON wc.city_id = ci.id
               LEFT JOIN websites w ON w.id = wc.website_id
               WHERE c.active = true
               GROUP BY c.iso, c.label, s.avg_score
               ORDER BY c.label""",
            settings.city_min_population,
        )

        # Recent runs
        recent_runs = await conn.fetch(
            """SELECT id, country, run_type, started_at, finished_at,
                      duration_seconds, items_processed, items_succeeded, items_failed, summary
               FROM audit_log
               ORDER BY started_at DESC
               LIMIT 20"""
        )

    return {
        "overview": {
            "countries": total_countries,
            "cities_total": total_cities,
            "websites_total": total_websites,
            "websites_audited": websites_audited,
            "websites_pending": websites_pending,
            "websites_failed": websites_failed,
            "websites_needing_review": websites_needing_review,
            "avg_score": float(avg_score) if avg_score else 0,
        },
        "per_country": [
            {
                "iso": r["iso"],
                "label": r["label"],
                "total_cities": r["total_cities"],
                "total_websites": r["total_websites"],
                "websites_audited": r["websites_audited"],
                "avg_score": float(r["avg_score"]) if r["avg_score"] else 0,
            }
            for r in per_country
        ],
        "recent_runs": [
            {
                "id": r["id"],
                "country": r["country"],
                "run_type": r["run_type"],
                "started_at": r["started_at"].isoformat() if r["started_at"] else None,
                "finished_at": r["finished_at"].isoformat() if r["finished_at"] else None,
                "duration_seconds": float(r["duration_seconds"]) if r["duration_seconds"] else 0,
                "items_processed": r["items_processed"],
                "items_succeeded": r["items_succeeded"],
                "items_failed": r["items_failed"],
            }
            for r in recent_runs
        ],
    }


# ──────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────


def _make_json(obj: Any) -> str:
    """Serialize an object to JSON string for JSONB storage."""
    return json.dumps(obj, default=str)

"""FastMCP server with read-only tools on the agency-audit database.

The web app serves it over Streamable HTTP at ``/mcp`` (``web/app.py``),
stateless and with JSON responses; in production that is
``http://agencyaudit.lan/mcp``, behind the basic auth of the reverse proxy.
The tools only read.

Tools:
  get_stats             — Returns summary counts of the websites
  get_country_progress  — Returns per country its websites in each audit state
  get_tick_runs         — Returns the latest ticks: their times, audits, refresh
                          and seconds per audit
  get_platform_counts   — Returns per platform its websites and those in Real
                          Estate Radar, and the audited websites without one
"""

from __future__ import annotations

import logging
from typing import Annotated, Any

from fastmcp import FastMCP
from pydantic import Field

from agency_audit.audit.platform_detection import PLATFORM_RULES
from agency_audit.countries import country_list
from agency_audit.db import get_pool

logger = logging.getLogger(__name__)

mcp = FastMCP(
    name="agency-audit",
    instructions=(
        "Read-only MCP server on the production data of Agency Audit, which "
        "discovers real estate agency websites and audits them. "
        "Use get_stats for the counts of websites discovered, audited and "
        "pending, and their average score. Use get_country_progress for each "
        "country, the active ones by default: its websites pending, auditing, "
        "audited and failed, the pending ones that will never be audited after "
        "3 attempts, its cities and the refresh of its places. "
        "Use get_tick_runs for the latest runs of the tick (agency-audit tick), "
        "newest first: their start and end, duration, audits, refresh, and the "
        "seconds per audited website of a run without a refresh. "
        "Use get_platform_counts for each known platform: whether the scraper "
        "supports it, its websites and those in Real Estate Radar, and the "
        "audited websites without a known platform."
    ),
)


# ---------------------------------------------------------------------------
# Tool: get_stats
# ---------------------------------------------------------------------------


@mcp.tool(annotations={"readOnlyHint": True})
async def get_stats() -> dict[str, Any]:
    """Return summary statistics about the discovery & audit pipeline.

    Returns:
        Dict with websites_discovered, websites_audited, websites_pending,
        average_score.
    """
    pool = await get_pool()

    async with pool.acquire() as conn:
        websites_discovered = await conn.fetchval("SELECT COUNT(*) FROM websites")
        websites_audited = await conn.fetchval(
            "SELECT COUNT(*) FROM websites WHERE audit_status = 'audited'"
        )
        websites_pending = await conn.fetchval(
            "SELECT COUNT(*) FROM websites WHERE audit_status = 'pending'"
        )
        avg_score = await conn.fetchval(
            "SELECT COALESCE(AVG(score), 0) FROM websites WHERE audit_status = 'audited'"
        )

    return {
        "websites_discovered": websites_discovered,
        "websites_audited": websites_audited,
        "websites_pending": websites_pending,
        "average_score": round(float(avg_score), 2),
    }


# ---------------------------------------------------------------------------
# Tool: get_country_progress
# ---------------------------------------------------------------------------


@mcp.tool(annotations={"readOnlyHint": True})
async def get_country_progress(active_only: bool = True) -> list[dict[str, Any]]:
    """Return the progress of each country, in discovery order (``discovery_rank``).

    A website counts in each country where it has a place, with or without a
    city, and once per country.

    Args:
        active_only: Only the active countries, which the tick discovers and
            audits; False for every country.

    Returns:
        A dict per country with iso, label, slug, active, discovery_rank;
        cities (of at least the minimum population), cities_covered (with a
        website that has a Phorge task) and coverage (their percentage, None
        without cities); websites_total and its websites_pending,
        websites_auditing, websites_audited and websites_failed;
        websites_pending_exhausted (pending after 3 audit attempts or more,
        never claimed again); avg_score of the audited websites; refreshed_at
        (ISO 8601, the latest refresh of its places by any source, None if
        never), refresh_failed (whether a refresh failed since) and
        refresh_failed_at (ISO 8601, the latest failure, None without one).
    """
    pool = await get_pool()
    return [
        {
            **country,
            "avg_score": float(country["avg_score"]),
            "refreshed_at": (
                country["refreshed_at"].isoformat() if country["refreshed_at"] else None
            ),
            "refresh_failed_at": (
                country["refresh_failed_at"].isoformat() if country["refresh_failed_at"] else None
            ),
        }
        for country in await country_list(pool, active_only=active_only)
    ]


# ---------------------------------------------------------------------------
# Tool: get_tick_runs
# ---------------------------------------------------------------------------

_TICK_RUNS = """
    SELECT started_at,
           finished_at,
           duration_seconds::float8 AS duration_seconds,
           (summary->>'released_websites')::int AS released_websites,
           (summary->>'audited')::int AS audited,
           (summary->>'failed')::int AS failed,
           (summary->>'reaudited')::int AS reaudited,
           (summary->>'reaudits_failed')::int AS reaudits_failed,
           summary->>'source' AS source,
           country,
           summary->>'release' AS release,
           (summary->>'places_found')::int AS places_found,
           (summary->>'places_created')::int AS places_created,
           (summary->>'places_deleted')::int AS places_deleted,
           (summary->>'websites_created')::int AS websites_created,
           (summary->>'websites_deleted')::int AS websites_deleted,
           error
    FROM audit_log
    WHERE run_type = 'tick'
    ORDER BY finished_at DESC, id DESC
    LIMIT $1
"""


@mcp.tool(annotations={"readOnlyHint": True})
async def get_tick_runs(limit: Annotated[int, Field(ge=1)] = 30) -> list[dict[str, Any]]:
    """Return the latest *limit* runs of the tick (``agency-audit tick``), newest first.

    Each run has its ``started_at`` and ``finished_at`` (ISO 8601),
    ``duration_seconds``, which covers the whole run, the refresh included,
    ``released_websites``, the new audits (``audited``, ``failed``), the
    re-audits (``reaudited``, ``reaudits_failed``), and its refresh: ``source``,
    ``country`` and ``release``, the places found, created and deleted, the
    websites created and deleted, and ``error``, the error of a refresh that
    failed or of a source whose latest release could not be read.  A run whose
    ``source`` is null refreshed no country.

    ``audit_seconds_per_website`` is the wall time of a run without a refresh
    divided by its audits, new audits and re-audits, failed ones included: the
    seconds per website at the ``audit_concurrency`` of that run, which the
    run does not record.  It is null for a run with a refresh, whose duration
    includes the refresh, and for a run without audits.
    """
    pool = await get_pool()
    rows = await pool.fetch(_TICK_RUNS, limit)
    runs = []
    for row in rows:
        run = dict(row)
        run["started_at"] = row["started_at"].isoformat()
        run["finished_at"] = row["finished_at"].isoformat()
        audits = sum(row[key] or 0 for key in ("audited", "failed", "reaudited", "reaudits_failed"))
        run["audit_seconds_per_website"] = (
            round(row["duration_seconds"] / audits, 2) if row["source"] is None and audits else None
        )
        runs.append(run)
    return runs


# ---------------------------------------------------------------------------
# Tool: get_platform_counts
# ---------------------------------------------------------------------------

# The websites of each platform id that the audit stored, and of those the ones in
# Real Estate Radar (with a Phorge task); then, with a NULL platform, the audited
# websites whose platform is absent or none of the ids in $1.
_PLATFORM_COUNTS = """
    SELECT audit_data->>'platform' AS platform,
           COUNT(*)::int AS websites,
           (COUNT(*) FILTER (WHERE phorge_task_id IS NOT NULL))::int AS websites_in_radar
    FROM websites
    WHERE audit_data->>'platform' = ANY($1::text[])
    GROUP BY 1
    UNION ALL
    SELECT NULL,
           COUNT(*)::int,
           (COUNT(*) FILTER (WHERE phorge_task_id IS NOT NULL))::int
    FROM websites
    WHERE audit_status = 'audited'
      AND (audit_data->>'platform' IS NULL OR audit_data->>'platform' <> ALL($1::text[]))
"""


@mcp.tool(annotations={"readOnlyHint": True})
async def get_platform_counts() -> list[dict[str, Any]]:
    """Return the websites of each platform that the audit detects, and of none.

    The audit stores the id of the detected ``PlatformRule`` in
    ``audit_data->>'platform'`` (``audit/platform_detection.py``); a website is
    in Real Estate Radar when it has a Phorge task.

    Returns:
        A dict per rule of ``PLATFORM_RULES``, in their order, with ``platform``
        (the rule id), ``label``, ``supported`` (whether the scraper has code
        shared across the sites of the platform), ``websites`` (those whose
        audit found that platform, 0 for none) and ``websites_in_radar`` (of
        those, the ones in Real Estate Radar). Then one dict with ``platform``,
        ``label`` and ``supported`` None that counts the audited websites whose
        audit found no known platform: none, or one whose rule was removed
        since, and the audits made before platform detection, which store no
        platform until their re-audit. Each audited website counts once.
    """
    pool = await get_pool()
    rows = await pool.fetch(_PLATFORM_COUNTS, [rule.id for rule in PLATFORM_RULES])
    counts = {row["platform"]: row for row in rows}

    def platform(
        platform_id: str | None, label: str | None, supported: bool | None
    ) -> dict[str, Any]:
        row = counts.get(platform_id)
        return {
            "platform": platform_id,
            "label": label,
            "supported": supported,
            "websites": row["websites"] if row else 0,
            "websites_in_radar": row["websites_in_radar"] if row else 0,
        }

    return [
        *(platform(rule.id, rule.label, rule.supported) for rule in PLATFORM_RULES),
        platform(None, None, None),
    ]

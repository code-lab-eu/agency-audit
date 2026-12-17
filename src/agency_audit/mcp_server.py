"""FastMCP server with read-only tools on the agency-audit database.

The web app serves it over Streamable HTTP at ``/mcp`` (``web/app.py``),
stateless and with JSON responses; in production that is
``http://agencyaudit.lan/mcp``, behind the basic auth of the reverse proxy.
The tools only read.

Tools:
  get_stats             — Returns summary counts of the websites
  get_country_progress  — Returns per country its websites in each audit state
"""

from __future__ import annotations

import logging
from typing import Any

from fastmcp import FastMCP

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
        "3 attempts, its cities and the refresh of its places."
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
        never) and refresh_failed (whether a refresh failed since).
    """
    pool = await get_pool()
    return [
        {
            **country,
            "avg_score": float(country["avg_score"]),
            "refreshed_at": (
                country["refreshed_at"].isoformat() if country["refreshed_at"] else None
            ),
        }
        for country in await country_list(pool, active_only=active_only)
    ]

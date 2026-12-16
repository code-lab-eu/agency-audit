"""FastMCP server with read-only tools on the agency-audit database.

The web app serves it over Streamable HTTP at ``/mcp`` (``web/app.py``),
stateless and with JSON responses; in production that is
``http://agencyaudit.lan/mcp``, behind the basic auth of the reverse proxy.
The tools only read: discovery and audits run in the tick.

Tools:
  get_stats  — Returns summary counts of the websites
"""

from __future__ import annotations

import logging
from typing import Any

from fastmcp import FastMCP

from agency_audit.db import get_pool

logger = logging.getLogger(__name__)

mcp = FastMCP(
    name="agency-audit",
    instructions=(
        "Read-only MCP server on the production data of Agency Audit, which "
        "discovers real estate agency websites and audits them. "
        "Use get_stats for the counts of websites discovered, audited and "
        "pending, and their average score."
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

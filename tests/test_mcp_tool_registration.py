"""MCP tool registration tests — verifies that the read-only tools are declared
on the FastMCP server at import time.

These tests are intentionally DB-free: no autouse DB fixtures, no PostgreSQL
requirement.  The @mcp.tool decorator registers tools when the module loads,
so checking mcp.list_tools() does not need a database connection.
"""

from __future__ import annotations

from agency_audit.mcp_server import mcp

EXPECTED_TOOLS = {
    "get_country_progress",
    "get_platform_counts",
    "get_stats",
    "get_tick_runs",
}


async def test_expected_tools_registered() -> None:
    """Importing mcp_server registers exactly the expected tools."""
    tools = await mcp.list_tools()
    assert {t.name for t in tools} == EXPECTED_TOOLS


async def test_tools_are_read_only() -> None:
    """Every tool declares that it only reads."""
    for tool in await mcp.list_tools():
        assert tool.annotations is not None, tool.name
        assert tool.annotations.readOnlyHint is True, tool.name

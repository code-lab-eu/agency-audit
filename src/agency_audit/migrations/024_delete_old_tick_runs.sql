-- 024_delete_old_tick_runs.sql — Delete the tick runs that discovered a city
--
-- The MCP tool get_tick_runs (agency_audit.mcp_server) reads the tick rows of
-- audit_log, and takes a run whose summary->>'source' is NULL for a run that
-- refreshed nothing, so that its duration is that of its audits.  Ticks before
-- the refresh per country (commit b7d4b56, merged 2026-12-09) discovered a city
-- instead: their summary has no source key and holds city and websites_found,
-- and their duration includes the discovery.  Ticks up to the removal of the
-- discovery per city (commit d5be7d2) also hold released_cities.  Both would
-- count as runs without a refresh and skew the seconds per audit, so they go
-- ("Data is disposable" in AGENTS.md); the ticks of the current code have a
-- source key, null or not, and no released_cities.

DELETE FROM audit_log
WHERE run_type = 'tick'
  AND (summary IS NULL OR NOT summary ? 'source' OR summary ? 'released_cities');

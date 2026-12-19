-- 026_drop_discovery_log.sql — Drop the table discovery_log
--
-- discovery_log recorded each search of the discovery per city and each
-- website that it found.  Its last writer, log_found (agency_audit.places),
-- went with the MCP tool report_website (T1522): discovery now refreshes the
-- places of a country (agency_audit.places.refresh_places), and each place
-- holds its source and first_seen.  The table holds old rows only, which go
-- ("Data is disposable" in AGENTS.md); the dashboard shows the places found
-- most recently (agency_audit.web.app) instead.

DROP TABLE discovery_log;

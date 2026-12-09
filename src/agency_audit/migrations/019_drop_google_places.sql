-- 019_drop_google_places.sql — Delete the content of Google Maps discovery
--
-- Google Maps discovery is removed: the Google Maps Platform Terms (§3.2.3)
-- allow keeping no Places content but the place id.  Its rows are deleted, not
-- moved to another source (AGENTS.md, "Data is disposable").
--
-- * The places with source 'google' are deleted, and 'google' leaves the CHECK
--   constraint of places.source.  The rebuild after the migrations
--   (agency_audit.places.rebuild_websites) then deletes the websites that no
--   other place has, with their audits; a website with a Phorge task stays.
-- * A website takes the name of the place it was created with as its label.
--   The label of a website with a Google place, or with no place left, is
--   replaced by the name of its display place (website_place), NULL when it
--   has none.
-- * The discovery_log rows of the Google agents are deleted: a 'found' row
--   holds the name of the place in search_query.  Before the places table
--   (013) the caller of the MCP tool report_website chose the agent name, so
--   a Google row can carry any name.  Every row is deleted but those of the
--   agents that still write the table: the place sources 'overture' and 'osm'
--   (agency_audit.places.log_found) and 'loop_orchestrator'
--   (agency_audit.loop.retry.mark_failed_discovery).

UPDATE websites w
SET label = NULL
WHERE EXISTS (SELECT 1 FROM places p WHERE p.url_key = w.url_key AND p.source = 'google')
   OR NOT EXISTS (SELECT 1 FROM places p WHERE p.url_key = w.url_key);

DELETE FROM places WHERE source = 'google';

UPDATE websites w
SET label = wp.name
FROM website_place wp
WHERE wp.website_id = w.id
  AND w.label IS NULL;

DELETE FROM discovery_log
WHERE agent IS NULL OR agent NOT IN ('overture', 'osm', 'loop_orchestrator');

ALTER TABLE places
    DROP CONSTRAINT places_source_check,
    ADD CONSTRAINT places_source_check CHECK (source IN ('overture', 'osm'));

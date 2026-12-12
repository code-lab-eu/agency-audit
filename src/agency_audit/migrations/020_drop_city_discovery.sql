-- 020_drop_city_discovery.sql — Drop the discovery state of a city
--
-- Discovery claimed one city at a time for a search of Google Maps, and
-- recorded the state of that search in cities.  Discovery now refreshes the
-- places of a whole country from each source (agency_audit.sources), so the
-- columns that 002, 006 and 009 added go: discovery_status with its CHECK
-- constraint and index, discovery_error and discovery_claimed_at.

ALTER TABLE cities
    DROP COLUMN discovery_status,
    DROP COLUMN discovery_error,
    DROP COLUMN discovery_claimed_at;

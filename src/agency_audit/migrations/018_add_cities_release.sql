-- 018_add_cities_release.sql — The Overture release of the cities of a country
--
-- The refresh of a country imports its cities from its release first, when the
-- country has none or they are from an older release
-- (agency_audit.cities.ensure_cities).  countries.cities_release stores the
-- release the cities were imported from; NULL for cities imported before this
-- migration, which the next refresh imports again.

ALTER TABLE countries ADD COLUMN cities_release TEXT;

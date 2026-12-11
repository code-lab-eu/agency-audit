-- 015_overture_cities.sql — Cities are the localities of Overture Maps divisions
--
-- Cities came from the Geonames cities15000 dump, with a centre point only, and
-- their viewport came from the Google Geocoding API, whose terms do not allow
-- keeping it.  A city is now an Overture Maps locality (`agency-audit
-- import-cities`): a division of subtype 'locality' with its area, from
-- OpenStreetMap.
--
-- * division_id: the Overture id of the division (GERS id).
-- * geometry: the area of the locality as WKB, the polygon a place is tested
--   against to get its city (agency_audit.cities, with DuckDB spatial).
-- * bbox_*: the bounding box of the area, in degrees.
-- * population and wikidata: from the division; Overture has no population
--   for most small localities.  The population is that of the Wikidata item
--   of the division where agency_audit.cities.import_cities takes it.
-- * division_class: the Overture class of the division (city, town, village,
--   hamlet); NULL for an administrative area that Overture files as a
--   locality, such as a comarca or a city district.  A place inside two
--   localities goes to one with a class.
--
-- The Geonames cities are deleted, not mapped to localities (AGENTS.md, "Data
-- is disposable"): places and discovery_log rows lose their city, and a place
-- with coordinates gets one again when the cities of its country are imported.

DELETE FROM cities;

ALTER TABLE cities
    DROP COLUMN viewport_low_lat,
    DROP COLUMN viewport_low_lng,
    DROP COLUMN viewport_high_lat,
    DROP COLUMN viewport_high_lng,
    ALTER COLUMN population DROP NOT NULL,
    ADD COLUMN division_id TEXT NOT NULL,
    ADD COLUMN wikidata TEXT,
    ADD COLUMN division_class TEXT,
    ADD COLUMN geometry BYTEA NOT NULL,
    ADD COLUMN bbox_xmin DOUBLE PRECISION NOT NULL,
    ADD COLUMN bbox_ymin DOUBLE PRECISION NOT NULL,
    ADD COLUMN bbox_xmax DOUBLE PRECISION NOT NULL,
    ADD COLUMN bbox_ymax DOUBLE PRECISION NOT NULL,
    ADD CONSTRAINT cities_division_id_key UNIQUE (division_id);

DROP INDEX idx_cities_country_pop;
CREATE INDEX idx_cities_country_pop ON cities (country, population DESC NULLS LAST);

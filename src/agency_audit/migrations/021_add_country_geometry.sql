-- 021_add_country_geometry.sql — The area of a country
--
-- An OpenStreetMap extract of Geofabrik reaches past the border of its
-- country, so the OpenStreetMap refresh keeps the places inside the area of the
-- country only (agency_audit.places.refresh_places).  countries.geometry is
-- that area as WKB, in longitude and latitude: the Overture divisions of
-- subtype country, land and territorial waters, imported with the cities from
-- the same release (agency_audit.cities.import_cities).  The release of the
-- cities is cleared, so that the next Overture refresh of each country, or
-- `agency-audit import-cities`, imports its cities again and its area with
-- them; until then the OpenStreetMap refresh of the country fails.

ALTER TABLE countries ADD COLUMN geometry BYTEA;

UPDATE countries SET cities_release = NULL;

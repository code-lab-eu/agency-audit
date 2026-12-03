-- 016_place_refreshes.sql — Discovery refreshes the places of a country per source
--
-- Discovery is one refresh per country and source (agency_audit.sources): the
-- tick reads the latest release of a source and refreshes an active country
-- whose stored release is older.  A complete refresh deletes the places of its
-- source and country that it did not find (AGENTS.md, "Data is disposable");
-- a place that returns later is a new row.
--
-- * place_refreshes: the release of each source last refreshed in a country,
--   with the refresh time and the number of places it found.
-- * place_refresh_failures: the last failed refresh of a source in a country,
--   with its release, error and time, so that a country whose refresh keeps
--   failing does not hold up the other countries.
-- * places.country: the country a source found the place in, the scope of a
--   refresh.  The places of today take the country of their city.
-- * places.retired_at goes, with its partial indexes and the filters of the
--   website_cities and website_place views: a place no longer found is deleted.
--   The places retired today are deleted.

CREATE TABLE place_refreshes (
    source       TEXT NOT NULL,
    country      TEXT NOT NULL REFERENCES countries(iso) ON DELETE CASCADE,
    release      TEXT NOT NULL,
    places       INTEGER NOT NULL,
    refreshed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (source, country)
);

CREATE TABLE place_refresh_failures (
    source    TEXT NOT NULL,
    country   TEXT NOT NULL REFERENCES countries(iso) ON DELETE CASCADE,
    release   TEXT NOT NULL,
    error     TEXT NOT NULL,
    failed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (source, country)
);

ALTER TABLE places ADD COLUMN country TEXT;

UPDATE places p SET country = c.country
FROM cities c
WHERE c.id = p.city_id;

DELETE FROM places WHERE retired_at IS NOT NULL;

DROP VIEW website_cities;
DROP VIEW website_place;
DROP INDEX idx_places_url_key;
DROP INDEX idx_places_city;

ALTER TABLE places DROP COLUMN retired_at;

CREATE INDEX idx_places_url_key ON places (url_key);
CREATE INDEX idx_places_city ON places (city_id);
CREATE INDEX idx_places_source_country ON places (source, country);

CREATE VIEW website_cities AS
SELECT DISTINCT w.id AS website_id, p.city_id
FROM places p
JOIN websites w ON w.url_key = p.url_key
WHERE p.city_id IS NOT NULL;

CREATE VIEW website_place AS
SELECT DISTINCT ON (w.id)
       w.id AS website_id,
       p.id AS place_id,
       p.source,
       p.source_id,
       p.name,
       p.address,
       p.phone
FROM websites w
JOIN places p ON p.url_key = w.url_key
ORDER BY w.id, p.source = 'osm', p.confidence DESC NULLS LAST, p.last_seen DESC, p.id;

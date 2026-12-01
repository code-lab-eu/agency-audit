-- 013_add_places.sql — Place records keyed by source and source id
--
-- Discovery moves to bulk sources (Overture Maps Places, OpenStreetMap) that
-- each deliver place records with their own ids.  A place belongs to the
-- website whose url_key it carries; websites keeps identity and audit fields.
--
-- * places: one row per (source, source_id), with the source record in raw.
--   retired_at is set when a refresh no longer finds the place.
-- * website_cities: now a view, the cities of the active places of a website.
-- * website_place: the place a website is displayed with — its active place
--   with the highest confidence, OSM records last.
-- * discovery_log.place_id: the place a 'found' row recorded.
--
-- The Google Places pipeline writes places with source 'google' until it is
-- removed.  The rows that exist today become 'google' places too, one per city
-- link of a website (one without a city when it has none), so no website loses
-- its name, phone or cities; their source_id is 'website-{id}[-city-{id}]' and
-- raw keeps the Google place id and discovered_via.

CREATE TABLE places (
    id         SERIAL PRIMARY KEY,
    source     TEXT NOT NULL CHECK (source IN ('overture', 'osm', 'google')),
    source_id  TEXT NOT NULL,
    url        TEXT,
    url_key    TEXT,
    name       TEXT,
    address    TEXT,
    phone      TEXT,
    lat        DOUBLE PRECISION,
    lng        DOUBLE PRECISION,
    confidence DOUBLE PRECISION CHECK (confidence BETWEEN 0 AND 1),
    city_id    INTEGER REFERENCES cities(id) ON DELETE SET NULL,
    raw        JSONB NOT NULL DEFAULT '{}'::jsonb,
    first_seen TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen  TIMESTAMPTZ NOT NULL DEFAULT now(),
    retired_at TIMESTAMPTZ,
    CONSTRAINT places_source_source_id_key UNIQUE (source, source_id)
);

CREATE INDEX idx_places_url_key ON places (url_key) WHERE retired_at IS NULL;
CREATE INDEX idx_places_city ON places (city_id) WHERE retired_at IS NULL;

INSERT INTO places (source, source_id, url, url_key, name, address, phone, city_id, raw,
                    first_seen, last_seen)
SELECT 'google',
       'website-' || w.id || coalesce('-city-' || wc.city_id, ''),
       w.url,
       w.url_key,
       w.label,
       w.address,
       w.phone,
       wc.city_id,
       jsonb_strip_nulls(jsonb_build_object(
           'place_id', w.maps_place_id,
           'discovered_via', wc.discovered_via
       )),
       coalesce(w.created_at, now()),
       now()
FROM websites w
LEFT JOIN website_cities wc ON wc.website_id = w.id
WHERE wc.city_id IS NOT NULL
   OR w.maps_place_id IS NOT NULL
   OR w.address IS NOT NULL
   OR w.phone IS NOT NULL;

ALTER TABLE websites
    DROP COLUMN maps_place_id,
    DROP COLUMN address,
    DROP COLUMN phone;

DROP TABLE website_cities;

CREATE VIEW website_cities AS
SELECT DISTINCT w.id AS website_id, p.city_id
FROM places p
JOIN websites w ON w.url_key = p.url_key
WHERE p.retired_at IS NULL
  AND p.city_id IS NOT NULL;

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
WHERE p.retired_at IS NULL
ORDER BY w.id, p.source = 'osm', p.confidence DESC NULLS LAST, p.last_seen DESC, p.id;

ALTER TABLE discovery_log
    ADD COLUMN place_id INTEGER REFERENCES places(id) ON DELETE SET NULL;

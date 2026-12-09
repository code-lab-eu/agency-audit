-- 017_place_refreshes.sql — Discovery refreshes the places of a country per source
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

-- The Overture release the cities of a country were imported from: the refresh
-- of a country imports its cities first when it has none or they are older
-- (agency_audit.cities.ensure_cities).  NULL for cities imported before.
ALTER TABLE countries ADD COLUMN cities_release TEXT;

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

-- Identity overrides for the domains that the first country refreshes showed
-- are not one agency website (ES and BE, Overture release 2026-11-18.0; the
-- number is that of their places).  A domain the dashboard already lists keeps
-- its rule.
--
-- * Excluded: social networks, messengers and link shorteners that a place
--   gives as its website (youtube.com 71, tiktok.com 25, bit.ly 25, wa.me 20,
--   twitter.com 19, whatsapp.com 11, t.me 11), portals (immoweb.be 13,
--   airbnb.com 12), the Belgian institute of estate agents (biv.be 14), and
--   google.com (25): 14 of its places are agency sites on sites.google.com,
--   which differ by path only and would be one website.
-- * Split by subdomain: hosting platforms missing from the Public Suffix List
--   (wordpress.com 37 places on 35 hosts, negocio.site 24 on 24,
--   blogspot.com.es 14 on 13, weebly.com 11 on 11).
INSERT INTO website_identity_overrides (rule, domain) VALUES
    ('excluded_domains', 'youtube.com'),
    ('excluded_domains', 'tiktok.com'),
    ('excluded_domains', 'twitter.com'),
    ('excluded_domains', 'bit.ly'),
    ('excluded_domains', 'wa.me'),
    ('excluded_domains', 'whatsapp.com'),
    ('excluded_domains', 't.me'),
    ('excluded_domains', 'immoweb.be'),
    ('excluded_domains', 'airbnb.com'),
    ('excluded_domains', 'biv.be'),
    ('excluded_domains', 'google.com'),
    ('split_by_subdomain', 'wordpress.com'),
    ('split_by_subdomain', 'negocio.site'),
    ('split_by_subdomain', 'blogspot.com.es'),
    ('split_by_subdomain', 'weebly.com')
ON CONFLICT (domain) DO NOTHING;

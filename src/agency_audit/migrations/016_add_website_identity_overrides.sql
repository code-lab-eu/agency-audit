-- 016_add_website_identity_overrides.sql — Website identity overrides in a table
--
-- The overrides of website identity (agency_audit.urls.website_key) lived in
-- website_identity.yaml, so every new case was a repository change and a
-- deployment.  They are rows now, edited on the dashboard (/identity); a change
-- rebuilds the websites from the places (agency_audit.places.rebuild_websites).
--
-- * rule: excluded_domains (portals and social networks, never recorded),
--   split_by_subdomain (hosting platforms missing from the Public Suffix List:
--   each subdomain is a separate website) or split_by_country (groups whose
--   country entities share one domain: key = domain|country of the place).
-- * domain: a registrable domain, lowercase, under one rule only: no combination
--   of rules has a meaning of its own.
--
-- The rows below are the content of website_identity.yaml, which goes.

CREATE TABLE website_identity_overrides (
    rule       TEXT NOT NULL
               CHECK (rule IN ('excluded_domains', 'split_by_subdomain', 'split_by_country')),
    domain     TEXT PRIMARY KEY CHECK (domain <> '' AND domain = lower(domain)),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

INSERT INTO website_identity_overrides (rule, domain) VALUES
    ('excluded_domains', 'idealista.com'),
    ('excluded_domains', 'fotocasa.es'),
    ('excluded_domains', 'habitaclia.com'),
    ('excluded_domains', 'facebook.com'),
    ('excluded_domains', 'instagram.com'),
    ('excluded_domains', 'linkedin.com'),
    ('excluded_domains', 'linktr.ee'),
    ('split_by_subdomain', 'webnode.es'),
    ('split_by_subdomain', 'ueniweb.com'),
    ('split_by_country', 'engelvoelkers.com');

-- 022_add_country_slug.sql — The slug of a country in the dashboard URLs
--
-- The page of a country is /countries/{countries.slug}, and the page of one of
-- its cities /countries/{countries.slug}/{cities.slug}.  countries.slug is the
-- slug of the label made by agency_audit.cities.slugify, as the slug of a
-- city: lower case, words joined by "-" (Bosnia and Herzegovina →
-- bosnia-and-herzegovina).  The expression below is that function for an ASCII
-- label, and every label of seed/countries.sql is ASCII.
--
-- On a fresh database the table is empty here; seed/countries.sql inserts the
-- same slugs.

ALTER TABLE countries ADD COLUMN slug TEXT;

UPDATE countries SET slug = trim(
    BOTH '-' FROM regexp_replace(
        regexp_replace(lower(label), '[^\w\s-]', '', 'g'), '[\s_-]+', '-', 'g'
    )
);

ALTER TABLE countries ALTER COLUMN slug SET NOT NULL;
ALTER TABLE countries ADD CONSTRAINT countries_slug_key UNIQUE (slug);

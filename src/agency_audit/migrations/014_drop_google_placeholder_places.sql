-- 014_drop_google_placeholder_places.sql — Drop the Google Maps placeholder places
--
-- Google discovery stored a Google URL for a place without a website
-- (https://maps.google.com/?cid=…, https://www.google.com/maps/place/?q=place_id:…,
-- https://www.google.com/search?q=…).  It no longer does.  These places are not
-- agency websites; their websites go when the websites are rebuilt from the
-- places after the migrations (agency_audit.places.rebuild_websites).

DELETE FROM places
WHERE url ~* '^https?://(www\.|maps\.)?google\.com[/?]';

-- 028_add_website_reviews.sql — Who included a website in Real Estate Radar, and when
--
-- * website_reviews: one row per review of a website by a person signed in on
--   the dashboard.  A review is a row of its own, not a set of columns of
--   websites, so that the earlier reviews of a website stay when later ones
--   (rejections, with their reasons) are added.
--   agency_audit.places.link_phorge_task inserts the review "included" in the
--   transaction that links the website to its Phorge task, only when it linked
--   it: the first reviewer stays.  agency_audit.web.app reads the latest review
--   "included" of a website for its card "Real Estate Radar".
-- * website_reviews.website_id: the website reviewed; its reviews go with it.
--   A website with a Phorge task is never deleted and keeps its id through a
--   rebuild (agency_audit.places.rebuild_websites), so the review of an
--   included website stays as long as its link does (AGENTS.md, "Data is
--   disposable").
-- * website_reviews.outcome: what the reviewer decided; only 'included' for now.
-- * website_reviews.reviewer_phid, reviewer_name: the permanent id of the
--   reviewer in Phorge, and the name the dashboard showed for them at the
--   review (agency_audit.web.auth.User).
-- * website_reviews.reviewed_at: when the review was recorded.
--
-- The websites linked before this migration get no review: nobody recorded
-- who included them, and the dashboard says so.

CREATE TABLE website_reviews (
    id            SERIAL PRIMARY KEY,
    website_id    INTEGER NOT NULL REFERENCES websites(id) ON DELETE CASCADE,
    outcome       TEXT NOT NULL CONSTRAINT website_reviews_outcome_check
                      CHECK (outcome IN ('included')),
    reviewer_phid TEXT NOT NULL,
    reviewer_name TEXT NOT NULL,
    reviewed_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX website_reviews_website_id_idx ON website_reviews (website_id);

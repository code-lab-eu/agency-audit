-- 029_add_website_review_audit.sql — Keep the audit results of the moment of a review
--
-- The next audit overwrites websites.score, audit_data and last_audited_at
-- (agency_audit.loop.audits.store_audit_result), and with them what the
-- reviewer saw.  A review keeps its own copy, so that the reviews can later be
-- compared with the audit results of the same moment, also for websites that
-- were audited again.
--
-- * website_reviews.score, audited_at, audit_data: websites.score,
--   last_audited_at and audit_data at the review.
--   agency_audit.places.link_phorge_task copies them from the website in the
--   statement that inserts the review, and leaves all three NULL when the
--   website has no audit result: websites.score is NOT NULL DEFAULT 0 and
--   audit_data defaults to '{}', so only last_audited_at says whether the
--   website was audited (migration 023).
-- * website_reviews_audit_check: the three are all set or all NULL.  NULL means
--   that the website had no audit result at the review, or that the review is
--   older than these columns and its results are gone.
--
-- The existing reviews whose website has not been audited since
-- (last_audited_at <= reviewed_at) get the current results of their website,
-- which are those of the review.  The other existing reviews stay without
-- results.

ALTER TABLE website_reviews
    ADD COLUMN score      INTEGER,
    ADD COLUMN audited_at TIMESTAMPTZ,
    ADD COLUMN audit_data JSONB;

UPDATE website_reviews r
SET score = w.score, audited_at = w.last_audited_at, audit_data = w.audit_data
FROM websites w
WHERE w.id = r.website_id AND w.last_audited_at <= r.reviewed_at;

ALTER TABLE website_reviews ADD CONSTRAINT website_reviews_audit_check
    CHECK (num_nulls(score, audited_at, audit_data) IN (0, 3));

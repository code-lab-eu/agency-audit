-- 031_add_website_review_rejection.sql — Store why a website was rejected, and by whom
--
-- A reviewer who finds a website unsuitable stores a review 'rejected' with its
-- reasons, so that nobody checks the website again.  agency_audit.reviews
-- writes these columns (reject_website, withdraw_rejection) and names the
-- reasons; agency_audit.places.link_phorge_task refuses a rejected website.
--
-- * website_reviews.outcome: also 'rejected'.  The latest review of a website
--   is the one with the highest id; a website is rejected when its latest
--   review is a rejection that is not withdrawn.  A changed rejection is a new
--   row, and the older row stays as it was.
-- * website_reviews.reasons: the codes of the reasons of a rejection, in the
--   order of agency_audit.reviews.REASON_CODES, each once; empty for an
--   inclusion.
-- * website_reviews.other_reason: the text of the reason 'other'.
-- * website_reviews.note: the optional note of a rejection, such as the kind of
--   business.
-- * website_reviews.withdrawn_at, withdrawn_by_phid, withdrawn_by_name: when a
--   rejection was withdrawn, and the permanent id in Phorge and the name of the
--   person who withdrew it (agency_audit.web.auth.User).  The row stays, so
--   the withdrawn rejection can still be read.
--
-- Constraints:
-- * website_reviews_reasons_check: a review has reasons exactly when it is a
--   rejection, and every reason is one of the codes of
--   agency_audit.reviews.REASON_CODES.
-- * website_reviews_other_reason_check: other_reason is set exactly when the
--   reasons hold 'other', and then holds more than spaces.
-- * website_reviews_note_check: only a rejection has a note, which holds more
--   than spaces.
-- * website_reviews_withdrawn_check: the three withdrawn columns are all set or
--   all NULL, and set only on a rejection.
--
-- The existing reviews are inclusions without reasons, note or withdrawal:
-- they satisfy the constraints as they are.

ALTER TABLE website_reviews
    ADD COLUMN reasons           TEXT[] NOT NULL DEFAULT '{}',
    ADD COLUMN other_reason      TEXT,
    ADD COLUMN note              TEXT,
    ADD COLUMN withdrawn_at      TIMESTAMPTZ,
    ADD COLUMN withdrawn_by_phid TEXT,
    ADD COLUMN withdrawn_by_name TEXT;

ALTER TABLE website_reviews DROP CONSTRAINT website_reviews_outcome_check;
ALTER TABLE website_reviews ADD CONSTRAINT website_reviews_outcome_check
    CHECK (outcome IN ('included', 'rejected'));

ALTER TABLE website_reviews ADD CONSTRAINT website_reviews_reasons_check
    CHECK (
        (outcome = 'rejected') = (cardinality(reasons) > 0)
        AND reasons <@ ARRAY[
            'not_an_agency', 'commercial_only', 'fake',
            'few_properties', 'no_map', 'no_structured_data',
            'low_quality', 'blocks_visits', 'not_working',
            'other'
        ]::TEXT[]
    );

ALTER TABLE website_reviews ADD CONSTRAINT website_reviews_other_reason_check
    CHECK (
        (other_reason IS NOT NULL) = ('other' = ANY (reasons))
        AND (other_reason IS NULL OR other_reason ~ '\S')
    );

ALTER TABLE website_reviews ADD CONSTRAINT website_reviews_note_check
    CHECK (note IS NULL OR (outcome = 'rejected' AND note ~ '\S'));

ALTER TABLE website_reviews ADD CONSTRAINT website_reviews_withdrawn_check
    CHECK (
        num_nulls(withdrawn_at, withdrawn_by_phid, withdrawn_by_name) = 3
        OR (
            num_nulls(withdrawn_at, withdrawn_by_phid, withdrawn_by_name) = 0
            AND outcome = 'rejected'
        )
    );

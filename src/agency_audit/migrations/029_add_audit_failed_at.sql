-- 029_add_audit_failed_at.sql — The time of the last failed audit of a website
--
-- * websites.audit_failed_at: when the last audit of the website failed; NULL
--   when its last audit succeeded or no failure has a known time.  Every writer
--   that sets audit_last_error sets it to now() in the same statement
--   (agency_audit.loop.audits.audit_and_store_website,
--   agency_audit.web.app._run_website_audit,
--   agency_audit.loop.retry.mark_failed_website); every writer that clears
--   audit_last_error clears it (agency_audit.loop.audits.store_audit_result,
--   the move of a website to another key in agency_audit.places).
--   agency_audit.claims.release_stale_claims changes neither, so a claim that
--   ended without a result keeps the time of the audit before it.  The list
--   "Recently audited websites" of the Overview (agency_audit.web.app) dates a
--   website with an audit_last_error by it, any other by last_audited_at.
-- * websites_audit_failed_at_check: a website with the time of a failed audit
--   has the error of that audit; the Overview reads the time only with the
--   error.  The other direction does not hold: the failures recorded before
--   this migration have no known time, and get one with their next audit.
--   The column is new, so no row breaks the rule.

ALTER TABLE websites ADD COLUMN audit_failed_at TIMESTAMPTZ;

ALTER TABLE websites ADD CONSTRAINT websites_audit_failed_at_check
    CHECK (audit_failed_at IS NULL OR audit_last_error IS NOT NULL);

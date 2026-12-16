-- 023_add_last_audited_at_check.sql — The date of the last audit marks a previous result
--
-- A website has a previous result when last_audited_at is set.  The re-audits
-- take an audited website by the age of that date
-- (agency_audit.claims.REAUDIT_DUE), and a failed audit and a stale claim keep
-- a website with a date audited until its third failed audit in a row
-- (agency_audit.loop.audits, agency_audit.claims.release_stale_claims).  So an
-- audited website has a date, and a pending one, which waits for its first
-- audit, has none; the constraint rejects the other states.  The
-- audit_attempts and audit_last_error of an audited website count the failed
-- audits since its last success, which the failure rule
-- (agency_audit.loop.audits), agency_audit.claims.release_stale_claims and
-- the dashboard read.
--
-- Earlier code left three kinds of rows that break the rule of the date: an
-- audited website without a date, a pending website with the date of the URL
-- it had before a rebuild moved it, and a website marked failed after one
-- failed audit, with the date of its last audit.  Each returns to the queue of
-- new audits, without a date and failed attempts.  They are reset, not
-- deleted, so that a website with a Phorge task keeps its link (AGENTS.md,
-- "Data is disposable").  It also left audited websites with the failed
-- attempts and the error of audits before their last success (agency-audit
-- audit --output db and the MCP tool submit_audit did not reset them); these
-- keep their result and lose the failures.

UPDATE websites
SET audit_status = 'pending', last_audited_at = NULL, audit_attempts = 0,
    audit_last_error = NULL
WHERE (audit_status = 'audited' AND last_audited_at IS NULL)
   OR (audit_status = 'pending' AND last_audited_at IS NOT NULL)
   OR (audit_status = 'failed' AND last_audited_at IS NOT NULL AND audit_attempts < 3);

UPDATE websites
SET audit_attempts = 0, audit_last_error = NULL
WHERE audit_status = 'audited' AND (audit_attempts <> 0 OR audit_last_error IS NOT NULL);

ALTER TABLE websites ADD CONSTRAINT websites_last_audited_at_check CHECK (
    (audit_status <> 'audited' OR last_audited_at IS NOT NULL)
    AND (audit_status <> 'pending' OR last_audited_at IS NULL)
);

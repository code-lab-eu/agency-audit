-- 027_add_retry_requested_at.sql — A failed places refresh can be retried at the next tick
--
-- * place_refresh_failures.retry_requested_at: when a person asked on the
--   dashboard (agency_audit.web.app, the "Retry at the next tick" button of a
--   failed refresh) to retry the refresh at the next tick; NULL when nobody
--   asked since the failure.  agency_audit.sources.due_refresh returns a failure
--   with a retry requested before every other due refresh, without waiting
--   RETRY_AFTER.  agency_audit.sources.store_failure sets it to NULL with every
--   new failure, so a retry that fails again waits RETRY_AFTER again;
--   agency_audit.sources.store_refresh deletes the row after a successful
--   refresh.  agency_audit.countries.refreshes reads it for the dashboard.
-- * place_refresh_failures_retry_requested_at_check: a retry is requested
--   after the failure it retries, never before: due_refresh reads the column as
--   a request to retry the failure of the row.  The column is new, so no row
--   breaks the rule.

ALTER TABLE place_refresh_failures ADD COLUMN retry_requested_at TIMESTAMPTZ;

ALTER TABLE place_refresh_failures
    ADD CONSTRAINT place_refresh_failures_retry_requested_at_check
    CHECK (retry_requested_at IS NULL OR retry_requested_at >= failed_at);

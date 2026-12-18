-- 025_set_audit_log_started_at.sql — Set the start of each run in audit_log
--
-- The writers of audit_log (agency_audit.loop.tracking,
-- agency_audit.loop.reaudit) left started_at to its default, now() at the
-- insert, which is the end of the run.  They now write the start, finished_at
-- - duration_seconds, which get_progress (agency_audit.loop.tracking) and
-- get_tick_runs (agency_audit.mcp_server) read as the start of the run.
--
-- audit_log_started_at_check: a row has both finished_at and duration_seconds
-- or neither, and with both, started_at is finished_at - duration_seconds.  A
-- row with neither, which agency_audit.loop.retry writes for an audit that
-- failed, keeps the time of its insert in started_at.
--
-- Existing rows get their start from the same columns.

UPDATE audit_log
SET started_at = finished_at - make_interval(secs => duration_seconds)
WHERE finished_at IS NOT NULL;

ALTER TABLE audit_log ADD CONSTRAINT audit_log_started_at_check CHECK (
    (finished_at IS NULL) = (duration_seconds IS NULL)
    AND (finished_at IS NULL OR started_at = finished_at - make_interval(secs => duration_seconds))
);

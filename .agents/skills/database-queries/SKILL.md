---
name: database-queries
description: >-
  SQL queries of agency-audit that claim or lock rows: write or change a query
  with FOR UPDATE or SKIP LOCKED, a work queue that workers share, or an UPDATE
  or DELETE limited to a number of rows.
---

# Database queries of agency-audit

## Claiming rows

A claim gives each row to one worker: the orchestrator, the MCP server and the
dashboard share the database. The claims of websites are in
`agency_audit.claims`; its module docstring describes them.

Select the rows once, in a `MATERIALIZED` common table expression, and join the
UPDATE to it:

```sql
WITH claim AS MATERIALIZED (
    SELECT w.id FROM websites w
    WHERE w.audit_status = 'pending'
    ORDER BY ...
    LIMIT $1
    FOR UPDATE OF w SKIP LOCKED
)
UPDATE websites w
SET audit_status = 'auditing', audit_claimed_at = now()
FROM claim
WHERE w.id = claim.id
RETURNING w.id, w.url, w.label
```

The form `UPDATE ... WHERE id IN (SELECT ... LIMIT $1 FOR UPDATE SKIP LOCKED)`
claims more rows than its `LIMIT`: on a nested loop plan the subquery runs again
for each row of the table, and `SKIP LOCKED` skips the rows the statement has
already locked, so each run returns the next row. The planner picks that plan by
the table statistics, so the defect shows only on some databases and some CI
runs.

## Testing a claim

- **Limit on any plan:** force the rescan plan with `_plan_rescans_subqueries`
  of `tests/test_claims.py` (planner settings off with `SET LOCAL`), claim 1 of
  3 rows, and assert that 1 row changed. Example:
  `test_claim_takes_no_more_than_its_limit_on_any_plan`.
- **Concurrent claims:** `SKIP LOCKED` against the lock of another transaction
  needs two connections, so the test uses the `fresh_db` fixture, not
  `pool_conn`. Example: `test_claim_skips_rows_locked_by_another_claim`.

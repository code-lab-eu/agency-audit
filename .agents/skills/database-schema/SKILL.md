---
name: database-schema
description: >-
  Database schema of agency-audit: write a migration, add or change a table,
  column or constraint, or change code so that it relies on a rule between the
  columns of one row, such as a status that requires a date. Use also when a
  task gives a status or column a new meaning.
---

# Database schema of agency-audit

The schema is the SQL files in `src/agency_audit/migrations/`, applied in file
name order by `agency_audit.migrations.run_migrations`. The header comment of
the migration that adds a table or column states its meaning.

## Rules between columns

When code reads one column as a statement about another, the schema enforces
that rule with a CHECK constraint. Example: the re-audits read `last_audited_at`
as "the website has a previous result", so migration
`023_add_last_audited_at_check.sql` requires a date of every `audited` website
and forbids one on a `pending` website.

1. State the rule in both directions. "Audited ⇒ dated" alone left pending
   websites with a date, which the code read as audited ones.
2. List every writer of the columns with `grep` over `src/` and `scripts/`. Each
   writer sets the columns together, in one statement.
3. Write the constraint as a boolean predicate named `<table>_<column>_check`:
   `CHECK ((audit_status <> 'audited' OR last_audited_at IS NOT NULL) AND ...)`.
4. Seed the test fixtures in the states the constraint allows. A fixture that
   the constraint rejects is a fixture defect: fix the fixture and keep the
   constraint.

## Writing a migration

- **File name:** the next number and a name that starts with a verb:
  `024_add_...sql`, `drop_`, `reset_`.
- **Transaction:** the runner applies each file in one transaction and records
  it in `schema_migrations`; the file holds no `BEGIN` or `COMMIT`.
- **Header:** `-- 024_name.sql — <purpose in one line>`, then the meaning of
  each new table, column or constraint and the code that reads it, by module
  name.
- **Existing rows:** rows that earlier code left and that break a new rule
  (`git log -G'INSERT INTO <table>' -- src` lists every writer) are reset or
  deleted in the same migration, before the `ADD CONSTRAINT`, as "Data is
  disposable" in `AGENTS.md` prescribes. A reset keeps `phorge_task_id` and
  `phorge_task_phid`.
- **Test:** `tests/test_migration_<number>.py` builds a private database at the
  previous migration, inserts the rows that earlier code left, applies the
  migration, and checks the rows and every state the constraint rejects
  (`asyncpg.exceptions.CheckViolationError`). Copy the fixture `db_at_022` of
  `tests/test_migration_023.py`.

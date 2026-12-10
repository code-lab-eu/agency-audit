# AGENTS.md — Agency Audit

Agency Audit is an internal auditing tool of Real Estate Radar: it discovers
real estate agency websites across 44 European countries, audits them, and ranks
them as scraping candidates, so the team can choose which scraper to implement
next in `code-lab-eu/real_estate_scraper`. It publishes nothing; audit results
stay in its database and dashboard.

Core flow: refresh the places of a country from the discovery sources (Overture
Maps Places; Google Maps until it is removed) → audit each site with 7 checks →
score 0–100 → queue re-audits for stale entries. `agency-audit tick`, the daily
run, refreshes one country per new source release and audits; `agency-audit run`
runs the full loop (discover → audit → QC → reaudit) for one country.

## Every session

- Read and follow the rules in `.agents/rules/`. `self-improvement-loop.md`:
  keep a session note in `docs/notes/`, then promote durable learnings into
  rules, skills and docs when the loop closes.
- When a decision rests on a figure, such as the duration or size of a download,
  measure it when the measurement is cheap, and mark every figure that is an
  estimate.

## Read before the work

- Setup, configuration and the `agency-audit` commands: `README.md`.
- Code in `src/`: `src/AGENTS.md`, the conventions and the data model.
- Tests: `tests/AGENTS.md`, the database fixtures, settings and Overture data.
- Filing or splitting a Phorge task: the skill `plan-phorge-tasks`.

## Data is disposable

Every row in the database can be regenerated: discovery finds the places again,
and audits are temporary by design, re-run on a schedule and made obsolete by
every change of the audit code. When a change makes stored rows obsolete, delete
them in a one-time migration and let discovery and audits rebuild them; the code
keeps no archive, merge or compatibility path for old rows. Google Maps
discovery will not return: remove its data models rather than adapt them.

The one exception is the link between a website and its Phorge scraping task
(`websites.phorge_task_id`, `phorge_task_phid`): it records a person's decision
to scrape that website. Every change keeps it on the same website.

## QA gate

Run `scripts/qa.sh` before every push; it must pass. It runs the checks of CI
(lint, format, types, tests); `scripts/qa.sh --fix` applies the ruff fixes
first. Run a single tool as `uv run --extra dev mypy src/`, never with `uvx`:
its older Python reports false syntax errors on PEP 695 generics.

## Branches, commits and pull requests

- Several agents work in parallel: start every branch from the latest remote
  `master`, before you change any code. Stale branches cause merge conflicts.
- Title a commit with its task number and a capitalised sentence in the
  imperative that ends with a period: `T1452: Refuse a refresh that finds fewer
  than half of the stored places.` A commit without a task has the sentence
  alone. The history before December 2026 has another form.
- Publish with `scripts/open-pr.sh --title "..." --body "..."`: it merges
  `origin/master`, runs `scripts/qa.sh`, pushes, opens the pull request against
  `master` unless the branch has one, and watches CI. Run it again after new
  commits and when the pull request reports conflicts; when its merge reports
  conflicts, resolve them, commit, and run it again.
- The work is complete when its pull request exists and all required CI checks
  pass: work on a branch without a pull request is never reviewed or merged. A
  human reviews and merges the pull request; never merge it yourself.
- Never push to `master`. A trivial change in a session with the developer has
  no branch and no pull request: commit it on `master`; the developer pushes it.
- Never rewrite a pushed commit (rebase, squash, amend) and never force-push
  (`--force`, `--force-with-lease`, `--force-if-includes`): a force-push waits
  for manual approval. Merge `origin/master` to take in `master`; correct a
  pushed commit with a new commit; after a commit on the wrong branch, create
  the right branch from the current HEAD and push that. When only a rewrite
  would help, such as a secret or a large file in a pushed commit, stop and ask
  a human, or abandon the branch and redo the changes on a new one.

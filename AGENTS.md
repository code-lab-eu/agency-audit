# AGENTS.md — Agency Audit

Agency Audit is an internal tool of Real Estate Radar, a search engine for
houses and apartments: it discovers real estate agency websites across 44
European countries, audits them, and ranks them as candidates for inclusion in
Real Estate Radar, so the team can choose which agencies to include next. How an
agency's listings reach the search engine is a technical detail that changes
(today mostly scrapers, tracked as Phorge tasks; later feeds, APIs and MCP
servers, tracked in Forgejo), so the dashboard speaks of agencies in Real Estate
Radar and never of that mechanism. It publishes nothing; audit results stay in
its database and dashboard.

Core flow: refresh the places of a country from the discovery sources (Overture
Maps Places, OpenStreetMap) → audit each site with 8 checks → score 0–100 →
re-audit stale entries. `agency-audit tick`, the tick that a timer starts,
refreshes one country per new source release, audits, and re-audits with the
audits left of its limit per run; `agency-audit run` runs the full loop
(discover → audit → QC → reaudit) for one country.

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
every change of the audit code. When a change makes stored places or websites
obsolete, delete them in a one-time migration and let discovery rebuild them;
check that the schedule reruns them: a source refreshes a country only for a new
release (`due_refresh`), so a cleared column that only a refresh fills stays
empty until then. An audit result made obsolete by a change of the audit code
stays until its re-audit replaces it (`loop/reaudit.py`); no migration resets
it. The code keeps no archive, merge or compatibility path for old rows. Google
Maps discovery is removed and will not return: the Google Maps Platform Terms
allow storing no Places content, so no code may call a Google Maps API.

The one exception is the link between a website and its Phorge scraping task
(`websites.phorge_task_id`, `phorge_task_phid`), with every review of the
website (`website_reviews`), an inclusion, a rejection or a withdrawn one: they
record a person's decision about that website, and who made it when. A website
with a task or a review is never deleted. Every change keeps them on the same
website.

## QA gate

Run `scripts/qa.sh` before every push; it must pass. It runs the checks of CI
(lint, format, types, the pre-commit hooks, tests); `scripts/qa.sh --fix`
applies the ruff fixes first. Run a single tool as
`uv run --extra dev mypy src/`, never with `uvx`: its older Python reports false
syntax errors on PEP 695 generics.

## Branches, commits and pull requests

- `master` is always ready for production: merge a change only when production
  can run it.
- Several agents work in parallel: start every branch from the latest remote
  `master`, before you change any code. Stale branches cause merge conflicts.
- Title a commit with its task number and a capitalised sentence in the
  imperative that ends with a period:
  `T1452: Refuse a refresh that finds fewer than half of the stored places.` A
  commit without a task has the sentence alone. The history before December 2026
  has another form.
- Publish with `scripts/open-pr.sh --title "..." --body "..."`: it merges
  `origin/master`, runs `scripts/qa.sh`, pushes, opens the pull request against
  `master` unless the branch has one, and watches CI. Run it again, without
  `--title` and `--body` unless they change, after new commits and when the pull
  request reports conflicts; when its merge reports conflicts, resolve them,
  commit, and run it again.
- The work is complete when its pull request exists and all required CI checks
  pass: work on a branch without a pull request is never reviewed or merged. A
  human reviews and merges the pull request; never merge it yourself.
- Never push to `master`: it is protected. A trivial change in a session with
  the developer, such as a fix to a rule or a skill, needs no Phorge task, but
  still a branch and a pull request, opened in the same session.

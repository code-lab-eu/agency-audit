# AGENTS.md — Agency Audit

Instructions for AI coding agents and human contributors working on this
codebase. Read this before writing any code.

## Agent rules

Working practices that apply to every session live in `.agents/rules/`. Read and
follow them:

- [Self-improvement loop](.agents/rules/self-improvement-loop.md) — apply every
  session: keep a session note in `docs/notes/`, then promote durable learnings
  into rules, skills, and docs when the loop closes.

When a decision rests on a figure, such as the duration or size of a download,
measure it when the measurement is cheap, and mark every figure that is an
estimate.

## Project overview

**Real Estate Radar — Website Discovery & Audit System.** An internal auditing
tool: it discovers real estate agency websites across 44 European countries,
audits them, and ranks them as scraping candidates, so the team can choose which
scraper to implement next in `code-lab-eu/real_estate_scraper`. It publishes
nothing; audit results stay in its database and dashboard.

Core flow: refresh the places of a country from the discovery sources
(Overture Maps Places, OpenStreetMap; Google Maps until it is removed) → audit each site with
7 checks → score 0–100 → queue re-audits for stale entries.  The daily run
(`agency-audit tick`) refreshes one country per new source release and audits;
the full loop (`discover → audit → QC → reaudit`) runs country-by-country
through the orchestrator.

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

## Branch and PR discipline (non-negotiable)

- ALWAYS create a feature branch off master before touching any code:
  `git checkout master && git pull && git checkout -b bug/<slug>` or
  `feature/<slug>`.
- NEVER push directly to master. Not for small fixes, not for typos, not ever.
- When your work is complete, push your branch and open a pull request against
  master. Do NOT merge the PR yourself — the gate runs, a human reviews.
- A task is NOT complete until the corresponding pull request has been created
  and all required CI checks pass. Work committed to a branch with no PR is
  lost work — it will never be reviewed or merged.
- Exception: in a session with the developer, a trivial change gets no branch
  and no pull request: commit it on `master`; the developer pushes it.
- Open the PR with `scripts/open-pr.sh --title "..." --body "..."`: it merges
  `origin/master`, runs `scripts/qa.sh`, pushes, runs `gh pr create` and waits
  for the CI checks.

## Prerequisites

- Python **3.14+**
- [uv](https://docs.astral.sh/uv/) for package management (no pip required)
- **PostgreSQL 16+** with the `agency_audit` database
- Docker (optional — `docker compose up -d` spins up a disposable PG instance)

## Setup

```bash
git clone git@github.com:code-lab-eu/agency-audit.git
cd agency-audit

# Install dependencies (creates .venv automatically)
uv sync --extra dev

# PostgreSQL — pick one:
#   A) Docker (quickest)
docker compose up -d
#   B) Local Postgres — copy the example env file and fill in credentials
cp .env.example .env

# Initialise the database
uv run agency-audit db-init

# Seed 44 European countries
uv run agency-audit seed-countries

# Import the cities of the active countries: Overture Maps localities, from S3
uv run agency-audit import-cities

# Verify everything is wired up
uv run agency-audit stats
```

Environment variables (all prefixed `AGENCY_AUDIT_`; see
`src/agency_audit/config.py`):

| Variable                       | Default         |
|--------------------------------|-----------------|
| `AGENCY_AUDIT_PG_HOST`         | `localhost`     |
| `AGENCY_AUDIT_PG_PORT`         | `5432`          |
| `AGENCY_AUDIT_PG_USER`         | `agency_audit`  |
| `AGENCY_AUDIT_PG_PASSWORD`     | *(empty)*       |
| `AGENCY_AUDIT_PG_DATABASE`     | `agency_audit`  |
| `AGENCY_AUDIT_CITY_MIN_POPULATION` | `25000`   |

## Common commands

```bash
# Full QA gate — run this before every push (lint + format check + mypy + tests).
# Single source of truth for "is my branch ready"; mirrors the CI quality gates.
scripts/qa.sh

# Same, but auto-fix lint + formatting first, then re-check
scripts/qa.sh --fix

# Run the test suite against PostgreSQL: the server of AGENCY_AUDIT_PG_HOST when
# that variable is exported (.env does not count), else a testcontainers
# container when a Docker socket exists, else the local server of .env
uv run --extra dev pytest

# Run with coverage
uv run --extra dev pytest --cov=src/agency_audit --cov-report=term

# Individual gates (all run via `uv run --extra dev` so they use the project's
# Python 3.14 interpreter — do NOT run mypy via `uvx`, which defaults to an
# older Python that cannot parse PEP 695 generics and reports false syntax errors).
uv run --extra dev ruff check src/ tests/          # Lint
uv run --extra dev ruff format --check src/ tests/ # Format check (enforce double-quotes)
uv run --extra dev mypy src/                       # Type check

# Apply auto-fixes before committing
uv run --extra dev ruff check --fix src/ tests/
uv run --extra dev ruff format src/ tests/

# Start the web dashboard (FastAPI + HTMX, binds 127.0.0.1:8000 by default)
uv run agency-audit serve

# Audit a single URL with the full 7-module pipeline
uv run agency-audit audit --url "https://example-agency.com"

# Batch audit (comma-separated URLs, concurrent)
uv run agency-audit batch-audit --urls "https://a.bg,https://b.bg" --concurrency 3

# Run the full operational loop for one country
uv run agency-audit run --country BG

# Daily bounded run: refresh the places of one active country when a source has a
# newer release, then audit up to AGENCY_AUDIT_DAILY_AUDIT_LIMIT websites
uv run agency-audit tick

# Discovery only (Google Maps API + browser fallback)
uv run agency-audit discover --country BG --max-cities 5

# Start the MCP server (agent-DB bridge)
uv run agency-audit-mcp
```

## Project layout

```
agency-audit/
  src/agency_audit/
    __init__.py               # version 0.1.0
    cities.py                 # Cities: Overture locality import (DuckDB over S3), city of a place by point-in-polygon
    claims.py                 # Atomic row claims (SKIP LOCKED) and stale-claim release
    cli.py                    # Typer CLI — all commands (db, seed, audit, discover, run, serve, stats)
    config.py                 # pydantic-settings (AGENCY_AUDIT_* env vars)
    db.py                     # asyncpg pool (get_pool / close_pool)
    discovery.py              # Google Maps Places discovery pipeline
    mcp_server.py             # FastMCP tools (get_next_city, submit_audit, …)
    osm.py                    # OpenStreetMap: Geofabrik index and extract download, agencies read with pyosmium
    phorge.py                 # Conduit client; Phorge scraping task title and description
    places.py                 # Place records keyed by (source, source_id); record_place, refresh_places, log_found, rebuild_websites, identity override edits
    sources.py                # Discovery sources (protocol, SOURCES registry, Overture via DuckDB, OSM), release per country
    urls.py                   # Website identity: website_key (registrable domain), website_url (home page to fetch), IdentityRules
    audit/                    # Website audit logic (7 modules)
      __init__.py             # Public API: audit_website, audit_websites, AuditData, compute_score
      scoring_config.yaml     # Weights for the 0-100 audit score (canonical copy)
      models.py               # Dataclasses: RobotsResult, AuditData, TechStackResult, …
      robots.py               # robots.txt fetch & parse
      anti_scraping.py        # Cloudflare/reCAPTCHA/JS-only detection
      api_detection.py        # GraphQL/REST/JSON-LD detection
      property_count.py       # Listing count estimation (listing page, sitemap, API)
      listing_quality.py      # Structured data, images, prices, locations
      tech_stack.py           # Framework/CDN/hosting identification
      scoring.py              # Configurable scoring formula
      auditor.py              # Main orchestrator combining all checks
      playwright_fetch.py     # On-demand JS rendering for SPAs
    loop/                     # Operational loop (discover → audit → QC → reaudit)
      __init__.py             # Public API: run_country, run_qc_checks, schedule_reaudits, …
      orchestrator.py         # Country-by-country loop executor
      qc.py                   # Duplicate detection, suspicious score flagging
      reaudit.py              # Re-audit scheduling (stale >30 days)
      tick.py                 # Daily bounded run (`agency-audit tick`): refresh one country, audit
      retry.py                # Exponential backoff retry (3 attempts)
      tracking.py             # Progress tracking via discovery_log / audit_log
    migrations/               # SQL migrations, applied in file name order (001_init … 018_add_cities_release)
    seed/                     # Seed data (countries.sql)
    web/                      # FastAPI + HTMX + Jinja2 dashboard
      app.py                  # FastAPI app, routes, template filters
      templates/              # Jinja2 templates (overview, countries, discovery, …)
  tests/
    test_basics.py            # Sanity checks (imports, version)
    test_audit.py             # Unit tests for audit modules
    test_loop.py              # Unit tests for loop (QC, retry, tracking, orchestrator)
    test_mcp_server.py        # MCP server integration tests (needs live DB)
    test_audit_coverage.py    # Comprehensive audit coverage tests
    integration/test_pipeline.py  # End-to-end pipeline tests
  scripts/
    qa.sh                     # Full local QA gate (lint + format + mypy + tests); run before every push
    open-pr.sh                # Merge origin/master, QA gate, push, open the PR, watch CI
  pyproject.toml              # Project metadata, deps, ruff, pytest, mypy config
  docker-compose.yml          # Local PostgreSQL 16
  quadlet/                    # Podman Quadlet units (see README)
  systemd/                    # systemd timer of the daily run (see README)
  .github/workflows/agency-audit-ci.yml  # CI: lint, format check, mypy
```

## Code style & conventions

- **Line length:** 100 characters (`pyproject.toml` → `tool.ruff.line-length`)
- **Quote style:** double quotes (enforced by ruff format)
- **Lint rules:** `E, F, I, UP, B, SIM` (pyflakes, import sorting, pyupgrade,
  flake8-bugbear, code simplification)
- **Imports:** `from __future__ import annotations` at the top of every
  type-annotated module (targets Python ≥3.14)
  Import order: stdlib → third-party → local (enforced by `I` rule)
- **Types:** Pydantic `BaseSettings` for config, dataclasses for audit result
  models, type hints on all public functions
- **Async:** All database operations and HTTP calls are `async`. The connection
  pool lives at module level in `db.py` (`get_pool()` / `close_pool()`)
- **CLI:** Typer app with Rich tables and `asyncio.run()` wrappers for async
  commands
- **Error handling:** Retry with exponential backoff (`loop/retry.py`), explicit
  `finally: await close_pool()` blocks, logger (not print) in library code

## Testing

- **Test runner:** pytest with `asyncio_mode = "auto"` (no `@pytest.mark.asyncio`)
- **Database:** use the real database, never a mock: `db_conn` (rollback
  isolation) or `fresh_db` (a private database for code that opens its own
  pool through `get_pool()`, such as the web app), both in `tests/conftest.py`.
  `scripts/check_test_db_mocks.py` rejects database mocks
- **Settings and `.env`:** `Settings()` reads `.env` from the working
  directory, so a test that checks values from `Settings()` sees the
  developer's own `.env`. Use the `cd_tmp_path` fixture (`tests/conftest.py`),
  which runs the test from an empty temporary directory, as the test suite of
  pydantic-settings does. The module-level `settings` has already read `.env`
  at import, so a test whose outcome depends on one of its values, such as
  `google_maps_api_key`, sets that value with `monkeypatch.setattr(settings, ...)`
- **Overture in tests:** a test never reads S3. A test that runs the tick sets
  `settings.discovery_sources`, to `[]` or to a source on a local release
  (`tests/overture_helpers.py`): with the default, the tick reads the STAC
  catalog and downloads a whole country. A local release that a refresh reads
  has the divisions theme too (`write_localities_release`), for the import of
  the cities
- **OpenStreetMap in tests:** a test never downloads from Geofabrik. It writes
  an extract with `tests.osm_helpers.write_extract` and serves it to
  `OsmSource(client)` with an `httpx.MockTransport` of `tests.osm_helpers.geofabrik`
- **Test structure:** Module-level test files mirror source layout
  (`test_audit.py` → `src/agency_audit/audit/`, `test_loop.py` →
  `src/agency_audit/loop/`)
- **Before pushing:** run `scripts/qa.sh` — it must exit green. This runs all
  CI quality gates (ruff lint, ruff format check, mypy) plus the test suite in
  one shot, so a green run here means CI should pass too

## Contribution workflow

Work is tracked as Phorge tasks in the agency-audit project, with the repository
field `code-lab-eu/agency-audit`. Set the task's priority (High, Normal or Low);
the description has no priority line. When a task is split, make the parts
subtasks of the parent, start each part with "Part of T<parent>", and list each
dependency under a "**Blocked by**" heading.

Multiple agents work in parallel, so every branch must start from — and stay
current with — the latest remote `master`. Stale branches are the main source of
merge conflicts.

1. Fetch first, then branch off the **latest remote** `master`:
   `git fetch origin && git checkout -b feat/<slug> origin/master`
   (use `fix/<slug>` for fixes). In a worktree:
   `git fetch origin && git worktree add -b feat/<slug> <path> origin/master`.
2. Make changes, write tests, run the full QA gate (`scripts/qa.sh`)
3. Title a commit with its task number and a capitalised sentence in the
   imperative that ends with a period: `T1452: Refuse a refresh that finds fewer
   than half of the stored places.` A commit without a task has the sentence
   alone. The history before December 2026 has another form; write new commits
   in this one.
4. Publish with `scripts/open-pr.sh`: it merges the latest `origin/master`, since
   `master` may have moved while you worked, re-runs `scripts/qa.sh`, pushes, opens
   the PR against `master` and watches CI. A human reviews before merge. When the
   merge reports conflicts, resolve them, commit, and re-run the script.
5. **If the PR reports conflicts with `master`**, or you add commits, re-run
   `scripts/open-pr.sh`: it merges, pushes and watches CI again without creating a
   second PR. Do NOT rebase and force-push.
6. Never push directly to `master`

## Force-push avoidance

**Never rebase, squash, amend, or otherwise rewrite pushed commits on a
shared branch.** Force-pushes (`git push --force`, `git push --force-with-lease`,
`git push --force-if-includes`) require manual approval on this repository and
block progress until a human reviews and grants permission.

Use these alternatives instead:

- **Merge conflicts:** Pull the latest `master` and merge it into your branch
  (`git fetch origin && git merge origin/master`). Resolve conflicts, re-run
  the full test suite, and push normally with `git push origin <branch-name>`.
- **Fixing a mistake in the latest commit:** Make a new commit rather than
  amending the pushed one. Use `git commit --fixup <sha>` and squash during
  merge at PR time.
- **Accidentally committed to the wrong branch:** Create a new branch from the
  current HEAD (`git checkout -b <correct-branch>`), then push the new branch.
  The old branch will be cleaned up at PR merge.

If you inadvertently create a situation that would require force-push (e.g. a
sensitive key in a pushed commit, a large file that should not be in the repo),
do not proceed — seek human help or abandon the current branch and recreate
the changes on a fresh branch without rewriting history on the shared one.

## Additional context

- **Scoring:** Weights live in `src/agency_audit/audit/scoring_config.yaml`
  (loaded at runtime). The file ships inside the wheel. A repo-root copy is
  also checked for convenience during development.
  Adjust weights there — no code changes needed for tuning
- **Places:** Discovery stores place records in `places`, one row per
  `(source, source_id)` (`overture`, `osm`, and `google` until Google discovery
  is removed), with the source record in `raw`. A place belongs to the website
  with its `url_key`; `websites` holds identity and audit fields.  The key is
  the registrable domain of the place URL by the Public Suffix List
  (`agency_audit.urls.website_key`), so the branch pages and subdomains of a
  chain are one website while each place keeps its branch URL.  The website URL
  is the home page of a place host (`agency_audit.urls.website_url`), on the
  registrable domain itself when a place is there rather than on a branch
  subdomain; a `split_by_country` domain keeps the path.  Overrides are
  rows of the table `website_identity_overrides` (`rule`, `domain`, one rule
  per domain), edited on
  the dashboard page `/identity`: `excluded_domains` (portals and social
  networks, never recorded), `split_by_subdomain` (hosting platforms missing
  from the PSL) and `split_by_country` (key `domain|CC` by the country of the
  place's city); a new case needs no deployment.  The functions of
  `agency_audit.urls` that depend on them take an `IdentityRules`
  (`load_identity_rules(conn)`).  Websites are derived from places:
  `agency_audit.places.rebuild_websites` recomputes the place keys by the
  stored overrides and the installed PSL snapshot, deletes the websites whose
  key no place has and creates the missing ones; a website with a Phorge task
  is never deleted: it keeps its row and takes the new key of its places, or
  keeps its old key when another website with a task holds the new one or no
  place is left.  A change of the overrides (`add_identity_override`, which
  stores an eTLD+1 only, and `remove_identity_override`) runs it in the same
  transaction, unless the change is a no-op, and `db-init` and `serve` run it
  after the migrations, for a `tldextract` upgrade.  Excluding the domain of a
  website with a Phorge task is refused (`ScraperPlannedError`): it would
  delete the places that keep the website in its lists.  Link a Phorge task with
  `agency_audit.places.link_phorge_task`, which takes the overrides lock so that
  a rebuild cannot delete the website meanwhile.  The cities of
  a website are the cities of its places (view `website_cities`); its
  display name, phone and address come from its place with the highest
  `confidence`, OSM records last (view `website_place`). Write places with
  `agency_audit.places.record_place`; `website_cities` is a view
- **Discovery sources:** A source (`agency_audit.sources`) has a `name`, its
  `latest_release()` and `refresh(conn, country, release)`; `SOURCES` holds
  them by name and `AGENCY_AUDIT_DISCOVERY_SOURCES` names those the tick runs.
  A refresh writes every place of a country at once with
  `agency_audit.places.refresh_places`: upsert on `(source, source_id)`, city
  by point-in-polygon, then the places of that source and country it did not
  find are deleted (a place that returns is a new row) and the websites are
  rebuilt.  A website with a Phorge task stays in the country and city lists
  where it was found: the refresh keeps its last place in a city, or in the
  country when the place has no city, until the website has another place
  there; a kept place has a `last_seen` older than
  `place_refreshes.refreshed_at` of its source and country, which the website
  page shows as no longer found, so a source stores its refresh in the
  transaction of `refresh_places`.  A failed refresh changes nothing, and a
  refresh fails when it finds fewer places than
  `AGENCY_AUDIT_REFRESH_MIN_FOUND_RATIO` (half) of those the source has in the
  country.  `place_refreshes` stores the
  release and refresh time per source and country; of the active countries
  whose release of a source is older than its latest, the tick refreshes the
  one refreshed the longest ago, over all sources, a country never refreshed
  first and `discovery_rank` between equals (`due_refresh`).  A failed
  refresh goes to `place_refresh_failures`: `due_refresh` skips that country
  for `RETRY_AFTER`, then takes it after the countries that did not fail.  The
  dashboard shows both tables per country (`_refreshes` in `web/app.py`), on
  `/countries` and on the page of the country.  The
  Overture refresh imports the cities of its country from its release first
  (`cities.ensure_cities`), when the country has none or
  `countries.cities_release` is older; it fails for a country the release has
  no city of: without their bounding box it would read the whole global release.
  The OpenStreetMap refresh (`OsmSource`, `agency_audit.osm`) downloads the
  Geofabrik extract of its country (`extract_url`, by the ISO code in the
  Geofabrik index; Kosovo by `GEOFABRIK_IDS`; San Marino has none) to
  `AGENCY_AUDIT_OSM_DOWNLOAD_DIR`, reads it with pyosmium in passes (tagged
  objects, member ways of relations, then the nodes of ways: no location index
  of every node) and deletes it.  Its release is the month (`YYYY-MM`), so the
  tick refreshes an active country once a month.  It reads only a country
  with cities, which the Overture refresh imports.  An extract reaches past
  the border, so `refresh_places(..., in_country=...)` leaves out a place that
  no city of the country contains, unless its `addr:country` names the country
  and a city is within 20 km (`cities.locate(..., nearest=...)`); the nearest
  city alone would keep the agencies of a neighbouring country near the border
- **Cities:** A city is an Overture Maps locality with its area
  (`agency_audit.cities`, `agency-audit import-cities`): `cities.geometry` is
  the polygon as WKB, `bbox_*` its bounding box, `division_id` the Overture id;
  `population` is NULL for most small localities, so order by it with
  `NULLS LAST`.  A place gets its city by point-in-polygon in DuckDB `spatial`
  (`cities.locate`); PostgreSQL has no PostGIS.  A place that no city area
  contains, such as an agency on a pier, gets the nearest city within 20 km
  (`NEAREST_WITHIN`).  Every locality is
  imported; `AGENCY_AUDIT_CITY_MIN_POPULATION` orders the audits, selects
  the cities of the dashboard list and limits Google discovery
  (`claim_next_city`); every query of pending discovery work (queue, pending
  counts, `list-pending`) uses the same floor.  Tests insert cities with
  `tests.db_helpers.insert_city`
- **MCP server:** Exposes 5 tools (`get_next_city`, `report_website`,
  `get_unaudited_website`, `submit_audit`, `get_stats`) for agent-driven
  operation.  Run with `uv run agency-audit-mcp`
- **Discovery fallback:** If `AGENCY_AUDIT_GOOGLE_MAPS_API_KEY` (or
  `GOOGLE_MAPS_API_KEY`) is not set, discovery falls back to browser-based
  Google Maps scraping via Playwright
- **Remediation reports:** Use the prompt at `prompts/remediation-backlog.md`
  to convert an audit report JSON into a Kanban remediation backlog

# Agency Audit

> Real Estate Radar — Website Discovery & Audit System.

Agency Audit is an internal auditing tool of
[Real Estate Radar](https://www.realestateradar.eu/). It discovers real estate
agency websites across 44 European countries, audits them, and ranks them as
scraping candidates, so the team can choose which scraper to implement next in
[real_estate_scraper](https://github.com/code-lab-eu/real_estate_scraper). It
publishes nothing: the audit results stay in its database and its dashboard.

## Overview

The system runs as a single operational pipeline, one country at a time:

1. **Discover** — refresh the places of real estate agencies, with their
   websites, from bulk open datasets ([Overture Maps](https://overturemaps.org/)
   Places and the [OpenStreetMap](https://www.openstreetmap.org/) country
   extracts of [Geofabrik](https://download.geofabrik.de/)), one country at a
   time.
2. **Audit** — run each website through a 7-module audit pipeline and score it.
3. **QC** — flag low-confidence results for review.
4. **Re-audit** — audit again the websites whose last audit is older than
   `AGENCY_AUDIT_REAUDIT_DAYS`, so that scores stay current.

Results are stored in PostgreSQL and browsable through a built-in FastAPI + HTMX
dashboard.

## Quick Start

The project runs as a Docker Compose stack: a PostgreSQL database and the
agency-audit application serving the dashboard.

### Prerequisites

- [Docker](https://docs.docker.com/get-docker/) with the Compose plugin

### Run

1. Configure your environment:

   ```bash
   cp .env.example .env
   ```

   Edit `.env` to set any values you want to override. See
   [Configuration](#configuration) for the full list.

2. Build the images and start the stack:

   ```bash
   docker compose up -d --build
   ```

   The dashboard is available at <http://localhost:8000>. It applies the
   database migrations when it starts. To sign in to it, follow
   [Web dashboard](#web-dashboard).

3. Load the reference data:

   ```bash
   docker compose exec app agency-audit seed-countries
   docker compose exec app agency-audit import-cities
   ```

   `import-cities` reads the [cities](#cities) and the areas of the active
   countries from Overture Maps; the tick imports them for a country that is
   activated later.

4. Verify everything is running:

   ```bash
   curl http://localhost:8000/health
   docker compose exec app agency-audit stats
   ```

### Podman Quadlet

**Prerequisites:** Linux with systemd and Podman 6.1 or newer.

The unit files are in `quadlet/`: the image build, the application, the tick,
the PostgreSQL container with its volume, and their network. The timer of the
tick is in `systemd/`, because Quadlet does not generate timers. Only the
dashboard is published, on `127.0.0.1:8000`; the database is not reachable from
the host.

1. Create the database password, the Conduit API token of the Phorge bot
   account, the secret of the OAuth application "Agency Audit" in Phorge and the
   key that signs the session cookies as podman secrets. The application
   container does not start without them:

   ```bash
   openssl rand -hex 32 | podman secret create agency-audit-db-password -
   read -rs KEY && printf %s "$KEY" | podman secret create agency-audit-phorge-api-token -
   read -rs KEY && printf %s "$KEY" | podman secret create agency-audit-phorge-oauth-client-secret -
   openssl rand -hex 32 | podman secret create agency-audit-session-secret -
   ```

   The client id of the OAuth application is not secret: set it, and the base
   URL whose `/auth/callback` is the redirect URI of the application, in
   `~/.config/containers/systemd/agency-audit.container.d/sign-in.conf`:

   ```ini
   [Container]
   Environment=AGENCY_AUDIT_PHORGE_OAUTH_CLIENT_ID=PHID-OASC-...
   Environment=AGENCY_AUDIT_BASE_URL=http://agencyaudit.lan
   ```

2. Link the unit directory into the Podman configuration of your user, load the
   units and start the stack. The first start builds the image:

   ```bash
   mkdir -p ~/.config/containers/systemd
   ln -s "$PWD/quadlet" ~/.config/containers/systemd/agency-audit
   systemctl --user daemon-reload
   systemctl --user start agency-audit
   ```

   Quadlet follows the link and resolves the build context `..` of
   `agency-audit.build` against the repository. `podman quadlet install` copies
   the units without the repository, so do not use it here.

3. Load the reference data:

   ```bash
   podman exec agency-audit agency-audit seed-countries
   podman exec agency-audit agency-audit import-cities
   ```

4. Schedule the [tick](#tick). Quadlet generates `agency-audit-tick.service`
   from `quadlet/agency-audit-tick.container`; the timer
   `systemd/agency-audit-tick.timer` starts it every hour, within 150 seconds
   after the hour, and at the next start of your user instance after a missed
   run. `systemctl enable` with a full path links the timer into
   `~/.config/systemd/user/` and enables it:

   ```bash
   systemctl --user daemon-reload
   systemctl --user enable --now "$PWD/systemd/agency-audit-tick.timer"
   ```

   Start a run by hand, and read the log of the runs:

   ```bash
   systemctl --user start agency-audit-tick
   journalctl --user -u agency-audit-tick
   ```

   `systemctl --user list-timers agency-audit-tick` shows the next run.

The stack starts at boot when systemd starts your user instance at boot:
`loginctl enable-linger "$USER"`.

To publish the dashboard on another address or port, create
`~/.config/containers/systemd/agency-audit.container.d/settings.conf` and run
`systemctl --user daemon-reload`. The empty `PublishPort=` removes the default:

```ini
[Container]
PublishPort=
PublishPort=127.0.0.1:8123:8000
```

After a change to the units, check them with a dry run of the Quadlet generator,
which prints the systemd units without installing them. The path of the
generator differs between distributions:

```bash
QUADLET_UNIT_DIRS="$PWD/quadlet" /usr/lib/systemd/system-generators/podman-system-generator --user --dryrun
```

## Configuration

All configuration is read from environment variables prefixed with
`AGENCY_AUDIT_`. Copy `.env.example` to `.env` and fill in your values:

| Variable | Default | Description |
|---|---|---|
| `AGENCY_AUDIT_PG_HOST` | `localhost` | PostgreSQL host |
| `AGENCY_AUDIT_PG_PORT` | `5432` | PostgreSQL port |
| `AGENCY_AUDIT_PG_USER` | `agency_audit` | PostgreSQL user |
| `AGENCY_AUDIT_PG_PASSWORD` | *(empty)* | PostgreSQL password |
| `AGENCY_AUDIT_PG_DATABASE` | `agency_audit` | PostgreSQL database |
| `AGENCY_AUDIT_CITY_MIN_POPULATION` | `25000` | Cities of at least this population are audited first and listed on the dashboard |
| `AGENCY_AUDIT_OVERTURE_RELEASE` | *(empty)* | Overture release that `import-cities` reads; empty for the latest |
| `AGENCY_AUDIT_DISCOVERY_SOURCES` | `["overture", "osm"]` | Sources whose places `tick`, `discover`, `run` and `run-all` refresh per country, in order (JSON list) |
| `AGENCY_AUDIT_OSM_DOWNLOAD_DIR` | *(empty)* | Directory of the Geofabrik extract that the OpenStreetMap refresh downloads (Germany: 4.9 GB), deleted after the import; empty for the system temporary directory (`TMPDIR`) |
| `AGENCY_AUDIT_REFRESH_MIN_FOUND_RATIO` | `0.5` | A refresh that finds fewer places than this share of those the source has in the country fails and changes nothing; `0` turns the check off |
| `AGENCY_AUDIT_DUCKDB_MEMORY_LIMIT` | `4GB` | Memory limit of DuckDB, which reads Overture and gives the places their city; raise it when the refresh of a large country fails with an out-of-memory error |
| `AGENCY_AUDIT_DUCKDB_THREADS` | `4` | Threads of DuckDB; more threads need more memory |
| `AGENCY_AUDIT_REAUDIT_DAYS` | `180` | Age in days of the last audit of a website after which `tick`, `run`, `run-all` and `reaudit` audit it again |
| `AGENCY_AUDIT_BASE_URL` | `http://agencyaudit.lan` | Address of the dashboard, for the links to it in Phorge tasks; with `/auth/callback`, the redirect URI of the sign-in with Phorge |
| `AGENCY_AUDIT_PHORGE_OAUTH_CLIENT_ID` | *(empty)* | Client id of the OAuth application in Phorge for the sign-in; empty: nobody can sign in |
| `AGENCY_AUDIT_PHORGE_OAUTH_CLIENT_SECRET` | *(empty)* | Secret of that OAuth application |
| `AGENCY_AUDIT_SESSION_SECRET` | *(empty)* | Key that signs the session cookies; empty: a random key made at the start, so that every session ends at a restart |

The Docker Compose stack sets the database variables automatically, and passes
the sign-in variables of `.env` to the dashboard, with `AGENCY_AUDIT_BASE_URL`
`http://localhost:8000` by default.

## Usage

Run any command inside the running stack by prefixing it with
`docker compose exec app`. The examples below show the bare commands.

### Cities

The cities of a country are its [Overture Maps](https://overturemaps.org/)
localities: the divisions of subtype `locality` that have an area, with their
population and Wikidata id, all from OpenStreetMap. `import-cities` reads them
with DuckDB from the Overture release on S3, without credentials, and replaces
the cities of each country with them; a city whose locality is gone is deleted.
It stores the area of the country too, its divisions of subtype `country` (land
and territorial waters), read in the same pass: the OpenStreetMap refresh keeps
the places inside it. A locality without a population, such as Roeselare, takes
the population of its Wikidata item from the
[Wikidata Query Service](https://query.wikidata.org/), and a town or city takes
it when it is larger, as Beveren's municipality is than the town centre
OpenStreetMap counts. A locality without a class, an administrative area such as
a Spanish comarca, never does. When that read fails, the import goes on and logs
a warning.

```bash
# The active countries, from the latest Overture release
agency-audit import-cities

# Some countries, from one release
agency-audit import-cities --countries ES,BG --release 2026-11-18.0
```

Every locality is imported, whatever its population (Spain: 8,653 localities, 57
s to read on release 2026-11-18.0). The cities of at least
`AGENCY_AUDIT_CITY_MIN_POPULATION` (25,000) inhabitants are audited first and
make the city list of a country on the dashboard.

A place gets its city by its coordinates: the locality whose polygon contains
it, tested with DuckDB `spatial`. Overture files some administrative areas as
localities too, without a class, such as the comarca Barcelonès around Barcelona
or the districts of Sofia; a locality with a class (city, town, village, hamlet)
comes first, then the smallest one. After an import, the places of the country
with coordinates get their city again.

### Discover agencies

Refreshes the places of countries now, as the [tick](#tick) does one country at
a time: each source of `AGENCY_AUDIT_DISCOVERY_SOURCES` refreshes a country from
its latest release, unless the country already has that release. A refresh that
fails changes nothing and is stored, as in the tick, and the command exits with
status 1.

```bash
# The active countries
agency-audit discover

# Some countries
agency-audit discover --countries BG,RO,GR
```

### Audit websites

Run the full 7-module audit pipeline on a URL or a stored database record.

```bash
# Audit a URL directly (table output)
agency-audit audit --url "https://example-agency.com"

# JSON output
agency-audit audit --url "https://example-agency.com" --output json

# Audit a website already in the database and store the results
agency-audit audit --website-id 42 --output db

# Batch-audit multiple URLs concurrently
agency-audit batch-audit --urls "https://a.bg,https://b.bg" --concurrency 3
```

### Run the full pipeline

Execute the complete **discover → audit → QC → re-audit** loop for a country.
Discovery is the refresh of the places of the country, as `discover` does it.

```bash
# One country, default settings
agency-audit run --country BG

# Custom audit concurrency
agency-audit run --country BG --concurrency 5

# Skip phases
agency-audit run --country BG --skip-discovery --skip-qc

# Every active country, sequentially
agency-audit run-all

# Limit run-all to specific countries
agency-audit run-all --countries "BG,RO,GR"
```

### Tick

`agency-audit tick` is the command to schedule on a timer. It does a bounded
amount of work:

1. Return stale claims: a website whose last 3 audits failed to `failed`, any
   other without a previous audit to `pending`, and the rest to `audited`.
2. Refresh the places of at most one country. The run reads the latest release
   of each source of `AGENCY_AUDIT_DISCOVERY_SOURCES` (default
   `["overture", "osm"]`; a name without a source is skipped with a warning;
   Overture: the [STAC catalog](https://stac.overturemaps.org/catalog.json);
   releases are monthly; OpenStreetMap: the month, e.g. `2026-12`, so that an
   active country is refreshed once a month). An active country is due for a
   source when its stored release of that source is older. Of the due, the run
   refreshes the country that its source refreshed the longest ago, a country
   never refreshed first, so that no country and no source waits for the others
   forever; between equals the lowest `discovery_rank` goes first, then the
   first source. Overture is read per country with DuckDB from S3: the places in
   the bounding box of the cities of the country with that country in their
   first address, in the categories `real_estate_agent`, `apartment_agent`,
   `real_estate_service` and `commercial_real_estate`, and not permanently
   closed (Spain: about 51,000 places, 45 s, 455 MB received). OpenStreetMap is
   read from the [Geofabrik](https://download.geofabrik.de/europe.html) extract
   of the country, downloaded to `AGENCY_AUDIT_OSM_DOWNLOAD_DIR` and deleted
   after the import (Spain 1.5 GB, Germany 4.9 GB): the objects tagged
   `office=estate_agent` or `shop=estate_agent`, a node at its location, a way
   or relation at the centroid of its nodes, with the website of the first of
   `website`, `contact:website`, `url` and `brand:website` (Luxembourg, 48 MB:
   152 places, 40 with a website, read in 1 s; Comunidad de Madrid, 86 MB: 603
   places in 1.8 s). An extract reaches past the border, so a place outside the
   area of the country is left out (Germany: 20,000 places tested in 13 s). The
   import of its [cities](#cities) stores that area; for a country without one,
   the refresh imports its cities from the latest Overture release first. San
   Marino has no extract of its own. The places found are upserted and get the
   city that contains them, or the nearest city within 20 km when none does (an
   agency on a pier lies outside the area of its city); the places of the source
   and country that the refresh did not find are deleted, with the websites left
   without places and their audits. A reviewed website, one with a Phorge task
   or a review such as a rejection, is never deleted and stays queued for
   audits. A website with a Phorge task also stays in the lists of its cities
   and countries: its last place in a city, or in the country when the place has
   no city, is kept, and the website page shows it as no longer found. A
   rejected website may lose its places and its cities; when they return, it
   gets them back and is still rejected. The release and the refresh time are
   stored per country and source (`place_refreshes`). A failed refresh changes
   nothing; it is stored with its error (`place_refresh_failures`), and the
   country is tried again after 7 days, once the countries whose refresh did not
   fail have the release, so the next run refreshes the next due country. The
   dashboard shows both per country. `/countries` shows the date of the last
   refresh and a "Refresh failed" badge. The page of the country shows the
   release and date of the last refresh of each source, and the attempt that
   failed since, with its error and the date of the next automatic try. Its
   button "Retry at the next tick" (an active country only) makes that refresh
   due before every other, so the next run, within the hour, tries it again; a
   retry that fails again waits 7 days again. The Overview (`/`) shows the same
   alert, with its button, for each failed refresh of an active country. When
   every active country has the latest release, the run only audits.
3. Audit up to `AGENCY_AUDIT_TICK_AUDIT_LIMIT` (default 100) pending websites of
   the active countries, lowest `discovery_rank` first; within a country, the
   websites of the most populous city first, then those without a city.
4. Re-audit, with the part of that limit that the new audits did not use, the
   websites of the active countries last audited more than
   `AGENCY_AUDIT_REAUDIT_DAYS` (default 180) days ago, the oldest audit first;
   websites flagged for review are left out. A re-audit claims the website
   without setting it to `pending`: it keeps its score and the date of its last
   audit until the new audit overwrites them. A failed re-audit keeps them too
   and records its error; the third failure in a row marks the website `failed`,
   so it leaves the scored websites, and it is no longer re-audited until an
   audit succeeds: from the dashboard or `agency-audit audit --output db`.
5. Log a one-line summary and write it to `audit_log` (`run_type = 'tick'`).

The cities of a country give the places their city and the refresh its bounding
box. The refresh imports them from its release first, when the country has none
or they come from an older release (Serbia: 4,734 localities in 50 s; Spain:
8,653 in 69 s), so a country that is made active needs no other step.
`agency-audit import-cities` does the same by hand.

```bash
agency-audit tick
```

### Web dashboard

Start the FastAPI + HTMX dashboard.

```bash
# Default: http://127.0.0.1:8000
agency-audit serve

# Custom host, port, and auto-reload
agency-audit serve --host 127.0.0.1 --port 8080 --reload
```

A person signs in with their Phorge account: "Sign in with Phorge" on `/sign-in`
leads to Phorge, and back to the page asked for. The top bar shows the name of
the signed-in person, which opens a menu with "Sign out". A session ends with
"Sign out" or 14 days after the sign-in; "Sign out" does not sign out of Phorge.

Every page needs a session, except `/health` for the monitoring, `/mcp` (see
[MCP server](#mcp-server)), the steps of the sign-in and `/static/`. A request
without one leads to the sign-in page, and from there back to the page asked
for; an action on a page left open until its session ended, such as an htmx
request or "Sign out", changes nothing and leads to the sign-in page with "Your
session has ended.". A new route needs a session without a line of code.

To sign in on a development machine:

1. In the OAuth Server of Phorge (<https://phorge.code-lab.eu/oauthserver/>),
   create an application of your own with the redirect URI
   `http://localhost:8000/auth/callback`. The application "Agency Audit" accepts
   only the address of production.

2. Set its client id and secret, and the address of your dashboard, in `.env`:

   ```bash
   AGENCY_AUDIT_PHORGE_OAUTH_CLIENT_ID=PHID-OASC-...
   AGENCY_AUDIT_PHORGE_OAUTH_CLIENT_SECRET=...
   AGENCY_AUDIT_BASE_URL=http://localhost:8000
   ```

3. Start the dashboard, and open it at <http://localhost:8000>, not at
   `127.0.0.1`: the session cookie belongs to the address that Phorge returns
   to.

Without `AGENCY_AUDIT_SESSION_SECRET` every restart of the dashboard ends the
sessions, such as each reload of `--reload`.

The Overview (`/`) shows the alert of each failed places refresh of an active
country, and an alert with the end of the last tick once no tick has finished
for more than 2 hours (the limit of the Uptime Kuma monitor "Agency Audit
tick"). Then come the websites discovered, audited, failed, waiting for their
audit (pending or auditing) and in Real Estate Radar, the cities covered of the
active countries against the target of 20%, the city coverage of each active
country, the score distribution, the websites audited last, with the result of
their last audit, failed ones included, and the places discovered last. The tick
alert, the figures and the two lists reload every minute, the alerts of failed
refreshes with the page; `/api/stats` returns its figures as JSON.

The page `/countries` lists every country in `discovery_rank` order: whether it
is active (`countries.active`), a bar of its cities of at least
`AGENCY_AUDIT_CITY_MIN_POPULATION` inhabitants that are covered, with a line at
the target of 20%, and its websites audited of all. A city is covered when it
has an agency in Real Estate Radar; today, a website with a Phorge task
(`websites.phorge_task_id`). The next country is activated when the current one
reaches the target. Its switch sets `active`, after a confirmation: the
[tick](#tick) refreshes and audits the active countries only.

The ↻ button of a website on the page of a country or city audits it again with
the rules of the tick: a failed audit of a website audited before keeps its
score and status, until the third failure in a row marks it `failed`. A ⚠ next
to the status of a website, and the line "Last Audit Error" on its page, show
the error of its last audit when that audit failed; a successful audit removes
them.

### MCP server

The web app serves a FastMCP server over Streamable HTTP at `/mcp`, for agents
that read the production data: `http://agencyaudit.lan/mcp`. It needs no sign-in
with Phorge: the basic auth of the reverse proxy protects it, and only it. It is
stateless and answers in JSON. Its tools only read:

- `get_stats`: the websites discovered, audited and pending, and their average
  score
- `get_country_progress(active_only=True)`: per country, the active ones by
  default, in discovery order: its websites pending, auditing, audited and
  failed, the pending ones left after 3 audit attempts (never audited), its
  cities, its average score and the refresh of its places
- `get_platform_counts`: per platform that the audit detects, in the order of
  `PLATFORM_RULES`: its label, whether the scraper supports it, its websites and
  those in Real Estate Radar; then, with `platform` null, the audited websites
  without a known platform, such as those audited before platform detection
- `get_tick_runs`: the latest runs of the tick, newest first: their start, end
  and duration, their audits and refresh, and the seconds per audited website of
  a run without a refresh

Register it in Claude Code, with the basic-auth password of `agencyaudit.lan` in
`AGENCYAUDIT_PASSWORD`:

```bash
claude mcp add --transport http agency-audit http://agencyaudit.lan/mcp --header "Authorization: Basic $(printf 'admin:%s' "$AGENCYAUDIT_PASSWORD" | base64)"
```

### Supporting commands

```bash
# Database statistics
agency-audit stats

# Pipeline progress
agency-audit progress

# Quality control
agency-audit qc --action run
agency-audit qc --action list-review

# The websites due for a re-audit, oldest audit first
agency-audit reaudit --action queue --country BG
# Re-audit them now, as the tick does (--interval overrides
# AGENCY_AUDIT_REAUDIT_DAYS; `run --reaudit-days` and `run-all --reaudit-days`
# too)
agency-audit reaudit --action trigger --limit 50
```

## Development

Install the project with its dev dependencies (ruff, pytest, mypy, rumdl, prek),
and the pre-commit hooks of `.pre-commit-config.yaml` with prek:

```bash
uv sync --extra dev
uv run --extra dev prek install
```

The hooks run on each commit. rumdl checks the Markdown files by the rules of
`.rumdl.toml` and wraps prose at 80 columns; a commit in which it changes a file
stops, so that the change can be reviewed and staged.

### Run on the host

To run `agency-audit` on the host rather than in the Compose stack, you need
Python 3.15+, [uv](https://docs.astral.sh/uv/) and a PostgreSQL 16+ server with
the `agency_audit` database. uv takes the Python version from `.python-version`,
so a new worktree needs no `UV_PYTHON`. `docker compose up -d postgres` starts
one on `localhost:5432`; the values of `.env.example` are its credentials.

```bash
cp .env.example .env                  # the connection to PostgreSQL
uv run agency-audit db-init           # apply the migrations
uv run agency-audit seed-countries    # the 44 European countries
uv run agency-audit import-cities     # Overture Maps localities, from S3
uv run agency-audit stats             # verify the setup
```

### Quality gate

`scripts/qa.sh` runs lint, format check, type check, the pre-commit hooks, and
tests with coverage in a single pass — the same checks CI runs. If it is green
locally, CI should pass too.

```bash
# All-in-one (mirrors CI)
scripts/qa.sh

# Auto-apply fixes, then re-check
scripts/qa.sh --fix
```

Or run each check individually:

```bash
uv run ruff check src/ tests/            # Lint
uv run ruff format --check src/ tests/   # Format check
uv run mypy src/                         # Type check
uv run --extra dev pytest                # Test suite
```

To auto-fix lint and formatting:

```bash
uv run ruff check --fix src/ tests/
uv run ruff format src/ tests/
```

### Test data

`src/agency_audit/scripts/seed_test_data.py` populates the database with sample
agencies and audit records for dashboard development:

```bash
uv run python src/agency_audit/scripts/seed_test_data.py
```

It inserts 5 sample websites (3 audited with scores, 1 blocked, 1 pending)
linked to Bulgarian cities, and requires a migrated and seeded database. The
equivalent setup for CI lives in `scripts/seed-test-db.py`.

## Tech stack

- **Language:** Python 3.15+
- **CLI:** Typer + Rich
- **Web:** FastAPI, Jinja2, HTMX
- **HTTP & parsing:** httpx, selectolax, Playwright
- **Data:** PostgreSQL 16+ (JSONB for flexible audit data), asyncpg
- **Agent bridge:** FastMCP
- **Tooling:** uv (packaging), ruff (lint/format), mypy (types), pytest (tests)

# Code in `src/agency_audit/`

> **Deprecated.** Agents are instructed by skills (`.agents/skills/`), and the
> code documents itself in its module docstrings. An agent that finds a defect
> in any part of this file, or a way to improve it, removes that part from this
> file and moves it, corrected, into a better home: a skill, the docstring of
> the module it describes, or a check in `scripts/qa.sh`. Add nothing new here.

## Conventions

`scripts/qa.sh --fix` applies what ruff enforces (`pyproject.toml`: line length
100, double quotes, lint rules `E, F, I, UP, B, SIM`, import order stdlib →
third-party → local). No tool checks the conventions below.

- **Imports:** `from __future__ import annotations` at the top of every
  type-annotated module (targets Python ≥3.14)
- **Types:** Pydantic `BaseSettings` for config, dataclasses for audit result
  models, type hints on all public functions
- **Async:** All database operations and HTTP calls are `async`. The connection
  pool lives at module level in `db.py` (`get_pool()` / `close_pool()`)
- **CLI:** Typer app with Rich tables and `asyncio.run()` wrappers for async
  commands
- **Error handling:** Retry with exponential backoff (`loop/retry.py`), explicit
  `finally: await close_pool()` blocks, logger (not print) in library code

## Data model

Each module states its part of the data model in its module docstring and the
docstrings of its functions. Read them before you change a module or query its
tables:

- `places.py`: place records per `(source, source_id)`, the website of a place,
  `refresh_places`, `rebuild_websites`, the website with a Phorge task, the lock
  order
- `urls.py`: the key and the URL of a website, the identity overrides
  (`IdentityRules`)
- `sources.py`: discovery sources, releases, `due_refresh`, failed refreshes,
  the Overture and OpenStreetMap sources
- `osm.py`: the Geofabrik extracts and the agencies read from them
- `cities.py`: cities as Overture localities, the area of a country, the city of
  a place (`locate`)
- `loop/tick.py`: the daily run
- `loop/audits.py`: the audit of one claimed website and the audit workers,
  shared by the daily run, the country loop, the re-audits and the dashboard
- `audit/scoring.py`: where the scoring weights are read from; adjust them in
  `audit/scoring_config.yaml`
- `mcp_server.py`: the read-only tools of the MCP server, served by the web app
  at `/mcp`
- `migrations/*.sql`: the tables and columns, in the header comment of the
  migration that adds them; migrations are applied in file name order

Rules for code that uses these modules:

- Write a place with `agency_audit.places.record_place`, or with
  `agency_audit.places.refresh_places` for the complete refresh of a source in a
  country. `website_cities` and `website_place` are views.
- Link a Phorge task with `agency_audit.places.link_phorge_task`, which takes
  the overrides lock so that a rebuild cannot delete the website meanwhile.
- The identity overrides are rows of `website_identity_overrides`, edited on the
  dashboard page `/identity`: a new case needs no deployment.
- `cities.population` is NULL for most small localities, so order by it with
  `NULLS LAST`.

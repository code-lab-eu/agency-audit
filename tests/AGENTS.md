# Tests

> **Deprecated.** Agents are instructed by skills (`.agents/skills/`), and the
> tests document themselves in the docstrings of their fixtures and helpers. An
> agent that finds a defect in any part of this file, or a way to improve it,
> removes that part from this file and moves it, corrected, into a better home:
> a skill, the docstring of the fixture or helper it describes, or a check in
> `scripts/qa.sh`. Add nothing new here.

Rules for writing and running the tests in this directory.

- **Test runner:** pytest with `asyncio_mode = "auto"` (no
  `@pytest.mark.asyncio`)
- **PostgreSQL server:** `uv run --extra dev pytest` runs the test suite against
  PostgreSQL: the server of `AGENCY_AUDIT_PG_HOST` when that variable is
  exported (`.env` does not count), else a testcontainers container when a
  Docker socket exists, else the local server of `.env` (fixture `postgres_dsn`
  in `tests/conftest.py`)
- **Coverage:**
  `uv run --extra dev pytest --cov=src/agency_audit --cov-report=term`;
  `scripts/qa.sh` runs the tests with coverage, a bare `pytest` without
- **Database:** the docstrings of `tests/conftest.py` and of its fixtures
  `db_conn`, `pool_conn` and `fresh_db`
- **Settings and `.env`:** `Settings()` reads `.env` from the working directory,
  so a test that checks values from `Settings()` sees the developer's own
  `.env`. Use the `cd_tmp_path` fixture (`tests/conftest.py`), which runs the
  test from an empty temporary directory, as the test suite of pydantic-settings
  does. The module-level `settings` has already read `.env` at import, so a test
  whose outcome depends on one of its values, such as `phorge_api_token`, sets
  that value with `monkeypatch.setattr(settings, ...)`. A CLI test does not pass
  `--log-level`: the app callback writes it into the module-level `settings`,
  and the tests after it then log at that level (`caplog` sees nothing); it sets
  `settings.log_level` with `monkeypatch`
- **Overture in tests:** a test never reads S3. A test that runs the tick sets
  `settings.discovery_sources`, to `[]` or to a source on a local release
  (`tests/overture_helpers.py`): with the default, the tick reads the STAC
  catalog and downloads a whole country. A local release that a refresh reads
  has the divisions theme too (`write_localities_release`), for the import of
  the cities
- **OpenStreetMap in tests:** a test never downloads from Geofabrik. It writes
  an extract with `tests.osm_helpers.write_extract` and serves it to
  `OsmSource(client)` with an `httpx.MockTransport` of
  `tests.osm_helpers.geofabrik`. The refresh imports the area of a country
  without one from the latest Overture release: set one with
  `tests.db_helpers.set_country_geometry`, or give `OsmSource` a local release
  whose divisions hold the country (`OvertureLocality(..., subtype="country")`)
  and patch `cities.latest_release` with `monkeypatch` to name that release
- **Cities:** insert cities with `tests.db_helpers.insert_city`
- **Test structure:** Module-level test files mirror source layout
  (`test_audit.py` → `src/agency_audit/audit/`, `test_loop.py` →
  `src/agency_audit/loop/`)

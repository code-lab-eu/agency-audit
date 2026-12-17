"""Shared pytest fixtures for agency-audit.

Tests use the real PostgreSQL database, never a mock;
``scripts/check_test_db_mocks.py`` rejects database mocks. A test takes one of
``db_conn``, ``pool_conn`` and ``fresh_db``; their docstrings say which fits.

Architecture
------------
- ``postgres_dsn`` (session, sync) — starts a disposable PostgreSQL
  container via testcontainers when Docker is available, otherwise falls
  back to a local PostgreSQL instance configured via ``AGENCY_AUDIT_*``
  environment variables.  When Docker is used, the image is
  ``postgres:18-alpine``.
- ``_ensure_migrations`` (session, sync) — applies all project migrations
  exactly once per session.  Any migration failure propagates as a hard
  error.
- ``db_conn`` (function, async) — creates a fresh asyncpg connection for
  each test function, bound to the test's own event loop with migrations
  already applied.  Rollback-only isolation; the default for most tests.
- ``pool_conn`` (function, async) — for tests of production code that opens
  its connections through ``get_pool()`` (web app, MCP server, loop), which
  the rollback of ``db_conn`` does not reach.  ``get_pool()`` returns a
  ``OneConnectionPool`` over the test's connection, in a transaction on a
  schema-only session database (``_pool_db``) that is rolled back at
  teardown; the overridable ``seed_reference`` / ``seed_scenario`` fixtures
  seed it.  A second ``acquire()`` while the connection is in use raises
  ``SecondAcquireError``.  A web app test sends its requests with
  ``httpx.AsyncClient`` on an ``ASGITransport``, on the test's event loop.
- ``_db_template`` (session, sync) + ``fresh_db`` (function, async) — for
  tests whose code needs what one connection in one transaction cannot give:
  several connections at once (concurrent workers, ``FOR UPDATE SKIP
  LOCKED`` against a lock of another transaction), a connection of its own
  past ``get_pool()`` (the CLI commands, which run on an event loop of their
  own), or a ``now()`` that moves between two of its queries.  ``fresh_db``
  clones a schema-only session template into a private, uniquely named
  database, redirects ``get_pool()`` onto it, applies the same seed
  fixtures, and drops the database on teardown, at a cost of about 0.15 s
  per test.
- ``cd_tmp_path`` (function, sync) — runs the test from an empty temporary
  directory, so ``Settings`` does not read the developer's ``.env``.
- ``no_wikidata`` (function, sync, autouse) — answers every Wikidata query of
  a client that ``agency_audit.cities`` makes itself with no population.
- ``no_duckdb_downloads`` (function, sync, autouse) — refuses HTTP and S3
  reads and extension downloads in every DuckDB connection, and fails a test
  when httpfs or spatial is not installed; ``addopts`` in ``pyproject.toml``
  refuses every other outgoing connection (pytest-socket).
- ``fail_on_blocked_connection`` (function, sync, autouse) — fails a test that
  tried a connection pytest-socket refused, also when its code caught the
  error.
- ``fake_ssl_check`` (function, sync) — takes every certificate as valid in
  ``audit_website``, whose SSL check connects to the host past the test's
  client.

This design avoids event-loop mismatch errors and connection-concurrency
issues while keeping session-scoped container startup (one container per
test session, many test functions).
"""

import asyncio
import contextlib
import logging
import os
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Generator
from pathlib import Path
from typing import Any, NoReturn
from urllib.parse import urlparse, urlunparse

import asyncpg
import duckdb
import httpx
import pytest
import pytest_socket

from agency_audit import db as _db
from agency_audit.config import settings
from agency_audit.migrations import run_migrations

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[1]
COUNTRIES_SQL = ROOT / "src" / "agency_audit" / "seed" / "countries.sql"
CITIES_SQL = ROOT / "tests" / "fixtures" / "cities.sql"


@pytest.fixture(autouse=True)
def fail_on_blocked_connection(monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    """Fail a test that tried an outgoing connection, also when its code caught the error.

    pytest-socket raises its errors in the code under test, where an ``except
    Exception`` swallows them; each error records itself here when it is made.
    """
    blocked: list[str] = []
    error = pytest_socket.SocketConnectBlockedError
    init = error.__init__

    def record(self: Exception, *args: Any) -> None:
        init(self, *args)
        blocked.append(str(self).rstrip("."))

    monkeypatch.setattr(error, "__init__", record)
    yield
    if blocked:
        pytest.fail(
            "A test makes no outgoing connection: "
            + "; ".join(blocked)
            + ". Give the code under test a client on httpx.MockTransport, or fake"
            " the call; a new test database host goes into --allow-hosts in"
            " pyproject.toml.",
            pytrace=False,
        )


@pytest.fixture
def fake_ssl_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """Take every certificate as valid in ``audit_website``.

    Its SSL check opens a connection of its own to the host, past the client
    that a test gives it.
    """
    monkeypatch.setattr("agency_audit.audit.auditor._check_ssl_valid", lambda url: True)


@pytest.fixture(autouse=True)
def no_duckdb_downloads(monkeypatch: pytest.MonkeyPatch) -> None:
    """Refuse HTTP and S3 reads in every DuckDB connection, and extension downloads.

    DuckDB reads URLs and downloads extensions with its own HTTP client, which
    pytest-socket does not see; the tests read only local release directories.
    """
    connect = duckdb.connect

    def connect_offline(*args: Any, **kwargs: Any) -> duckdb.DuckDBPyConnection:
        con = connect(*args, **kwargs)
        con.execute("SET disabled_filesystems = 'HTTPFileSystem,S3FileSystem'")
        # DuckDB downloads a missing extension past both guards: on first use
        # of a known one, and on the INSTALL of connect_duckdb.
        con.execute("SET autoinstall_known_extensions = false")
        missing = con.execute(
            "SELECT count(*) FROM duckdb_extensions()"
            " WHERE extension_name IN ('httpfs', 'spatial') AND NOT installed"
        ).fetchone()
        if missing and missing[0]:
            con.close()
            pytest.fail(
                "The DuckDB extensions httpfs and spatial must be installed, and a test"
                " downloads nothing; install them first: uv run python -c"
                " \"import duckdb; duckdb.connect().execute('INSTALL httpfs; INSTALL spatial')\"",
                pytrace=False,
            )
        return con

    monkeypatch.setattr(duckdb, "connect", connect_offline)


@pytest.fixture(autouse=True)
def no_wikidata(monkeypatch: pytest.MonkeyPatch) -> None:
    """Answer the Wikidata queries of code that makes its own client with no population.

    ``import_cities`` queries Wikidata for its localities, also through
    ``ensure_cities``, the tick and ``import-cities``, which take no client; a
    test never reads Wikidata.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"results": {"bindings": []}})

    monkeypatch.setattr(
        "agency_audit.cities.wikidata_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


def _dsn_with_db(dsn: str, dbname: str) -> str:
    """Return ``dsn`` with its database name swapped for ``dbname``."""
    return urlunparse(urlparse(dsn)._replace(path=f"/{dbname}"))


async def _reset_pool() -> None:
    """Drop the process-wide asyncpg pool so the next ``get_pool()`` rebuilds it.

    ``close_pool()`` closes gracefully when the pool lives on the current
    event loop.  For a pool created on another loop, such as the
    ``asyncio.run`` of a CLI command (already closed by the time we tear
    down), ``close_pool()`` raises — we then just
    drop the module-level references; ``DROP DATABASE ... WITH (FORCE)``
    terminates any server-side backends the orphaned pool still holds.
    """
    try:
        await _db.close_pool()
    except Exception:
        _db._pool = None
        _db._pool_closed = True


def _docker_available() -> bool:
    """Check whether the Docker daemon socket is reachable."""
    socket_path = os.environ.get("DOCKER_HOST", "unix:///var/run/docker.sock")
    if socket_path.startswith("unix://"):
        return os.path.exists(socket_path.removeprefix("unix://"))
    return True  # remote TCP - assume reachable


@pytest.fixture(scope="session")
def postgres_dsn() -> str:
    """Session-scoped PostgreSQL connection DSN.

    Uses AGENCY_AUDIT_PG_* env vars when explicitly configured (e.g. CI
    service containers), falls back to testcontainers when Docker is
    available, otherwise uses localhost defaults.
    """
    if os.environ.get("AGENCY_AUDIT_PG_HOST"):
        return settings.dsn

    if _docker_available():
        from testcontainers.postgres import PostgresContainer

        container = PostgresContainer("postgres:18-alpine")
        container.start()
        postgres_dsn._tc_container = container  # type: ignore[attr-defined]
        # testcontainers returns "postgresql+psycopg2://..."; asyncpg
        # requires a plain "postgresql://" scheme.
        raw = container.get_connection_url()
        return raw.replace("postgresql+psycopg2://", "postgresql://")

    return settings.dsn


@pytest.fixture(scope="session")
def _ensure_migrations(postgres_dsn: str) -> None:
    """Apply all project migrations exactly once per test session.

    Uses ``asyncio.run`` so the temporary connection lives in its own
    event loop — no interference with the test functions' event loops.

    Any migration failure propagates as a hard error.
    """

    async def _migrate() -> None:
        conn = await asyncpg.connect(dsn=postgres_dsn)
        try:
            await run_migrations(conn)
        finally:
            await conn.close()

    asyncio.run(_migrate())


@pytest.fixture(scope="session")
def _ensure_seed_data(_ensure_migrations: None, postgres_dsn: str) -> None:
    """Reset the database to a known, deterministic baseline once per session.

    Clears every mutable table (discovery_log, places, websites,
    cities), resets country active flags, then loads the canonical seed
    data.  Uses a committed connection so the clean slate is visible to
    every test's own connections — no ambient data can leak into
    assertions.

    After this fixture, the database contains exactly:

    * 44 countries (4 active: BE, BG, ES, RS)
    * 20 cities (all BG)
    * 0 websites, 0 places, 0 discovery_log rows
    """
    ROOT = Path(__file__).resolve().parents[1]

    async def _seed() -> None:
        conn = await asyncpg.connect(dsn=postgres_dsn)
        try:
            # Phase 1: Clean — order respects FK constraints so no
            # cascades mask missing dependent rows.  Delete countries
            # (not just flip active flags) so the seed INSERT below
            # creates fresh rows with the correct active values.
            await conn.execute("DELETE FROM discovery_log")
            await conn.execute("DELETE FROM places")
            await conn.execute("DELETE FROM websites")
            await conn.execute("DELETE FROM cities")
            await conn.execute("DELETE FROM countries")

            # Phase 2: Seed the canonical data.
            countries_sql = (ROOT / "src" / "agency_audit" / "seed" / "countries.sql").read_text(
                encoding="utf-8"
            )
            await conn.execute(countries_sql)
            cities_sql = (ROOT / "tests" / "fixtures" / "cities.sql").read_text(encoding="utf-8")
            await conn.execute(cities_sql)
        finally:
            await conn.close()

    asyncio.run(_seed())


# ---------------------------------------------------------------------------
# Per-test disposable database (the ``fresh_db`` fixture)
#
# Rollback isolation (``db_conn``) is the default and covers most tests.  It
# cannot help tests that exercise production code which opens its *own* pool
# via ``get_pool()`` (the web app, the MCP server, the loop): those
# connections never join the test's transaction.  ``pool_conn`` (below) puts
# them in the test's transaction; for code that needs several connections at
# once, ``fresh_db`` hands each test a private database cloned from a session
# template, with the process-wide pool redirected onto it, and drops it on
# teardown.
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def _db_template(postgres_dsn: str) -> Generator[str]:
    """Build a schema-only template database once per session.

    The template holds the slow, invariant part — all migrations — so each
    per-test clone is a fast file copy
    (``CREATE DATABASE ... TEMPLATE``) rather than a fresh migration run.
    Seed data is applied per test (see ``seed_reference``) so it stays
    overridable.  Nothing may connect to the template while clones are
    taken, so the build connection is closed before yielding.
    """
    template_name = f"aa_tmpl_{uuid.uuid4().hex[:8]}"

    async def _build() -> None:
        maint = await asyncpg.connect(dsn=postgres_dsn)
        try:
            # Sweep per-test databases orphaned by a previously crashed run
            # (harmless in a disposable container; matters on a local DB).
            stale = await maint.fetch(
                "SELECT datname FROM pg_database WHERE datname LIKE 'aa_test_%'"
            )
            for row in stale:
                await maint.execute(f'DROP DATABASE IF EXISTS "{row["datname"]}" WITH (FORCE)')
            await maint.execute(f'CREATE DATABASE "{template_name}"')
        finally:
            await maint.close()

        build = await asyncpg.connect(dsn=_dsn_with_db(postgres_dsn, template_name))
        try:
            await run_migrations(build)
        finally:
            await build.close()

    asyncio.run(_build())
    yield template_name

    async def _drop() -> None:
        maint = await asyncpg.connect(dsn=postgres_dsn)
        try:
            await maint.execute(f'DROP DATABASE IF EXISTS "{template_name}" WITH (FORCE)')
        finally:
            await maint.close()

    asyncio.run(_drop())


# ``seed_reference`` and ``seed_scenario`` are the overridable setup seams:
# a test module redefines either fixture to return a different coroutine and
# ``fresh_db`` will run that instead — mirroring an xUnit ``setUp`` override.
SeedFn = Callable[[asyncpg.Connection], Awaitable[None]]


@pytest.fixture
def seed_reference() -> SeedFn:
    """Default reference-data seed: the canonical countries + BG cities.

    Override in a test/module to control the reference baseline, e.g. to
    seed exactly N countries for a deterministic aggregate assertion.
    """

    async def _seed(conn: asyncpg.Connection) -> None:
        await conn.execute(COUNTRIES_SQL.read_text(encoding="utf-8"))
        await conn.execute(CITIES_SQL.read_text(encoding="utf-8"))

    return _seed


@pytest.fixture
def seed_scenario() -> SeedFn:
    """Default scenario seed: none — the mutable tables start empty.

    Override to insert the exact websites / links / logs a test needs.
    """

    async def _seed(conn: asyncpg.Connection) -> None:
        return None

    return _seed


@pytest.fixture
async def fresh_db(
    _db_template: str,
    postgres_dsn: str,
    seed_reference: SeedFn,
    seed_scenario: SeedFn,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[asyncpg.Connection]:
    """Function-scoped private database cloned from the session template.

    For code that ``pool_conn`` cannot serve: several connections at once
    (concurrent workers, ``FOR UPDATE SKIP LOCKED`` against a lock of another
    transaction), a connection of its own past ``get_pool()`` (a CLI command,
    on an event loop of its own), or a ``now()`` that moves between two of its
    queries. It costs about 0.15 s per test.

    Clones the template into a uniquely named database, points
    ``settings`` (and therefore ``get_pool()``) at it, applies the
    overridable seed fixtures, and yields a live connection for the test
    to seed or assert against.  On teardown the pool is dropped and the
    database is removed — no manual cleanup, and exact-count assertions
    are safe because the database is pristine.
    """
    db_name = f"aa_test_{uuid.uuid4().hex[:12]}"

    maint = await asyncpg.connect(dsn=postgres_dsn)
    try:
        await maint.execute(f'CREATE DATABASE "{db_name}" TEMPLATE "{_db_template}"')
    finally:
        await maint.close()

    fresh_dsn = _dsn_with_db(postgres_dsn, db_name)
    parsed = urlparse(fresh_dsn)
    monkeypatch.setattr(settings, "pg_host", parsed.hostname or "localhost")
    monkeypatch.setattr(settings, "pg_port", parsed.port or 5432)
    monkeypatch.setattr(settings, "pg_database", db_name)
    monkeypatch.setattr(settings, "pg_user", parsed.username or "")
    monkeypatch.setattr(settings, "pg_password", parsed.password or "")
    await _reset_pool()

    conn = await asyncpg.connect(dsn=fresh_dsn)
    try:
        await seed_reference(conn)
        await seed_scenario(conn)
        yield conn
    finally:
        await conn.close()
        await _reset_pool()
        maint = await asyncpg.connect(dsn=postgres_dsn)
        try:
            await maint.execute(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)')
        finally:
            await maint.close()


# ---------------------------------------------------------------------------
# One connection in a rolled-back transaction behind ``get_pool()`` (the
# ``pool_conn`` fixture)
#
# ``fresh_db`` costs a ``CREATE DATABASE`` and a ``DROP DATABASE`` per test.
# Most code that opens its connections through ``get_pool()`` uses one
# connection at a time, so ``pool_conn`` hands ``get_pool()`` a pool over the
# test's own connection instead: the code's queries join the test's
# transaction, and the rollback at teardown undoes them.
# ---------------------------------------------------------------------------


class SecondAcquireError(RuntimeError):
    """The code under test acquired a second connection of the one-connection pool."""


class OneConnectionPool:
    """A pool over one connection, which ``get_pool()`` returns in ``pool_conn``.

    ``acquire()`` yields the connection, so a ``conn.transaction()`` of the
    code becomes a savepoint of the test's transaction. A second ``acquire()``
    while the connection is in use raises ``SecondAcquireError``: the code
    needs several connections at once, and its test uses ``fresh_db``.
    """

    def __init__(self, conn: asyncpg.Connection) -> None:
        self._conn = conn
        self._in_use = False

    @contextlib.asynccontextmanager
    async def acquire(self) -> AsyncIterator[asyncpg.Connection]:
        """Yield the connection, or raise when it is already in use."""
        if self._in_use:
            raise SecondAcquireError(
                "The pool of pool_conn has one connection, and the code under test"
                " acquired a second one while the first is in use: it needs several"
                " connections at once, so its test uses fresh_db."
            )
        self._in_use = True
        try:
            yield self._conn
        finally:
            self._in_use = False

    async def execute(self, query: str, *args: Any) -> str:
        async with self.acquire() as conn:
            result: str = await conn.execute(query, *args)
            return result

    async def executemany(self, command: str, args: Any) -> None:
        async with self.acquire() as conn:
            await conn.executemany(command, args)

    async def fetch(self, query: str, *args: Any) -> list[asyncpg.Record]:
        async with self.acquire() as conn:
            return await conn.fetch(query, *args)

    async def fetchrow(self, query: str, *args: Any) -> asyncpg.Record | None:
        async with self.acquire() as conn:
            return await conn.fetchrow(query, *args)

    async def fetchval(self, query: str, *args: Any) -> Any:
        async with self.acquire() as conn:
            return await conn.fetchval(query, *args)

    async def close(self) -> None:
        """Leave the connection open: ``pool_conn`` closes it at teardown."""


@pytest.fixture(scope="session")
def _pool_db(_db_template: str, postgres_dsn: str) -> Generator[str]:
    """A schema-only database cloned from the template once per session.

    ``pool_conn`` seeds it inside each test's transaction, so it stays empty
    between tests, as a database of ``fresh_db`` starts.
    """
    db_name = f"aa_test_{uuid.uuid4().hex[:12]}"

    async def _run(query: str) -> None:
        maint = await asyncpg.connect(dsn=postgres_dsn)
        try:
            await maint.execute(query)
        finally:
            await maint.close()

    asyncio.run(_run(f'CREATE DATABASE "{db_name}" TEMPLATE "{_db_template}"'))
    yield _dsn_with_db(postgres_dsn, db_name)
    asyncio.run(_run(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)'))


def _refuse_create_pool(*args: Any, **kwargs: Any) -> NoReturn:
    raise RuntimeError(
        "get_pool() made a new pool in a test on pool_conn: the code under test"
        " closed the pool of pool_conn. Its test uses fresh_db."
    )


@pytest.fixture
async def pool_conn(
    _pool_db: str,
    seed_reference: SeedFn,
    seed_scenario: SeedFn,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[asyncpg.Connection]:
    """A connection in a transaction rolled back at teardown, behind ``get_pool()``.

    For code that opens its connections through ``get_pool()``, such as the web
    app, the MCP server and the loop. ``get_pool()`` returns a
    ``OneConnectionPool`` over the connection, so the queries of the code under
    test and of the test share the transaction (a ``conn.transaction()`` of the
    code is a savepoint), and
    each test starts from the same data: the overridable seed fixtures, as in
    ``fresh_db``. The transaction is REPEATABLE READ, the isolation level that
    the websites table of the web app asks for (asyncpg refuses a savepoint
    whose isolation level differs from the transaction's), and ``now()`` keeps
    one value for the whole test.

    The connection belongs to the test's event loop: a web app test sends its
    requests with ``httpx.AsyncClient`` on an ``ASGITransport`` (the ``client``
    fixture of ``tests/test_web_app.py``), never with ``TestClient``, which runs
    the app on a loop of its own.
    """
    conn = await asyncpg.connect(dsn=_pool_db)
    transaction = conn.transaction(isolation="repeatable_read")
    await transaction.start()
    try:
        monkeypatch.setattr(_db, "_pool", OneConnectionPool(conn))
        monkeypatch.setattr(_db, "_pool_closed", False)
        monkeypatch.setattr(_db.asyncpg, "create_pool", _refuse_create_pool)
        # Code that connects past get_pool() would commit outside the
        # transaction: it finds no database, and its test uses fresh_db.
        monkeypatch.setattr(settings, "pg_database", "pool_conn_has_no_database")
        await seed_reference(conn)
        await seed_scenario(conn)
        yield conn
    finally:
        try:
            await transaction.rollback()
        except BaseException:
            # A query of the test still runs, so the rollback fails: end the
            # session, or its open transaction blocks the seed of the next test.
            conn.terminate()
            raise
        await conn.close()


@pytest.fixture
async def db_conn(
    postgres_dsn: str, _ensure_migrations: None, _ensure_seed_data: None
) -> AsyncGenerator[asyncpg.Connection]:
    """Function-scoped asyncpg connection with rollback-only isolation.

    For code that takes the connection as an argument; code that opens its
    connections through ``get_pool()`` uses ``pool_conn``. Each test receives a
    fresh connection inside a transaction that is **always rolled back** at
    teardown, regardless of test outcome.
    This guarantees that no writes from one test function leak into
    another (or into the developer's local database on the non-Docker
    fallback path).

    The container (if any) and migrations are session-scoped so they
    are set up only once.
    """
    conn = await asyncpg.connect(dsn=postgres_dsn)
    tr = conn.transaction()
    await tr.start()
    try:
        yield conn
    finally:
        await tr.rollback()
        await conn.close()


@pytest.fixture
def cd_tmp_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run the test from an empty temporary directory.

    ``Settings`` reads ``.env`` relative to the working directory, so without
    this fixture a test sees the values in the developer's own ``.env``. The
    fixture has the name and behaviour of the one in the test suite of
    pydantic-settings. pytest restores the working directory afterwards.
    """
    monkeypatch.chdir(tmp_path)
    return tmp_path


# ---------------------------------------------------------------------------
# Session teardown - stop the testcontainers container so it doesn't linger
# after all tests finish.
# ---------------------------------------------------------------------------
def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Stop the PostgresContainer if one was created during this session."""
    container = getattr(postgres_dsn, "_tc_container", None)
    if container is not None:
        container.stop()

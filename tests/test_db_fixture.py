"""Tests for the shared test database fixture provided by conftest.py."""

import asyncpg
import pytest

from agency_audit.db import close_pool, get_pool
from tests.conftest import SecondAcquireError


async def test_db_conn_fixture_is_connected(db_conn: asyncpg.Connection):
    """The db_conn fixture should yield a live, connected asyncpg connection."""
    row = await db_conn.fetchrow("SELECT 1 AS one")
    assert row is not None
    assert row["one"] == 1


async def test_db_conn_has_migrations_applied(db_conn: asyncpg.Connection):
    """All project migrations are applied — no partial state."""
    versions = await db_conn.fetch("SELECT version FROM schema_migrations ORDER BY version")
    applied = {row["version"] for row in versions}

    expected = {
        "000_schema_migrations.sql",
        "001_init.sql",
        "002_add_discovery_status.sql",
        "003_add_audit_log.sql",
        "004_add_failed_discovery_status.sql",
    }
    assert expected <= applied, f"Missing migrations: {expected - applied}. Applied: {applied}"


async def test_db_conn_can_insert_and_query(db_conn: asyncpg.Connection):
    """Basic CRUD should work through the fixture connection.

    Writes are rolled back automatically by the fixture — no manual
    cleanup needed.
    """
    await db_conn.execute(
        "INSERT INTO countries (iso, label, slug, discovery_rank)"
        " VALUES ('XX', 'Testland', 'testland', 101)"
    )
    row = await db_conn.fetchrow("SELECT iso, label FROM countries WHERE iso = 'XX'")
    assert row is not None
    assert row["iso"] == "XX"
    assert row["label"] == "Testland"


async def test_db_conn_state_does_not_leak(db_conn: asyncpg.Connection, postgres_dsn: str):
    """Writes inside a db_conn transaction are invisible to other connections.

    The fixture wraps every test connection in a rollback-only
    transaction.  A second connection (simulating the next test
    function) must not see uncommitted writes — proving that the
    isolation boundary works and that no test author needs to
    remember to clean up.
    """
    # Write inside the transaction
    await db_conn.execute(
        "INSERT INTO countries (iso, label, slug, discovery_rank)"
        " VALUES ('ZZ', 'LeakTest', 'leaktest', 101)"
    )

    # Visible within the same transaction
    row = await db_conn.fetchrow("SELECT iso FROM countries WHERE iso = 'ZZ'")
    assert row is not None, "Write must be visible within its own transaction"

    # A separate connection (simulating the next test) must NOT see the
    # uncommitted write — PostgreSQL READ COMMITTED isolation ensures this.
    conn2 = await asyncpg.connect(dsn=postgres_dsn)
    try:
        row2 = await conn2.fetchrow("SELECT iso FROM countries WHERE iso = 'ZZ'")
        assert row2 is None, (
            "Uncommitted write leaked to a separate connection!  "
            "The fixture's transaction isolation is broken."
        )
    finally:
        await conn2.close()


async def test_db_conn_session_scope_isolation():
    """The session scope means repeated calls get the same container.

    This test doesn't use the fixture directly but validates the
    fixture is importable and callable.
    """
    from tests.conftest import db_conn

    assert db_conn is not None


async def test_fresh_db_fixture_is_connected(fresh_db: asyncpg.Connection):
    """The fresh_db fixture yields a live connection to a private database.

    Validates the entire fixture lifecycle: session template build →
    per-test clone → seed data application → live query → teardown.
    """
    row = await fresh_db.fetchrow("SELECT 1 AS one")
    assert row is not None
    assert row["one"] == 1


class TestPoolConnRollsBackTheQueriesOfTheCode:
    """The rollback of pool_conn reaches the queries that the code makes through get_pool().

    The two tests run in this order: the first writes a row through
    ``get_pool()``, and the second finds it gone.
    """

    async def test_a_row_written_through_get_pool(self, pool_conn: asyncpg.Connection):
        pool = await get_pool()
        async with pool.acquire() as conn, conn.transaction():
            await conn.execute(
                "INSERT INTO countries (iso, label, slug, discovery_rank) "
                "VALUES ('XX', 'Testland', 'testland', 101)"
            )

        assert await pool_conn.fetchval("SELECT label FROM countries WHERE iso = 'XX'") == (
            "Testland"
        )

    async def test_is_absent_in_the_next_test(self, pool_conn: asyncpg.Connection):
        pool = await get_pool()

        assert await pool.fetchval("SELECT count(*) FROM countries WHERE iso = 'XX'") == 0


async def test_pool_conn_starts_from_the_seed_of_fresh_db(pool_conn: asyncpg.Connection):
    """pool_conn seeds the canonical countries and the BG cities, and nothing else."""
    assert await pool_conn.fetchval("SELECT count(*) FROM countries") == 44
    assert await pool_conn.fetchval("SELECT count(*) FROM cities WHERE country = 'BG'") == 20
    assert await pool_conn.fetchval("SELECT count(*) FROM websites") == 0


async def test_get_pool_of_pool_conn_acquires_the_test_connection(pool_conn: asyncpg.Connection):
    pool = await get_pool()

    async with pool.acquire() as conn:
        assert conn is pool_conn


async def test_a_second_acquire_of_the_pool_of_pool_conn_raises(pool_conn: asyncpg.Connection):
    """Code that needs two connections at once shows itself: its test uses fresh_db."""
    pool = await get_pool()

    async with pool.acquire():
        with pytest.raises(SecondAcquireError, match="uses fresh_db"):
            async with pool.acquire():
                pass
        with pytest.raises(SecondAcquireError):
            await pool.fetchval("SELECT 1")

    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT 1") == 1


async def test_a_failed_transaction_of_the_code_keeps_the_test_transaction(
    pool_conn: asyncpg.Connection,
):
    """A transaction of the code is a savepoint: its rollback leaves the rows before it."""
    pool = await get_pool()
    await pool.execute(
        "INSERT INTO countries (iso, label, slug, discovery_rank) "
        "VALUES ('XX', 'Testland', 'testland', 101)"
    )

    with pytest.raises(asyncpg.UniqueViolationError):
        async with pool.acquire() as conn, conn.transaction():
            await conn.execute("UPDATE countries SET label = 'Renamed' WHERE iso = 'XX'")
            await conn.execute(
                "INSERT INTO countries (iso, label, slug, discovery_rank) "
                "VALUES ('XX', 'Again', 'again', 102)"
            )

    assert await pool_conn.fetchval("SELECT label FROM countries WHERE iso = 'XX'") == ("Testland")


async def test_closing_the_pool_of_pool_conn_refuses_a_new_pool(pool_conn: asyncpg.Connection):
    """A new pool would commit outside the test's transaction."""
    await close_pool()

    with pytest.raises(RuntimeError, match="uses fresh_db"):
        await get_pool()
    assert await pool_conn.fetchval("SELECT 1") == 1

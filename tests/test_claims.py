"""Tests for row claims (``agency_audit.claims``).

Each test runs in a transaction that the ``pool_conn`` fixture (conftest.py)
rolls back at teardown, seeded with the canonical countries and 20 BG cities.
A claim of a row that another transaction holds locked must skip that row
rather than wait for it; those tests need several connections, so they use a
private database from ``fresh_db``, and run the claims under a timeout, so a
claim that waits fails the test instead of hanging it.
"""

from __future__ import annotations

import asyncio

import asyncpg
import pytest

from agency_audit.claims import claim_reaudits, claim_websites, release_stale_claims
from agency_audit.config import settings
from agency_audit.urls import NO_OVERRIDES, website_key
from tests.db_helpers import insert_city, link_city

CLAIM_TIMEOUT_SECONDS = 10


async def _seed_website(
    conn: asyncpg.Connection,
    name: str,
    *,
    country: str = "BG",
    audit_status: str = "pending",
    claimed_minutes_ago: int | None = None,
) -> int:
    """Insert a website linked to the largest city of *country*; return its id."""
    url = f"https://{name}-example.com/"
    website_id: int = await conn.fetchval(
        "INSERT INTO websites (url, url_key, label, audit_status, audit_claimed_at,"
        " last_audited_at)"
        " VALUES ($1, $2, $3, $4, now() - make_interval(mins => $5),"
        " CASE WHEN $4 = 'audited' THEN now() END) RETURNING id",
        url,
        website_key(url, rules=NO_OVERRIDES),
        name,
        audit_status,
        claimed_minutes_ago,
    )
    city_id = await conn.fetchval(
        "SELECT id FROM cities WHERE country = $1 ORDER BY population DESC LIMIT 1", country
    )
    await link_city(conn, website_id, city_id)
    return website_id


async def _website(conn: asyncpg.Connection, website_id: int) -> asyncpg.Record:
    row = await conn.fetchrow(
        "SELECT audit_status, audit_claimed_at FROM websites WHERE id = $1", website_id
    )
    assert row is not None
    return row


async def _city_id(conn: asyncpg.Connection, slug: str) -> int:
    city_id: int = await conn.fetchval(
        "SELECT id FROM cities WHERE country = 'BG' AND slug = $1", slug
    )
    return city_id


async def _plan_rescans_subqueries(conn: asyncpg.Connection) -> None:
    """Make the planner, for the rest of the test, scan a subquery again for each row.

    Without hash joins and hash aggregates, merge joins, sorts, materialization
    and index scans, ``UPDATE ... WHERE id IN (SELECT ... LIMIT 1 FOR UPDATE SKIP
    LOCKED)`` becomes a nested loop that scans the locking subquery again for
    each row of ``websites``, as the planner may choose by itself on other table
    statistics.
    """
    for setting in (
        "enable_hashjoin",
        "enable_mergejoin",
        "enable_hashagg",
        "enable_material",
        "enable_sort",
        "enable_indexscan",
        "enable_bitmapscan",
    ):
        await conn.execute(f"SET LOCAL {setting} = off")


class TestClaimWebsites:
    async def test_claim_takes_no_more_than_its_limit_on_any_plan(
        self, pool_conn: asyncpg.Connection
    ) -> None:
        ids = [await _seed_website(pool_conn, f"limit-{n}") for n in range(3)]
        await _plan_rescans_subqueries(pool_conn)

        claimed = await claim_websites(1)

        assert len(claimed) == 1
        statuses = [(await _website(pool_conn, i))["audit_status"] for i in ids]
        assert sorted(statuses) == ["auditing", "pending", "pending"]

    async def test_claim_marks_rows_auditing(self, pool_conn: asyncpg.Connection) -> None:
        website_id = await _seed_website(pool_conn, "one")

        claimed = await claim_websites(5)

        assert [row["id"] for row in claimed] == [website_id]
        row = await _website(pool_conn, website_id)
        assert row["audit_status"] == "auditing"
        assert row["audit_claimed_at"] is not None

    async def test_claim_skips_rows_locked_by_another_claim(
        self, fresh_db: asyncpg.Connection
    ) -> None:
        locked_id = await _seed_website(fresh_db, "locked")
        free_id = await _seed_website(fresh_db, "free")

        async with fresh_db.transaction():
            await fresh_db.execute("SELECT id FROM websites WHERE id = $1 FOR UPDATE", locked_id)
            async with asyncio.timeout(CLAIM_TIMEOUT_SECONDS):
                claimed = await claim_websites(5)

        assert [row["id"] for row in claimed] == [free_id]
        assert (await _website(fresh_db, locked_id))["audit_status"] == "pending"

    async def test_concurrent_claims_never_return_the_same_row(
        self, fresh_db: asyncpg.Connection
    ) -> None:
        website_ids = {await _seed_website(fresh_db, f"site{i}") for i in range(6)}

        async with asyncio.timeout(CLAIM_TIMEOUT_SECONDS):
            batches = await asyncio.gather(*(claim_websites(2) for _ in range(4)))

        claimed_ids = [row["id"] for batch in batches for row in batch]
        assert len(claimed_ids) == len(set(claimed_ids))
        assert set(claimed_ids) == website_ids

    async def test_claim_respects_limit(self, pool_conn: asyncpg.Connection) -> None:
        for i in range(3):
            await _seed_website(pool_conn, f"site{i}")

        assert len(await claim_websites(2)) == 2

    async def test_claim_filters_by_country(self, pool_conn: asyncpg.Connection) -> None:
        await insert_city(pool_conn, "belgrade", 1197714, country="RS")
        bg_id = await _seed_website(pool_conn, "bg")
        await _seed_website(pool_conn, "rs", country="RS")

        claimed = await claim_websites(5, country="bg")

        assert [row["id"] for row in claimed] == [bg_id]

    async def test_claim_ignores_rows_that_are_not_pending(
        self, pool_conn: asyncpg.Connection
    ) -> None:
        await _seed_website(pool_conn, "audited", audit_status="audited")
        await _seed_website(pool_conn, "auditing", audit_status="auditing", claimed_minutes_ago=1)

        assert await claim_websites(5) == []

    async def test_websites_of_the_largest_city_come_first(
        self, pool_conn: asyncpg.Connection
    ) -> None:
        """Above the population threshold, the most populous city comes first."""
        in_varna = await _seed_website(pool_conn, "varna")
        in_sofia = await _seed_website(pool_conn, "sofia")
        varna = await _city_id(pool_conn, "varna")
        await pool_conn.execute("DELETE FROM places WHERE url_key = $1", "varna-example.com")
        await link_city(pool_conn, in_varna, varna)

        claimed = [(await claim_websites(1, country="BG"))[0]["id"] for _ in range(2)]

        assert claimed == [in_sofia, in_varna]

    async def test_cities_below_the_threshold_do_not_go_first(
        self, pool_conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Websites of cities below the threshold follow, oldest first."""
        village = await insert_city(pool_conn, "village", 900)
        unknown = await insert_city(pool_conn, "hamlet")
        in_village = await _seed_website(pool_conn, "village")
        in_hamlet = await _seed_website(pool_conn, "hamlet")
        in_vidin = await _seed_website(pool_conn, "vidin")
        await pool_conn.execute("DELETE FROM places")
        await link_city(pool_conn, in_village, village)
        await link_city(pool_conn, in_hamlet, unknown)
        await link_city(pool_conn, in_vidin, await _city_id(pool_conn, "vidin"))
        monkeypatch.setattr(settings, "city_min_population", 40_000)

        claimed = [(await claim_websites(1, country="BG"))[0]["id"] for _ in range(3)]

        # Vidin (48,071) is above the threshold; the village and the hamlet
        # (no population) follow in id order.
        assert claimed == [in_vidin, in_village, in_hamlet]


async def _seed_audited(
    conn: asyncpg.Connection, name: str, days_ago: int, *, country: str = "BG"
) -> int:
    """Insert a website of *country* audited *days_ago* days ago, score 42; return its id."""
    website_id = await _seed_website(conn, name, country=country, audit_status="audited")
    await conn.execute(
        "UPDATE websites SET score = 42, last_audited_at = now() - make_interval(days => $2)"
        " WHERE id = $1",
        website_id,
        days_ago,
    )
    return website_id


class TestClaimReaudits:
    async def test_claim_keeps_the_previous_result(self, pool_conn: asyncpg.Connection) -> None:
        website_id = await _seed_audited(pool_conn, "old", 400)

        claimed = await claim_reaudits(5, days=180)

        assert [row["id"] for row in claimed] == [website_id]
        row = await pool_conn.fetchrow(
            "SELECT audit_status, audit_claimed_at, score, last_audited_at < now() AS dated"
            " FROM websites WHERE id = $1",
            website_id,
        )
        assert row["audit_status"] == "auditing"
        assert row["audit_claimed_at"] is not None
        assert (row["score"], row["dated"]) == (42, True)

    async def test_oldest_audit_first(self, pool_conn: asyncpg.Connection) -> None:
        old = await _seed_audited(pool_conn, "old", 200)
        oldest = await _seed_audited(pool_conn, "oldest", 400)

        claimed = [(await claim_reaudits(1, days=180))[0]["id"] for _ in range(2)]

        assert claimed == [oldest, old]

    async def test_only_audits_older_than_the_setting(
        self, pool_conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "reaudit_days", 30)
        due = await _seed_audited(pool_conn, "due", 31)
        await _seed_audited(pool_conn, "recent", 29)

        assert [row["id"] for row in await claim_reaudits(5)] == [due]

    async def test_ignores_rows_not_audited_or_flagged(self, pool_conn: asyncpg.Connection) -> None:
        await _seed_website(pool_conn, "pending")
        await _seed_website(pool_conn, "failed", audit_status="failed")
        flagged = await _seed_audited(pool_conn, "flagged", 400)
        await pool_conn.execute("UPDATE websites SET needs_review = true WHERE id = $1", flagged)

        assert await claim_reaudits(5, days=180) == []

    async def test_filters_by_countries(self, pool_conn: asyncpg.Connection) -> None:
        await insert_city(pool_conn, "belgrade", 1197714, country="RS")
        bg_id = await _seed_audited(pool_conn, "bg", 400)
        await _seed_audited(pool_conn, "rs", 400, country="RS")

        assert [row["id"] for row in await claim_reaudits(5, ["bg"], 180)] == [bg_id]
        assert await claim_reaudits(5, [], 180) == []

    async def test_a_website_without_a_place_belongs_to_every_country(
        self, pool_conn: asyncpg.Connection
    ) -> None:
        """A website with a Phorge task that no source finds any more is re-audited too."""
        url = "https://placeless-example.com/"
        website_id = await pool_conn.fetchval(
            "INSERT INTO websites (url, url_key, label, audit_status, last_audited_at,"
            " phorge_task_id) VALUES ($1, $2, 'Placeless', 'audited',"
            " now() - make_interval(days => 400), 9) RETURNING id",
            url,
            website_key(url, rules=NO_OVERRIDES),
        )

        assert await claim_reaudits(5, [], 180) == []
        assert [row["id"] for row in await claim_reaudits(5, ["bg"], 180)] == [website_id]

    async def test_claim_takes_no_more_than_its_limit_on_any_plan(
        self, pool_conn: asyncpg.Connection
    ) -> None:
        ids = [await _seed_audited(pool_conn, f"limit-{n}", 400) for n in range(3)]
        await _plan_rescans_subqueries(pool_conn)

        claimed = await claim_reaudits(1, days=180)

        assert len(claimed) == 1
        statuses = [(await _website(pool_conn, i))["audit_status"] for i in ids]
        assert sorted(statuses) == ["audited", "audited", "auditing"]

    async def test_excluded_websites_are_not_claimed(self, pool_conn: asyncpg.Connection) -> None:
        first = await _seed_audited(pool_conn, "first", 400)
        second = await _seed_audited(pool_conn, "second", 300)

        claimed = await claim_reaudits(5, days=180, exclude={first})

        assert [row["id"] for row in claimed] == [second]

    async def test_claim_skips_rows_locked_by_another_claim(
        self, fresh_db: asyncpg.Connection
    ) -> None:
        locked_id = await _seed_audited(fresh_db, "locked", 400)
        free_id = await _seed_audited(fresh_db, "free", 300)

        async with fresh_db.transaction():
            await fresh_db.execute("SELECT id FROM websites WHERE id = $1 FOR UPDATE", locked_id)
            async with asyncio.timeout(CLAIM_TIMEOUT_SECONDS):
                claimed = await claim_reaudits(5, days=180)

        assert [row["id"] for row in claimed] == [free_id]
        assert (await _website(fresh_db, locked_id))["audit_status"] == "audited"


class TestReleaseStaleClaims:
    @pytest.fixture
    async def claims(self, pool_conn: asyncpg.Connection) -> dict[str, int]:
        """One stale (3 hours) and one fresh (10 minutes) website claim."""
        return {
            "stale_website": await _seed_website(
                pool_conn, "stale", audit_status="auditing", claimed_minutes_ago=180
            ),
            "fresh_website": await _seed_website(
                pool_conn, "fresh", audit_status="auditing", claimed_minutes_ago=10
            ),
        }

    async def test_releases_only_claims_older_than_the_limit(
        self, pool_conn: asyncpg.Connection, claims: dict[str, int]
    ) -> None:
        released = await release_stale_claims(120)

        assert released == 1
        assert (await _website(pool_conn, claims["stale_website"]))["audit_status"] == "pending"
        assert (await _website(pool_conn, claims["fresh_website"]))["audit_status"] == "auditing"

    async def test_stale_reaudit_claim_returns_to_audited(
        self, pool_conn: asyncpg.Connection
    ) -> None:
        website_id = await _seed_audited(pool_conn, "old", 400)
        await claim_reaudits(1, days=180)
        await pool_conn.execute(
            "UPDATE websites SET audit_claimed_at = now() - interval '3 hours' WHERE id = $1",
            website_id,
        )

        assert await release_stale_claims(120) == 1

        row = await pool_conn.fetchrow(
            "SELECT audit_status, score FROM websites WHERE id = $1", website_id
        )
        assert tuple(row) == ("audited", 42)

    async def test_stale_claim_of_a_failed_website_returns_to_failed(
        self, pool_conn: asyncpg.Connection
    ) -> None:
        # A website marked failed by its third failed audit in a row, claimed
        # again (as the dashboard's audit button does) by a worker that died.
        website_id = await _seed_audited(pool_conn, "dead", 400)
        await pool_conn.execute(
            "UPDATE websites SET audit_status = 'auditing', audit_attempts = 3,"
            " audit_claimed_at = now() - interval '3 hours' WHERE id = $1",
            website_id,
        )

        assert await release_stale_claims(120) == 1

        row = await pool_conn.fetchrow(
            "SELECT audit_status, score FROM websites WHERE id = $1", website_id
        )
        assert tuple(row) == ("failed", 42)

    async def test_stale_claim_of_a_website_never_audited_that_failed_3_times_returns_to_failed(
        self, pool_conn: asyncpg.Connection
    ) -> None:
        # claim_websites no longer takes a website with 3 failed audits, so
        # 'pending' would leave it waiting for an audit that never comes.
        website_id = await _seed_website(pool_conn, "never", audit_status="auditing")
        await pool_conn.execute(
            "UPDATE websites SET audit_attempts = 3,"
            " audit_claimed_at = now() - interval '3 hours' WHERE id = $1",
            website_id,
        )

        assert await release_stale_claims(120) == 1

        assert (await _website(pool_conn, website_id))["audit_status"] == "failed"

    async def test_limit_defaults_to_setting(
        self,
        pool_conn: asyncpg.Connection,
        claims: dict[str, int],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(settings, "claim_timeout_minutes", 5)

        assert await release_stale_claims() == 2

    async def test_released_website_can_be_claimed_again(
        self, pool_conn: asyncpg.Connection, claims: dict[str, int]
    ) -> None:
        await release_stale_claims(120)

        claimed = await claim_websites(5)

        assert [row["id"] for row in claimed] == [claims["stale_website"]]

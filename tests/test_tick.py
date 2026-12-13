"""Tests for the daily run (``agency_audit.loop.tick``).

Each test runs in a transaction that the ``pool_conn`` fixture (conftest.py)
rolls back at teardown, seeded with the canonical countries (active: ES, BE,
BG, RS; discovery ranks 1, 2, 3 and 32) and 20 BG cities. The audits run with
one worker, as the pool of ``pool_conn`` has one connection; the test of the
limit that the workers share runs three on a private database from
``fresh_db``. The audit is replaced: it marks the website ``audited``.  The
Overture source reads a local release directory (``tests/overture_helpers.py``),
and the STAC catalog names its latest release.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import AsyncMock, patch

import asyncpg
import pytest

from agency_audit import cities, sources
from agency_audit.config import settings
from agency_audit.loop.tick import run_tick
from agency_audit.places import PlaceRefresh, RebuildResult
from agency_audit.sources import OvertureSource, SourceRefresh, store_refresh
from agency_audit.urls import NO_OVERRIDES, website_key
from tests.db_helpers import insert_city, link_city
from tests.overture_helpers import OverturePlace, write_localities_release, write_places_release

RELEASE = "2026-11-18.0"
SOFIA = (23.3219, 42.6977)
"""The centre of the area of Sofia in the test cities."""


async def _audited(pool: asyncpg.Pool, website_id: int, url: str) -> str | None:
    """Stand-in for ``audit_and_store_website``: mark the website audited."""
    async with pool.acquire() as conn:
        await conn.execute("UPDATE websites SET audit_status = 'audited' WHERE id = $1", website_id)
    return None


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> None:
    # One worker: the pool of pool_conn has one connection.
    monkeypatch.setattr(settings, "audit_concurrency", 1)
    monkeypatch.setattr(settings, "daily_audit_limit", 100)
    monkeypatch.setattr(settings, "discovery_sources", [])


@pytest.fixture
def audit() -> Iterator[AsyncMock]:
    with patch(
        "agency_audit.loop.tick.audit_and_store_website", AsyncMock(side_effect=_audited)
    ) as mock:
        yield mock


def _agency(id: str, country: str = "BG", lng: float = SOFIA[0], lat: float = SOFIA[1]):
    return OverturePlace(
        id, lng, lat, f"Agency {id}", websites=(f"https://{id}-test.eu/",), country=country
    )


@pytest.fixture
def overture(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> AsyncMock:
    """Make Overture the discovery source, with release RELEASE in a local directory.

    The release holds three BG agencies (one outside every city) and one of BE.
    Returns the stand-in of the STAC catalog read.
    """
    write_places_release(
        tmp_path,
        RELEASE,
        [
            _agency("bg-a"),
            _agency("bg-b"),
            _agency("bg-rural", lng=24.0, lat=42.0),
            _agency("be-a", country="BE", lng=4.35, lat=50.85),
        ],
    )
    # The release has no city: a refresh keeps the cities of the test database.
    write_localities_release(tmp_path, RELEASE)
    monkeypatch.setattr(settings, "discovery_sources", ["overture"])
    monkeypatch.setitem(sources.SOURCES, "overture", lambda: OvertureSource(str(tmp_path)))
    latest = AsyncMock(return_value=RELEASE)
    monkeypatch.setattr(cities, "latest_release", latest)
    return latest


class _OtherSource:
    """A second discovery source: one release, and a refresh that finds no places."""

    RELEASE = "2026-12-01"
    name = "other"

    async def latest_release(self) -> str:
        return self.RELEASE

    async def refresh(self, conn: asyncpg.Connection, country: str, release: str) -> SourceRefresh:
        await store_refresh(conn, self.name, country, release, 0)
        return SourceRefresh(
            self.name, country, release, 0, PlaceRefresh(0, 0, 0, RebuildResult(0, 0, 0, 0, 0))
        )


async def _refreshed(conn: asyncpg.Connection, *countries: str) -> None:
    """Store RELEASE as the Overture release refreshed in *countries*."""
    for country in countries:
        await store_refresh(conn, "overture", country, RELEASE, 1)


async def _add_city(conn: asyncpg.Connection, country: str, slug: str, population: int) -> int:
    return await insert_city(conn, slug, population, country=country, label=slug)


async def _add_website(
    conn: asyncpg.Connection,
    name: str,
    country: str = "BG",
    audit_status: str = "pending",
    claimed_minutes_ago: int | None = None,
) -> int:
    """Insert a website linked to the largest city of *country*; return its id."""
    if not await conn.fetchval("SELECT 1 FROM cities WHERE country = $1", country):
        await _add_city(conn, country, f"{country.lower()}-city", 100_000)
    url = f"https://{name}-example.com/"
    website_id: int = await conn.fetchval(
        "INSERT INTO websites (url, url_key, label, audit_status, audit_claimed_at) "
        "VALUES ($1, $2, $3, $4, now() - make_interval(mins => $5)) RETURNING id",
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


async def _audit_status(conn: asyncpg.Connection, website_id: int) -> str:
    status: str = await conn.fetchval("SELECT audit_status FROM websites WHERE id = $1", website_id)
    return status


class TestAudit:
    async def test_audit_limit_is_respected(
        self,
        fresh_db: asyncpg.Connection,
        audit: AsyncMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The workers share the limit."""
        monkeypatch.setattr(settings, "audit_concurrency", 3)
        monkeypatch.setattr(settings, "daily_audit_limit", 4)
        for n in range(10):
            await _add_website(fresh_db, f"site{n}")

        result = await run_tick()

        assert audit.await_count == 4
        assert result.audited == 4
        assert (
            await fresh_db.fetchval("SELECT count(*) FROM websites WHERE audit_status = 'pending'")
            == 6
        )

    async def test_audits_follow_discovery_rank(
        self, pool_conn: asyncpg.Connection, audit: AsyncMock
    ) -> None:
        rs = await _add_website(pool_conn, "rs", country="RS")
        bg = await _add_website(pool_conn, "bg", country="BG")
        es = await _add_website(pool_conn, "es", country="ES")

        await run_tick(audit_limit=2)

        assert await _audit_status(pool_conn, es) == "audited"
        assert await _audit_status(pool_conn, bg) == "audited"
        assert await _audit_status(pool_conn, rs) == "pending"

    async def test_failed_audits_are_counted(self, pool_conn: asyncpg.Connection) -> None:
        await _add_website(pool_conn, "ok")
        await _add_website(pool_conn, "broken")

        async def _audit(pool: asyncpg.Pool, website_id: int, url: str) -> str | None:
            if "broken" in url:
                await pool.execute(
                    "UPDATE websites SET audit_status = 'failed' WHERE id = $1", website_id
                )
                return "boom"
            return await _audited(pool, website_id, url)

        with patch("agency_audit.loop.tick.audit_and_store_website", _audit):
            result = await run_tick()

        assert (result.audited, result.failed) == (1, 1)

    async def test_stale_claims_are_released_and_audited(
        self, pool_conn: asyncpg.Connection, audit: AsyncMock
    ) -> None:
        stale = await _add_website(
            pool_conn, "stale", audit_status="auditing", claimed_minutes_ago=600
        )

        result = await run_tick()

        assert result.released_websites == 1
        assert await _audit_status(pool_conn, stale) == "audited"

    async def test_locked_countries_are_never_audited(
        self, pool_conn: asyncpg.Connection, audit: AsyncMock
    ) -> None:
        locked = await _add_website(pool_conn, "de", country="DE")

        await run_tick()

        audit.assert_not_awaited()
        assert await _audit_status(pool_conn, locked) == "pending"

    async def test_websites_without_a_city_come_after_those_with_one(
        self, pool_conn: asyncpg.Connection, audit: AsyncMock
    ) -> None:
        rural = await pool_conn.fetchval(
            "INSERT INTO websites (url, url_key, label)"
            " VALUES ('https://rural-example.com/', 'rural-example.com', 'rural') RETURNING id"
        )
        await pool_conn.execute(
            "INSERT INTO places (source, source_id, url, url_key, country)"
            " VALUES ('overture', 'rural', 'https://rural-example.com/', 'rural-example.com', 'BG')"
        )
        varna = await _add_website(pool_conn, "varna")
        await pool_conn.execute(
            "UPDATE places SET city_id = (SELECT id FROM cities WHERE slug = 'varna')"
            " WHERE url_key = 'varna-example.com'"
        )
        sofia = await _add_website(pool_conn, "sofia")

        await run_tick(audit_limit=2)

        assert await _audit_status(pool_conn, sofia) == "audited"
        assert await _audit_status(pool_conn, varna) == "audited"
        assert await _audit_status(pool_conn, rural) == "pending"

        await run_tick(audit_limit=2)

        assert await _audit_status(pool_conn, rural) == "audited"

    async def test_website_with_a_phorge_task_and_no_place_stays_queued(
        self, pool_conn: asyncpg.Connection, audit: AsyncMock
    ) -> None:
        linked = await pool_conn.fetchval(
            "INSERT INTO websites (url, url_key, label, phorge_task_id)"
            " VALUES ('https://gone-example.com/', 'gone-example.com', 'gone', 12) RETURNING id"
        )

        await run_tick()

        assert await _audit_status(pool_conn, linked) == "audited"


class TestRefresh:
    async def test_the_active_country_refreshed_the_longest_ago_is_refreshed(
        self, pool_conn: asyncpg.Connection, audit: AsyncMock, overture: AsyncMock
    ) -> None:
        # ES and BG have an older release; ES has the lower rank, BG the older refresh.
        await _refreshed(pool_conn, "BE", "RS")
        await store_refresh(pool_conn, "overture", "ES", "2026-10-21.0", 1)
        await store_refresh(pool_conn, "overture", "BG", "2026-10-21.0", 1)
        await pool_conn.execute(
            "UPDATE place_refreshes SET refreshed_at = now() - interval '30 days'"
            " WHERE country = 'BG'"
        )

        result = await run_tick()

        overture.assert_awaited_once()
        assert (result.source, result.country, result.release) == ("overture", "BG", RELEASE)
        assert result.refresh is not None
        assert result.refresh.found == 3
        assert result.refresh_error is None
        places = await pool_conn.fetch(
            "SELECT source_id, country, city_id IS NOT NULL AS in_city FROM places ORDER BY 1"
        )
        assert [tuple(p) for p in places] == [
            ("bg-a", "BG", True),
            ("bg-b", "BG", True),
            ("bg-rural", "BG", False),
        ]
        assert (
            await pool_conn.fetchval("SELECT release FROM place_refreshes WHERE country = 'BG'")
            == RELEASE
        )
        # The websites found are audited by the same run.
        assert result.audited == 3

    async def test_a_country_never_refreshed_is_due(
        self, pool_conn: asyncpg.Connection, audit: AsyncMock, overture: AsyncMock
    ) -> None:
        await _refreshed(pool_conn, "ES")
        await insert_city(pool_conn, "brussels", 1_200_000, country="BE", lng=4.35, lat=50.85)

        result = await run_tick()

        assert result.country == "BE"
        assert await pool_conn.fetchval("SELECT count(*) FROM places WHERE country = 'BE'") == 1

    async def test_only_audits_when_every_active_country_has_the_latest_release(
        self, pool_conn: asyncpg.Connection, audit: AsyncMock, overture: AsyncMock
    ) -> None:
        await _refreshed(pool_conn, "ES", "BE", "BG", "RS")
        site = await _add_website(pool_conn, "site")

        result = await run_tick()

        assert (result.country, result.refresh, result.refresh_error) == (None, None, None)
        assert await _audit_status(pool_conn, site) == "audited"
        assert not await pool_conn.fetchval("SELECT count(*) FROM places WHERE source = 'overture'")
        assert result.summary() == "Tick: 1 audited, 0 failed, no refresh due"

    async def test_locked_countries_are_never_refreshed(
        self, pool_conn: asyncpg.Connection, audit: AsyncMock, overture: AsyncMock
    ) -> None:
        await _refreshed(pool_conn, "ES", "BE", "BG", "RS")

        result = await run_tick()

        assert result.country is None
        assert not await pool_conn.fetchval(
            "SELECT count(*) FROM place_refreshes WHERE country = 'DE'"
        )

    async def test_a_newer_release_deletes_the_places_not_found(
        self, pool_conn: asyncpg.Connection, audit: AsyncMock, overture: AsyncMock
    ) -> None:
        await _refreshed(pool_conn, "ES", "BE", "RS")
        await store_refresh(pool_conn, "overture", "BG", "2026-10-21.0", 1)
        await pool_conn.execute(
            "INSERT INTO places (source, source_id, url, url_key, country)"
            " VALUES ('overture', 'bg-closed', 'https://closed-example.com/',"
            " 'closed-example.com', 'BG')"
        )
        await pool_conn.execute(
            "INSERT INTO websites (url, url_key, label)"
            " VALUES ('https://closed-example.com/', 'closed-example.com', 'closed')"
        )

        result = await run_tick()

        assert result.refresh is not None
        assert result.refresh.places.deleted == 1
        assert result.refresh.places.websites.websites_deleted == 1
        assert not await pool_conn.fetchval(
            "SELECT count(*) FROM websites WHERE url_key = 'closed-example.com'"
        )

    async def test_failed_refresh_changes_nothing_and_audits_go_on(
        self,
        pool_conn: asyncpg.Connection,
        audit: AsyncMock,
        overture: AsyncMock,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        monkeypatch.setitem(
            sources.SOURCES, "overture", lambda: OvertureSource(str(tmp_path / "missing"))
        )
        await insert_city(pool_conn, "madrid", 3_300_000, country="ES", lng=-3.70, lat=40.42)
        site = await _add_website(pool_conn, "site")

        result = await run_tick()

        assert (result.country, result.refresh) == ("ES", None)
        assert result.refresh_error is not None
        assert result.summary().startswith(
            f"Tick: 1 audited, 0 failed, refresh of ES from overture {RELEASE} failed: "
        )
        assert await _audit_status(pool_conn, site) == "audited"
        assert not await pool_conn.fetchval("SELECT count(*) FROM place_refreshes")
        failure = await pool_conn.fetchrow(
            "SELECT source, country, release, error FROM place_refresh_failures"
        )
        assert tuple(failure) == ("overture", "ES", RELEASE, result.refresh_error)

    async def test_audits_go_on_when_the_failure_cannot_be_stored(
        self,
        pool_conn: asyncpg.Connection,
        audit: AsyncMock,
        overture: AsyncMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # ES has no cities, so its refresh fails; then the database goes away.
        site = await _add_website(pool_conn, "site")
        lost = AsyncMock(side_effect=OSError("connection lost"))

        with (
            patch("agency_audit.sources.store_failure", lost),
            caplog.at_level(logging.ERROR, logger="agency_audit.sources"),
        ):
            result = await run_tick()

        lost.assert_awaited_once()
        assert (result.country, result.refresh) == ("ES", None)
        assert result.refresh_error is not None
        assert "ES has no cities" in result.refresh_error
        assert "The failed overture refresh of ES could not be stored" in caplog.text
        assert await _audit_status(pool_conn, site) == "audited"
        summary = await pool_conn.fetchval("SELECT summary FROM audit_log WHERE run_type = 'tick'")
        assert result.summary() in summary

    async def test_a_failing_country_does_not_hold_up_the_next(
        self, pool_conn: asyncpg.Connection, audit: AsyncMock, overture: AsyncMock
    ) -> None:
        # ES has no cities, so its refresh fails; BE is due after it.
        await insert_city(pool_conn, "brussels", 1_200_000, country="BE", lng=4.35, lat=50.85)

        first = await run_tick()
        second = await run_tick()

        assert (first.country, first.refresh) == ("ES", None)
        assert first.refresh_error is not None
        assert "ES has no cities" in first.refresh_error
        assert second.country == "BE"
        assert second.refresh is not None
        assert second.refresh.found == 1
        assert await pool_conn.fetchval("SELECT count(*) FROM place_refresh_failures") == 1

    async def test_a_due_country_of_one_source_does_not_hold_up_another_source(
        self,
        pool_conn: asyncpg.Connection,
        audit: AsyncMock,
        overture: AsyncMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(settings, "discovery_sources", ["overture", "other"])
        monkeypatch.setitem(sources.SOURCES, "other", _OtherSource)
        # Overture has a newer release for ES; the other source refreshed BG longer ago.
        await _refreshed(pool_conn, "BE", "BG", "RS")
        await store_refresh(pool_conn, "overture", "ES", "2026-10-21.0", 1)
        for country in ("ES", "BE", "RS"):
            await store_refresh(pool_conn, "other", country, _OtherSource.RELEASE, 0)
        await store_refresh(pool_conn, "other", "BG", "2026-11-01", 0)
        await pool_conn.execute(
            "UPDATE place_refreshes SET refreshed_at = now() - interval '30 days'"
            " WHERE source = 'other' AND country = 'BG'"
        )

        first = await run_tick()
        second = await run_tick()

        assert (first.source, first.country, first.release) == ("other", "BG", "2026-12-01")
        assert first.refresh is not None
        assert (second.source, second.country) == ("overture", "ES")

    async def test_unreadable_catalog_skips_the_refresh(
        self, pool_conn: asyncpg.Connection, audit: AsyncMock, overture: AsyncMock
    ) -> None:
        overture.side_effect = RuntimeError("catalog down")
        site = await _add_website(pool_conn, "site")

        result = await run_tick()

        assert result.country is None
        assert result.refresh_error == "latest overture release unknown: catalog down"
        assert await _audit_status(pool_conn, site) == "audited"

    async def test_unknown_source_is_skipped(
        self,
        pool_conn: asyncpg.Connection,
        audit: AsyncMock,
        overture: AsyncMock,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setattr(settings, "discovery_sources", ["osm-missing", "overture"])
        await _refreshed(pool_conn, "ES")

        with caplog.at_level(logging.WARNING, logger="agency_audit.sources"):
            result = await run_tick()

        assert result.country == "BE"
        assert "'osm-missing' is not available" in caplog.text


class TestLog:
    async def test_summary_is_written_to_audit_log(
        self, pool_conn: asyncpg.Connection, audit: AsyncMock, overture: AsyncMock
    ) -> None:
        await _refreshed(pool_conn, "ES", "BE")

        result = await run_tick()

        row = await pool_conn.fetchrow(
            "SELECT run_type, country, items_processed, items_succeeded, items_failed, summary "
            "FROM audit_log"
        )
        assert row["run_type"] == "tick"
        assert row["country"] == "BG"
        assert (row["items_processed"], row["items_succeeded"], row["items_failed"]) == (4, 4, 0)
        assert result.summary() == (
            f"Tick: 3 audited, 0 failed, refreshed BG from overture {RELEASE}: 3 places,"
            " 3 new, 0 deleted; websites 3 created, 0 deleted"
        )
        assert result.summary() in row["summary"]

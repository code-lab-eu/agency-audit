"""Tests for the operational loop module.

Tests cover: QC checks, re-audits, retry logic, progress tracking,
and orchestrator integration.

Each database-backed test runs in a transaction that the ``pool_conn`` fixture
(conftest.py) rolls back at teardown: the canonical countries + 20 BG cities
are present and the mutable tables start empty.  ``get_pool()`` returns a pool
over the test's connection, so production functions that use it (QC, reaudit,
orchestrator) see only the data the test seeds — no manual cleanup, no prefix
filtering, and exact-count assertions are safe.  A test whose code needs
several connections at once uses ``fresh_db``, a private database.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from unittest.mock import AsyncMock, patch

import asyncpg
import pytest

from agency_audit.config import settings
from agency_audit.urls import NO_OVERRIDES, website_key
from tests.db_helpers import insert_city, link_city

# ──────────────────────────────────────────────────────────────────────
# Test data helpers
# ──────────────────────────────────────────────────────────────────────

TEST_COUNTRY = "XB"  # Non-existent ISO code — walled-off test-only country


def _test_url(name: str) -> str:
    """The URL of the test website *name*; each name is its own registrable domain."""
    return f"https://test-loop-{name}-example.com/"


@pytest.fixture
async def seed_test_country(pool_conn: asyncpg.Connection) -> None:
    """Ensure the XB test country and its city exist."""
    await _seed_test_country(pool_conn)


async def _seed_test_country(conn: asyncpg.Connection) -> None:
    await conn.execute(
        "INSERT INTO countries (iso, label, slug, active, discovery_rank) "
        "VALUES ($1, 'Testland', 'testland', false, 101) "
        "ON CONFLICT (iso) DO NOTHING",
        TEST_COUNTRY,
    )
    await insert_city(conn, "test-city", 1000, country=TEST_COUNTRY, label="Test City")


async def _seed_website(
    conn: asyncpg.Connection,
    url_suffix: str = "001",
    country: str = TEST_COUNTRY,
    **overrides,
) -> dict:
    """Insert a test website linked to the first city in *country* and return its row.

    Writes directly on *conn*, the connection that ``get_pool()`` gives the
    production functions.
    """
    url = _test_url(url_suffix)
    defaults: dict = {
        "url": url,
        "score": 0,
        "audit_status": "pending",
        "audit_attempts": 0,
    }
    defaults.update(overrides)
    defaults["url"] = url  # URL always has the prefix

    website_id = await conn.fetchval(
        """INSERT INTO websites (url, url_key, label, score, audit_status,
                                 audit_attempts, audit_last_error,
                                 needs_review, review_reason,
                                 last_audited_at)
           VALUES ($1, $10, $2, $3, $4, $5, $6, $7, $8,
                   coalesce($9, CASE WHEN $4 = 'audited' THEN now() END))
           ON CONFLICT (url_key) DO UPDATE
           SET score = $3, audit_status = $4,
               audit_attempts = $5, audit_last_error = $6,
               needs_review = $7, review_reason = $8,
               last_audited_at = coalesce($9, CASE WHEN $4 = 'audited' THEN now() END)
           RETURNING id""",
        defaults["url"],
        defaults.get("label", f"Test Agency {url_suffix}"),
        defaults["score"],
        defaults["audit_status"],
        defaults["audit_attempts"],
        defaults.get("audit_last_error"),
        defaults.get("needs_review", False),
        defaults.get("review_reason"),
        defaults.get("last_audited_at"),
        website_key(defaults["url"], rules=NO_OVERRIDES),
    )

    # Link to the first city in the requested country
    city_id = await conn.fetchval(
        "SELECT id FROM cities WHERE country = $1 ORDER BY id LIMIT 1", country
    )
    await link_city(conn, website_id, city_id)

    return {"id": website_id, "url": url, "city_id": city_id}


# ──────────────────────────────────────────────────────────────────────
# Retry tests
# ──────────────────────────────────────────────────────────────────────


class TestRetry:
    """Tests for retry logic with exponential backoff."""

    async def test_retry_succeeds_first_attempt(self):
        """Retry should return the result on first success."""
        from agency_audit.loop.retry import retry

        call_count = 0

        async def success_func():
            nonlocal call_count
            call_count += 1
            return "ok"

        result = await retry(success_func, max_attempts=3)
        assert result == "ok"
        assert call_count == 1

    async def test_retry_succeeds_after_failures(self):
        """Retry should succeed after transient failures."""
        from agency_audit.loop.retry import retry

        call_count = 0

        async def flaky_func():
            nonlocal call_count
            call_count += 1
            if call_count < 3:
                raise ValueError("transient error")
            return "recovered"

        result = await retry(flaky_func, max_attempts=5, base_delay=0.01)
        assert result == "recovered"
        assert call_count == 3

    async def test_retry_exhausted(self):
        """Retry should raise the last exception after exhausting attempts."""
        from agency_audit.loop.retry import retry

        async def always_fails():
            raise RuntimeError("always failing")

        with pytest.raises(RuntimeError, match="always failing"):
            await retry(always_fails, max_attempts=3, base_delay=0.01)

    async def test_retry_non_retryable_exception(self):
        """Non-retryable exceptions should propagate immediately."""
        from agency_audit.loop.retry import retry

        async def raises_type_error():
            raise TypeError("not retryable")

        with pytest.raises(TypeError, match="not retryable"):
            await retry(
                raises_type_error,
                max_attempts=3,
                base_delay=0.01,
                retryable_exceptions=(ValueError,),
            )

    async def test_retry_backoff_increases(self):
        """Retry delays should increase with each attempt."""
        from agency_audit.loop.retry import retry

        call_count = 0

        async def fails_twice():
            nonlocal call_count
            call_count += 1
            if call_count < 3:
                raise ValueError("fail")
            return "ok"

        import time

        start = time.monotonic()
        result = await retry(fails_twice, max_attempts=3, base_delay=0.05, backoff_factor=2.0)
        elapsed = time.monotonic() - start

        assert result == "ok"
        # With base_delay=0.05, backoff=2x: delays = 0.05, 0.10 = 0.15s minimum
        assert elapsed >= 0.10  # at least two delays

    async def test_mark_failed_website_updates_status(
        self, pool_conn: asyncpg.Connection, seed_test_country: None
    ):
        """mark_failed_website should update website status to 'failed' in real DB."""
        from agency_audit.loop.retry import mark_failed_website

        ws = await _seed_website(pool_conn, "mark-fail", audit_attempts=1, audit_last_error=None)

        await mark_failed_website(ws["id"], "test error message")

        row = await pool_conn.fetchrow(
            "SELECT audit_status, audit_last_error, audit_attempts,"
            " audit_failed_at > now() - interval '1 minute' AS failed_now"
            " FROM websites WHERE id = $1",
            ws["id"],
        )
        assert row["audit_status"] == "failed"
        assert row["audit_last_error"] == "test error message"
        assert row["failed_now"]
        # audit_attempts was 1, should now be 2 (incremented)
        assert row["audit_attempts"] == 2

    async def test_mark_failed_website_audit_log_joins_cities(
        self, pool_conn: asyncpg.Connection, seed_test_country: None
    ):
        """audit_log INSERT must resolve country via cities JOIN, not website_cities."""
        from agency_audit.loop.retry import mark_failed_website

        ws = await _seed_website(pool_conn, "audit-log-join")

        await mark_failed_website(ws["id"], "test network timeout")

        # The audit_log row should have country resolved via JOIN through cities
        log_row = await pool_conn.fetchrow(
            "SELECT country, run_type, error FROM audit_log "
            "WHERE error = $1 ORDER BY id DESC LIMIT 1",
            "test network timeout",
        )
        assert log_row is not None, "Expected an audit_log row to be inserted"
        assert log_row["country"] == TEST_COUNTRY, (
            f"Country should be '{TEST_COUNTRY}' (resolved via cities JOIN), "
            f"got: {log_row['country']}"
        )
        assert log_row["run_type"] == "audit"


async def test_audit_without_end_is_stopped_and_stored_as_failed(
    pool_conn: asyncpg.Connection, seed_test_country: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One website must not keep a tick from ending: its worker goes on with the next."""
    from agency_audit.db import get_pool
    from agency_audit.loop.audits import audit_and_store_website

    async def _endless(url: str) -> None:
        await asyncio.Event().wait()

    website = await _seed_website(pool_conn, "endless", audit_status="auditing")
    monkeypatch.setattr(settings, "audit_max_seconds", 0.05)
    monkeypatch.setattr("agency_audit.loop.audits.audit_website", _endless)

    async with asyncio.timeout(10):
        error = await audit_and_store_website(await get_pool(), website["id"], _test_url("endless"))

    row = await pool_conn.fetchrow(
        "SELECT audit_status, audit_last_error, audit_attempts FROM websites WHERE id = $1",
        website["id"],
    )
    assert error == "The audit did not end within 0.05 seconds"
    assert tuple(row) == ("failed", error, 1)


# ──────────────────────────────────────────────────────────────────────
# QC tests
# ──────────────────────────────────────────────────────────────────────


class TestQC:
    """Tests for quality control checks."""

    async def test_flag_suspicious_scores_empty(
        self, pool_conn: asyncpg.Connection, seed_test_country: None
    ):
        """flag_suspicious_scores should find nothing on a pristine database."""
        from agency_audit.loop.qc import flag_suspicious_scores

        findings = await flag_suspicious_scores(country=TEST_COUNTRY)
        # Pristine per-test database — no test-owned data exists yet.
        assert findings == [], f"Should not flag any websites, got: {findings}"

    async def test_flag_suspicious_scores_found(
        self, pool_conn: asyncpg.Connection, seed_test_country: None
    ):
        """flag_suspicious_scores should detect scores of 0 and 100."""
        from agency_audit.loop.qc import flag_suspicious_scores

        # Seed two websites with suspicious scores
        ws_zero = await _seed_website(pool_conn, "zero", score=0, audit_status="audited")
        ws_hundred = await _seed_website(pool_conn, "hundred", score=100, audit_status="audited")

        findings = await flag_suspicious_scores(country=TEST_COUNTRY)

        assert len(findings) == 2, f"Expected exactly 2 findings, got: {findings}"
        finding_ids = {f.website_id for f in findings}
        assert ws_zero["id"] in finding_ids
        assert ws_hundred["id"] in finding_ids

        # Verify DB was updated
        zero_row = await pool_conn.fetchrow(
            "SELECT needs_review, review_reason, qc_checks FROM websites WHERE id = $1",
            ws_zero["id"],
        )
        assert zero_row["needs_review"] is True
        assert "score 0" in zero_row["review_reason"].lower()

        hundred_row = await pool_conn.fetchrow(
            "SELECT needs_review, review_reason, qc_checks FROM websites WHERE id = $1",
            ws_hundred["id"],
        )
        assert hundred_row["needs_review"] is True
        assert "score 100" in hundred_row["review_reason"].lower()

    async def test_genuine_multi_signal_100_not_flagged(
        self, pool_conn: asyncpg.Connection, seed_test_country: None
    ):
        """A score 100 backed by many positive signals should NOT be flagged.

        A full audit yields ~10 positive scoring factors.  The suspicious-score
        check should skip such sites so QA effort focuses on hollow 100s.
        """
        from agency_audit.loop.qc import MIN_POSITIVE_SIGNALS, flag_suspicious_scores

        # Rich breakdown: 3 signals *above* the threshold so both branches are tested.
        rich_signals = MIN_POSITIVE_SIGNALS + 3
        rich_breakdown = {f"signal_{i}": 20 for i in range(rich_signals)}

        ws = await _seed_website(pool_conn, "rich-100", score=100, audit_status="audited")
        await pool_conn.execute(
            "UPDATE websites SET audit_data = $1::jsonb WHERE id = $2",
            json.dumps({"score_breakdown": rich_breakdown}),
            ws["id"],
        )

        findings = await flag_suspicious_scores(country=TEST_COUNTRY)
        finding_ids = {f.website_id for f in findings}
        assert ws["id"] not in finding_ids, (
            f"Genuine 100 ({rich_signals} positive signals) should NOT be flagged"
        )

    async def test_hollow_100_still_flagged(
        self, pool_conn: asyncpg.Connection, seed_test_country: None
    ):
        """A score 100 with too few positive signals SHOULD be flagged."""
        from agency_audit.loop.qc import flag_suspicious_scores

        # Sparse breakdown — below the threshold.
        sparse_breakdown = {"robots_allows": 20, "ssl_valid": 5}

        ws = await _seed_website(pool_conn, "sparse-100", score=100, audit_status="audited")
        await pool_conn.execute(
            "UPDATE websites SET audit_data = $1::jsonb WHERE id = $2",
            json.dumps({"score_breakdown": sparse_breakdown}),
            ws["id"],
        )

        findings = await flag_suspicious_scores(country=TEST_COUNTRY)
        finding_ids = {f.website_id for f in findings}
        assert ws["id"] in finding_ids, (
            f"Hollow 100 (only {len(sparse_breakdown)} positive signals) should be flagged"
        )

    async def test_score_100_empty_breakdown_still_flagged(
        self, pool_conn: asyncpg.Connection, seed_test_country: None
    ):
        """A score 100 with an empty score_breakdown SHOULD be flagged."""
        from agency_audit.loop.qc import flag_suspicious_scores

        ws = await _seed_website(pool_conn, "empty-bd-100", score=100, audit_status="audited")
        # audit_data defaults to '{}'::jsonb, which means score_breakdown is absent.
        # But let's be explicit.
        await pool_conn.execute(
            "UPDATE websites SET audit_data = '{\"score_breakdown\": {}}'::jsonb WHERE id = $1",
            ws["id"],
        )

        findings = await flag_suspicious_scores(country=TEST_COUNTRY)
        finding_ids = {f.website_id for f in findings}
        assert ws["id"] in finding_ids, "100 with empty score_breakdown should be flagged"

    async def test_detect_duplicates_empty(
        self, pool_conn: asyncpg.Connection, seed_test_country: None
    ):
        """detect_duplicates should find nothing on a pristine database."""
        from agency_audit.loop.qc import detect_duplicates

        findings = await detect_duplicates(country=TEST_COUNTRY)
        # Pristine per-test database — no websites to flag.
        assert findings == []

    async def test_detect_duplicates_found(
        self, pool_conn: asyncpg.Connection, seed_test_country: None
    ):
        """detect_duplicates should flag a domain appearing in multiple cities."""
        from agency_audit.loop.qc import detect_duplicates

        # Insert second test city
        city2_id = await insert_city(
            pool_conn, "test-city-2", 2000, country=TEST_COUNTRY, label="Test City 2"
        )
        url = _test_url("duplicate-agency")
        wid = await pool_conn.fetchval(
            """INSERT INTO websites (url, url_key, label, audit_status, last_audited_at)
               VALUES ($1, $2, 'Dup Agency', 'audited', now())
               ON CONFLICT (url_key) DO UPDATE
               SET audit_status = 'audited', last_audited_at = now()
               RETURNING id""",
            url,
            website_key(url, rules=NO_OVERRIDES),
        )
        # Get the first test city ID
        city1_id = await pool_conn.fetchval(
            "SELECT id FROM cities WHERE country = $1 AND slug = 'test-city'",
            TEST_COUNTRY,
        )
        # Link to both test cities
        await link_city(pool_conn, wid, city1_id)
        await link_city(pool_conn, wid, city2_id)

        findings = await detect_duplicates(country=TEST_COUNTRY)

        assert len(findings) == 1, f"Expected exactly 1 finding, got: {findings}"
        assert findings[0].url == url
        assert findings[0].severity == "info"
        assert findings[0].reason.startswith("Same website in 2 cities: ")

        # Verify DB was updated with needs_review
        row = await pool_conn.fetchrow(
            "SELECT needs_review, review_reason FROM websites WHERE id = $1", wid
        )
        assert row["needs_review"] is True

    async def test_detect_duplicates_skips_single_city(
        self, pool_conn: asyncpg.Connection, seed_test_country: None
    ):
        """A website in only one city should NOT be flagged as duplicate."""
        from agency_audit.loop.qc import detect_duplicates

        # Single-city website (linked to just one city in the test country)
        await _seed_website(pool_conn, "single-city", audit_status="audited")

        findings = await detect_duplicates(country=TEST_COUNTRY)

        # Pristine database — only our single-city website exists, so no duplicates.
        assert findings == []


# ──────────────────────────────────────────────────────────────────────
# Re-audit tests
# ──────────────────────────────────────────────────────────────────────


class TestReaudit:
    """Tests for the re-audits (``agency_audit.loop.reaudit``)."""

    @pytest.fixture
    def audit(self) -> Iterator[AsyncMock]:
        """Replace the audit: mark the website audited now."""

        async def _audited(pool: asyncpg.Pool, website_id: int, url: str) -> str | None:
            await pool.execute(
                "UPDATE websites SET audit_status = 'audited', score = 90,"
                " last_audited_at = now() WHERE id = $1",
                website_id,
            )
            return None

        with patch(
            "agency_audit.loop.audits.audit_and_store_website",
            AsyncMock(side_effect=_audited),
        ) as mock:
            yield mock

    async def test_get_reaudit_queue_empty(
        self, pool_conn: asyncpg.Connection, seed_test_country: None
    ):
        """get_reaudit_queue should return empty list on a pristine database."""
        from agency_audit.loop.reaudit import get_reaudit_queue

        queue = await get_reaudit_queue(country=TEST_COUNTRY)
        # Pristine per-test database — no audited websites exist.
        assert queue == []

    async def test_run_reaudits_empty(
        self, pool_conn: asyncpg.Connection, seed_test_country: None, audit: AsyncMock
    ):
        """run_reaudits finds nothing to re-audit on a pristine database, and logs the run."""
        from agency_audit.loop.reaudit import run_reaudits

        result = await run_reaudits(limit=10, country=TEST_COUNTRY, concurrency=1)

        assert result == {"succeeded": 0, "failed": 0}
        audit.assert_not_awaited()
        row = await pool_conn.fetchrow(
            "SELECT country, items_processed FROM audit_log WHERE run_type = 'reaudit'"
        )
        assert tuple(row) == (TEST_COUNTRY, 0)

    async def test_run_reaudits_without_a_country_reaudits_every_country(
        self, pool_conn: asyncpg.Connection, seed_test_country: None, audit: AsyncMock
    ):
        """run_reaudits without a country re-audits the due websites of all countries."""
        from datetime import UTC, datetime, timedelta

        from agency_audit.loop.reaudit import run_reaudits

        old_date = datetime.now(UTC) - timedelta(days=400)
        ids = {
            (
                await _seed_website(
                    pool_conn,
                    f"all-{country.lower()}",
                    country=country,
                    audit_status="audited",
                    last_audited_at=old_date,
                )
            )["id"]
            for country in (TEST_COUNTRY, "BG")
        }

        result = await run_reaudits(limit=10, interval_days=180, concurrency=1)

        assert result == {"succeeded": 2, "failed": 0}
        assert {call.args[1] for call in audit.await_args_list} == ids
        row = await pool_conn.fetchrow(
            "SELECT country, items_processed FROM audit_log WHERE run_type = 'reaudit'"
        )
        assert tuple(row) == (None, 2)

    async def test_run_reaudits_reaudits_overdue_without_making_it_pending(
        self, pool_conn: asyncpg.Connection, seed_test_country: None
    ):
        """run_reaudits claims a website audited long ago and audits it again."""
        from datetime import UTC, datetime, timedelta

        from agency_audit.loop.reaudit import run_reaudits

        old_date = datetime.now(UTC) - timedelta(days=45)
        ws = await _seed_website(
            pool_conn, "overdue", audit_status="audited", score=75, last_audited_at=old_date
        )
        seen: list[tuple[str, int, datetime]] = []

        async def _audit(pool: asyncpg.Pool, website_id: int, url: str) -> str | None:
            row = await pool.fetchrow(
                "SELECT audit_status, score, last_audited_at FROM websites WHERE id = $1",
                website_id,
            )
            seen.append(tuple(row))
            await pool.execute(
                "UPDATE websites SET audit_status = 'audited', last_audited_at = now()"
                " WHERE id = $1",
                website_id,
            )
            return None

        with patch("agency_audit.loop.audits.audit_and_store_website", _audit):
            result = await run_reaudits(
                limit=10, country=TEST_COUNTRY, interval_days=30, concurrency=1
            )

        assert result == {"succeeded": 1, "failed": 0}
        # The claim keeps the previous result until the audit overwrites it.
        assert seen == [("auditing", 75, old_date)]
        row = await pool_conn.fetchrow(
            "SELECT audit_status, last_audited_at > $2 AS newer FROM websites WHERE id = $1",
            ws["id"],
            old_date,
        )
        assert tuple(row) == ("audited", True)
        log = await pool_conn.fetchrow(
            "SELECT items_processed, items_succeeded, items_failed, summary"
            " FROM audit_log WHERE run_type = 'reaudit'"
        )
        assert (log["items_processed"], log["items_succeeded"], log["items_failed"]) == (1, 1, 0)
        assert json.loads(log["summary"])["interval_days"] == 30

    async def test_interval_defaults_to_the_setting(
        self,
        pool_conn: asyncpg.Connection,
        seed_test_country: None,
        audit: AsyncMock,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """Without an interval, a website is due after AGENCY_AUDIT_REAUDIT_DAYS."""
        from datetime import UTC, datetime, timedelta

        from agency_audit.loop.reaudit import get_reaudit_queue, run_reaudits

        monkeypatch.setattr(settings, "reaudit_days", 180)
        await _seed_website(
            pool_conn,
            "recent",
            audit_status="audited",
            last_audited_at=datetime.now(UTC) - timedelta(days=45),
        )
        due = await _seed_website(
            pool_conn,
            "due",
            audit_status="audited",
            last_audited_at=datetime.now(UTC) - timedelta(days=200),
        )

        assert [w["id"] for w in await get_reaudit_queue(country=TEST_COUNTRY)] == [due["id"]]
        result = await run_reaudits(limit=10, country=TEST_COUNTRY, concurrency=1)

        assert result == {"succeeded": 1, "failed": 0}
        assert [call.args[1] for call in audit.await_args_list] == [due["id"]]

    async def test_run_reaudits_respects_the_limit(
        self, pool_conn: asyncpg.Connection, seed_test_country: None, audit: AsyncMock
    ):
        """run_reaudits re-audits at most *limit* websites, the oldest audit first."""
        from datetime import UTC, datetime, timedelta

        from agency_audit.loop.reaudit import run_reaudits

        now = datetime.now(UTC)
        ids = [
            (
                await _seed_website(
                    pool_conn,
                    f"site{days}",
                    audit_status="audited",
                    last_audited_at=now - timedelta(days=days),
                )
            )["id"]
            for days in (200, 400, 300)
        ]

        result = await run_reaudits(limit=2, country=TEST_COUNTRY, interval_days=30, concurrency=1)

        assert result == {"succeeded": 2, "failed": 0}
        assert [call.args[1] for call in audit.await_args_list] == [ids[1], ids[2]]

    async def test_run_reaudits_deduplicates_multi_city_website(
        self, pool_conn: asyncpg.Connection, seed_test_country: None, audit: AsyncMock
    ):
        """A website linked to two cities in the same country is re-audited once."""
        from datetime import UTC, datetime, timedelta

        from agency_audit.loop.reaudit import run_reaudits

        # Insert second test city
        await insert_city(pool_conn, "test-city-2", 2000, country=TEST_COUNTRY, label="Test City 2")
        old_date = datetime.now(UTC) - timedelta(days=45)
        url = _test_url("multi-city-agency")
        wid = await pool_conn.fetchval(
            """INSERT INTO websites (url, url_key, label, score, audit_status, last_audited_at)
               VALUES ($1, $3, 'Multi-City Agency', 80, 'audited', $2)
               RETURNING id""",
            url,
            old_date,
            website_key(url, rules=NO_OVERRIDES),
        )
        for slug in ("test-city", "test-city-2"):
            city_id = await pool_conn.fetchval(
                "SELECT id FROM cities WHERE country = $1 AND slug = $2", TEST_COUNTRY, slug
            )
            await link_city(pool_conn, wid, city_id)

        result = await run_reaudits(limit=10, country=TEST_COUNTRY, interval_days=30, concurrency=1)

        assert result == {"succeeded": 1, "failed": 0}
        assert [call.args[1] for call in audit.await_args_list] == [wid]


# ──────────────────────────────────────────────────────────────────────
# Tracking tests
# ──────────────────────────────────────────────────────────────────────


class TestTracking:
    """Tests for progress tracking."""

    def test_make_json(self):
        """_make_json should serialize Python objects to JSON."""
        from agency_audit.loop.tracking import _make_json

        result = _make_json({"foo": "bar", "num": 42})
        assert '"foo": "bar"' in result
        assert "42" in result

    def test_audit_log_entry_defaults(self):
        """AuditLogEntry should have sensible defaults."""
        from agency_audit.loop.tracking import AuditLogEntry

        entry = AuditLogEntry()
        assert entry.run_type == "full_loop"
        assert entry.items_processed == 0
        assert entry.summary == {}

    async def test_get_progress_empty_db(
        self, pool_conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
    ):
        """get_progress should return reference counts on a pristine database.

        The database is seeded with 44 countries (4 active) and 20 BG cities, 18 of
        them at or above a population threshold of 50,000.
        Mutable tables (websites, places) are empty, so
        website counts are exactly zero.
        """
        from agency_audit.loop.tracking import get_progress

        monkeypatch.setattr(settings, "city_min_population", 50_000)

        data = await get_progress()

        assert "overview" in data
        assert "per_country" in data
        assert "recent_runs" in data

        overview = data["overview"]
        assert overview["countries"] == 4  # 4 active countries in seed data
        assert overview["cities_total"] == 18
        # Pristine database — no websites exist.
        assert overview["websites_total"] == 0
        assert overview["websites_audited"] == 0
        assert overview["websites_failed"] == 0

    async def test_log_discovery_run_inserts_row(
        self, pool_conn: asyncpg.Connection, seed_test_country: None
    ):
        """log_discovery_run should insert an audit_log row with correct values."""
        from agency_audit.loop.tracking import log_discovery_run

        log_id = await log_discovery_run(
            country=TEST_COUNTRY,
            sources_refreshed=2,
            places_found=12,
            duration_seconds=3.5,
        )

        row = await pool_conn.fetchrow(
            "SELECT country, run_type, items_processed, items_succeeded, "
            "duration_seconds, summary FROM audit_log WHERE id = $1",
            log_id,
        )
        assert row is not None
        assert row["country"] == TEST_COUNTRY
        assert row["run_type"] == "discovery"
        assert row["items_processed"] == 2
        assert row["items_succeeded"] == 2
        assert float(row["duration_seconds"]) == 3.5


# ──────────────────────────────────────────────────────────────────────
# Orchestrator import / formatting tests
# ──────────────────────────────────────────────────────────────────────


class TestOrchestrator:
    """Tests for the main orchestrator."""

    def test_run_country_importable(self):
        """run_country should be importable."""
        from agency_audit.loop.orchestrator import run_all_countries, run_country

        assert callable(run_country)
        assert callable(run_all_countries)

    def test_format_summary(self):
        """_format_summary should produce compact strings."""
        from agency_audit.loop.orchestrator import _format_summary

        result = {
            "phases": {
                "discovery": {"sources_refreshed": 2, "places_found": 12},
                "audit": {"succeeded": 10, "failed": 2},
                "qc": {"findings": 3},
                "reaudit": {"succeeded": 4, "failed": 1},
            },
            "errors": [],
        }
        s = _format_summary(result)
        assert "discovery:2s/12p" in s
        assert "audit:10✓/2✗" in s
        assert "qc:3" in s
        assert "reaudit:4✓/1✗" in s

    def test_format_totals(self):
        """_format_totals should produce aggregate summary."""
        from agency_audit.loop.orchestrator import _format_totals

        totals = {
            "countries_processed": 5,
            "sources_refreshed": 20,
            "places_found": 45,
            "audits_succeeded": 40,
            "audits_failed": 5,
            "qc_findings": 8,
            "reaudits_succeeded": 12,
            "reaudits_failed": 1,
        }
        s = _format_totals(totals)
        assert "5 countries" in s
        assert "20 source refreshes" in s
        assert "45 places" in s
        assert "40✓/5✗ audits" in s
        assert "8 qc" in s
        assert "12✓/1✗ reaudits" in s

    async def test_audits_only_websites_it_claimed(self, fresh_db: asyncpg.Connection):
        """A website another worker holds locked is neither audited nor claimed."""
        from agency_audit.loop.orchestrator import _audit_country_websites

        await _seed_test_country(fresh_db)
        free = await _seed_website(fresh_db, "free")
        locked = await _seed_website(fresh_db, "locked")

        class FakeAuditResult:
            score = 50

            @staticmethod
            def to_dict():
                return {"score": 50}

        with patch("agency_audit.loop.audits.retry", new_callable=AsyncMock) as mock_retry:
            mock_retry.return_value = FakeAuditResult()
            async with fresh_db.transaction():
                await fresh_db.execute(
                    "SELECT id FROM websites WHERE id = $1 FOR UPDATE", locked["id"]
                )
                # Auditing the locked website would wait for its lock.
                async with asyncio.timeout(10):
                    result = await _audit_country_websites(TEST_COUNTRY, concurrency=2)

        assert [c.args[1] for c in mock_retry.call_args_list] == [free["url"]]
        assert result == {"audited": 1, "succeeded": 1, "failed": 0}
        assert (
            await fresh_db.fetchval("SELECT audit_status FROM websites WHERE id = $1", locked["id"])
            == "pending"
        )

    async def test_discovery_refreshes_the_places_of_the_country(
        self, pool_conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
    ):
        """Discovery is the refresh of the country by the sources, logged per run."""
        from agency_audit import sources
        from agency_audit.loop.orchestrator import run_country
        from agency_audit.places import PlaceRefresh, RebuildResult
        from agency_audit.sources import SourceRefresh, store_refresh

        class _Source:
            name = "fake"

            async def latest_release(self) -> str:
                return "2026-12-01.0"

            async def refresh(
                self, conn: asyncpg.Connection, country: str, release: str
            ) -> SourceRefresh:
                await store_refresh(conn, self.name, country, release, 4)
                websites = RebuildResult(0, 0, 0, 0, 2)
                return SourceRefresh(
                    self.name, country, release, 4, PlaceRefresh(4, 0, 0, websites)
                )

        class _Broken(_Source):
            name = "broken"

            async def refresh(
                self, conn: asyncpg.Connection, country: str, release: str
            ) -> SourceRefresh:
                raise ValueError("unreadable")

        monkeypatch.setattr(settings, "discovery_sources", ["fake", "broken"])
        monkeypatch.setitem(sources.SOURCES, "fake", _Source)
        monkeypatch.setitem(sources.SOURCES, "broken", _Broken)

        result = await run_country("bg", skip_audit=True, skip_qc=True, skip_reaudit=True)

        discovery = result["phases"]["discovery"]
        assert (discovery["sources_refreshed"], discovery["places_found"]) == (1, 4)
        assert discovery["websites_created"] == 2
        error = "broken refresh of BG from 2026-12-01.0 failed: unreadable"
        assert result["errors"] == [f"discovery: {error}"]
        row = await pool_conn.fetchrow(
            "SELECT items_processed, items_succeeded, items_failed, summary"
            " FROM audit_log WHERE run_type = 'discovery' AND country = 'BG'"
        )
        assert (row["items_processed"], row["items_succeeded"], row["items_failed"]) == (2, 1, 1)
        assert json.loads(row["summary"])["places_found"] == 4
        full_loop = await pool_conn.fetchrow(
            "SELECT items_processed, items_succeeded, items_failed"
            " FROM audit_log WHERE run_type = 'full_loop' AND country = 'BG'"
        )
        assert tuple(full_loop) == (2, 1, 1)
        assert await pool_conn.fetchval(
            "SELECT release FROM place_refreshes WHERE source = 'fake' AND country = 'BG'"
        )


class TestAuditAttemptsCounter:
    """Tests for audit_attempts counter behaviour.

    audit_attempts must reset to 0 on success and increment only on failure,
    so that audit_attempts < 3 filters for *consecutive* failures rather than
    total lifetime attempts.
    """

    async def test_successful_audit_resets_attempts_to_zero(
        self, pool_conn: asyncpg.Connection, seed_test_country: None
    ):
        """On audit success, the UPDATE must set audit_attempts = 0."""
        from agency_audit.loop.orchestrator import _audit_country_websites

        # Seed a pending website with prior attempts in the test country
        ws = await _seed_website(
            pool_conn, "success-reset", audit_status="pending", audit_attempts=2
        )

        # Mock retry to return a fake successful audit result
        class FakeAuditResult:
            score = 85

            @staticmethod
            def to_dict():
                return {"score": 85}

        with patch("agency_audit.loop.audits.retry", new_callable=AsyncMock) as mock_retry:
            mock_retry.return_value = FakeAuditResult()

            result = await _audit_country_websites(TEST_COUNTRY, concurrency=1)

        # Pristine database — exactly one test website.
        assert result["succeeded"] == 1, (
            f"Expected exactly 1 website to succeed, got succeeded={result['succeeded']}"
        )

        row = await pool_conn.fetchrow(
            "SELECT audit_status, audit_attempts, score FROM websites WHERE id = $1",
            ws["id"],
        )
        assert row is not None
        assert row["audit_status"] == "audited"
        assert row["audit_attempts"] == 0, "successful audit should reset audit_attempts to 0"
        assert row["score"] == 85

    async def test_failed_audit_increments_attempts(
        self, pool_conn: asyncpg.Connection, seed_test_country: None
    ):
        """On audit failure, the UPDATE must increment audit_attempts."""
        from agency_audit.loop.orchestrator import _audit_country_websites

        ws = await _seed_website(
            pool_conn, "fail-increment", audit_status="pending", audit_attempts=1
        )

        with patch("agency_audit.loop.audits.retry", new_callable=AsyncMock) as mock_retry:
            mock_retry.side_effect = RuntimeError("audit failed after retries")

            result = await _audit_country_websites(TEST_COUNTRY, concurrency=1)

        # Pristine database — exactly one test website.
        assert result["failed"] == 1, (
            f"Expected exactly 1 website to fail, got failed={result['failed']}"
        )

        row = await pool_conn.fetchrow(
            "SELECT audit_status, audit_attempts, audit_last_error FROM websites WHERE id = $1",
            ws["id"],
        )
        assert row is not None
        assert row["audit_status"] == "failed"
        # Was 1, should now be 2 (incremented)
        assert row["audit_attempts"] == 2, "failed audit should increment audit_attempts"
        assert "audit failed after retries" in (row["audit_last_error"] or "")


# ──────────────────────────────────────────────────────────────────────
# CLI integration tests
# ──────────────────────────────────────────────────────────────────────


class TestCLICommands:
    """Tests that CLI commands are registered."""

    def test_run_command_registered(self):
        """'run' command should be registered."""
        from agency_audit.cli import app

        commands = [c.name for c in app.registered_commands]
        assert "run" in commands

    def test_run_all_command_registered(self):
        """'run-all' command should be registered."""
        from agency_audit.cli import app

        commands = [c.name for c in app.registered_commands]
        assert "run-all" in commands

    def test_qc_command_registered(self):
        """'qc' command should be registered."""
        from agency_audit.cli import app

        commands = [c.name for c in app.registered_commands]
        assert "qc" in commands

    def test_reaudit_command_registered(self):
        """'reaudit' command should be registered."""
        from agency_audit.cli import app

        commands = [c.name for c in app.registered_commands]
        assert "reaudit" in commands

    def test_progress_command_registered(self):
        """'progress' command should be registered."""
        from agency_audit.cli import app

        commands = [c.name for c in app.registered_commands]
        assert "progress" in commands

    def test_existing_commands_still_registered(self):
        """Existing commands should still be registered."""
        from agency_audit.cli import app

        commands = [c.name for c in app.registered_commands]
        for cmd in [
            "db-init",
            "seed-countries",
            "import-cities",
            "serve",
            "audit",
            "batch-audit",
            "stats",
            "discover",
        ]:
            assert cmd in commands, f"{cmd} should be registered"

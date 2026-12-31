"""CLI command tests exercising Typer commands via CliRunner.

Database-backed commands (e.g. stats) connect to the real database
provisioned by the conftest.py postgres_dsn fixture.  Application-layer
commands (run, discover, qc, reaudit, progress) mock their domain
functions and assert on CLI output.
"""

import asyncio
import json
import logging
import os
import signal
import socket
import sys
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import urlparse

import asyncpg
import httpx
import pytest
from typer.testing import CliRunner

from agency_audit.cli import app
from agency_audit.config import settings

runner = CliRunner()


@pytest.fixture(autouse=True)
def _restore_root_logger() -> Iterator[None]:
    """Undo the logging setup of the app callback after each test.

    The callback replaces the handlers of the root logger with one bound to
    the output stream of ``CliRunner``, which is closed after the test.
    """
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)


# ──────────────────────────────────────────────────────────────────────
# help text — every command's --help should show relevant description
# ──────────────────────────────────────────────────────────────────────


class TestHelpText:
    """Verify each subcommand's --help output includes the expected description."""

    def test_app_help(self):
        result = runner.invoke(app, ["--help"])
        assert result.exit_code == 0
        assert "Real Estate Radar" in result.output

    def test_db_init_help(self):
        result = runner.invoke(app, ["db-init", "--help"])
        assert result.exit_code == 0
        assert "Apply pending migrations" in result.output

    def test_seed_countries_help(self):
        result = runner.invoke(app, ["seed-countries", "--help"])
        assert result.exit_code == 0
        assert "Seed the countries table" in result.output

    def test_import_cities_help(self):
        result = runner.invoke(app, ["import-cities", "--help"])
        assert result.exit_code == 0
        assert "Import the localities of Overture Maps" in result.output

    def test_serve_help(self):
        result = runner.invoke(app, ["serve", "--help"])
        assert result.exit_code == 0
        assert "Start the FastAPI + HTMX web dashboard" in result.output

    def test_audit_help(self):
        result = runner.invoke(app, ["audit", "--help"])
        assert result.exit_code == 0
        assert "Run a full audit on a website" in result.output

    def test_stats_help(self):
        result = runner.invoke(app, ["stats", "--help"])
        assert result.exit_code == 0
        assert "Show database statistics" in result.output

    def test_batch_audit_help(self):
        result = runner.invoke(app, ["batch-audit", "--help"])
        assert result.exit_code == 0
        assert "Audit multiple websites concurrently" in result.output

    def test_discover_help(self):
        result = runner.invoke(app, ["discover", "--help"])
        assert result.exit_code == 0
        assert "Refresh the places of each country" in result.output

    def test_run_command_help(self):
        result = runner.invoke(app, ["run", "--help"])
        assert result.exit_code == 0
        assert "Execute full operational loop for one country" in result.output

    def test_run_all_command_help(self):
        result = runner.invoke(app, ["run-all", "--help"])
        assert result.exit_code == 0
        assert "Execute full operational loop for all countries" in result.output

    def test_qc_command_help(self):
        result = runner.invoke(app, ["qc", "--help"])
        assert result.exit_code == 0
        assert "Run quality control checks" in result.output

    def test_reaudit_command_help(self):
        result = runner.invoke(app, ["reaudit", "--help"])
        assert result.exit_code == 0
        assert "List the websites due for a re-audit" in result.output

    def test_progress_command_help(self):
        result = runner.invoke(app, ["progress", "--help"])
        assert result.exit_code == 0
        assert "Show overall pipeline progress" in result.output


# ──────────────────────────────────────────────────────────────────────
# argument validation
# ──────────────────────────────────────────────────────────────────────


def test_audit_arg_validation():
    """audit requires --website-id or --url; exits with error otherwise."""
    with patch("agency_audit.cli.asyncio.run") as mock_asyncio:
        result = runner.invoke(app, ["audit"])
        assert result.exit_code == 1
        assert "Either --website-id or --url is required" in result.output
        mock_asyncio.assert_not_called()


def test_audit_output_db_requires_website_id():
    """audit --output db without --website-id exits non-zero with clear message."""
    with patch("agency_audit.cli.asyncio.run") as mock_asyncio:
        result = runner.invoke(app, ["audit", "--output", "db", "--url", "https://example.com"])
        assert result.exit_code == 1
        assert "--output db requires --website-id" in result.output
        mock_asyncio.assert_not_called()


async def test_audit_output_db_ends_a_run_of_failed_audits(fresh_db: asyncpg.Connection) -> None:
    """audit -o db of a website that 3 failed audits marked failed resets its failures."""

    class FakeAuditResult:
        url = "https://failed-example.com/"
        score = 70

        @staticmethod
        def to_dict() -> dict[str, int]:
            return {"score": 70}

    website_id = await fresh_db.fetchval(
        "INSERT INTO websites (url, url_key, label, audit_status, score, last_audited_at,"
        " audit_attempts, audit_last_error)"
        " VALUES ('https://failed-example.com/', 'failed-example.com', 'Failed', 'failed', 40,"
        " now(), 3, 'timeout') RETURNING id"
    )

    with patch("agency_audit.audit.auditor.audit_website", return_value=FakeAuditResult()):
        result = await asyncio.to_thread(
            runner.invoke, app, ["audit", "-w", str(website_id), "-o", "db"]
        )

    assert result.exit_code == 0, result.output
    row = await fresh_db.fetchrow(
        "SELECT audit_status, score, audit_attempts, audit_last_error FROM websites WHERE id = $1",
        website_id,
    )
    assert tuple(row) == ("audited", 70, 0, None)


# ──────────────────────────────────────────────────────────────────────
# stats command
async def test_stats_command_executes(
    db_conn: asyncpg.Connection, postgres_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """stats command prints database statistics with real row counts.

    Seeds the exact data this test asserts on via a separate committed
    connection so the CLI's own connection pool can see it.  Uses
    ``db_conn`` (the shared fixture) as a sentinel that the database is
    provisioned and migrated.  The seed SQL uses ON CONFLICT DO NOTHING
    so the test is idempotent — no per-test cleanup needed.
    """
    # Seed on a separate connection that auto-commits (no transaction
    # wrapper) so the CLI's pool can see the rows.
    seed_conn = await asyncpg.connect(dsn=postgres_dsn)
    try:
        # 44 European countries (the canonical project seed)
        countries_sql = (
            Path(__file__).parent.parent / "src" / "agency_audit" / "seed" / "countries.sql"
        ).read_text(encoding="utf-8")
        await seed_conn.execute(countries_sql)

        # 20 Bulgarian cities (the integration-test fixture)
        cities_sql = (Path(__file__).parent / "fixtures" / "cities.sql").read_text(encoding="utf-8")
        await seed_conn.execute(cities_sql)

        # Read back what we actually have so assertions are dynamic
        # — they survive fixture changes and uncontrolled pre-existing rows.
        expected_countries = await seed_conn.fetchval("SELECT COUNT(*) FROM countries")
        expected_cities = await seed_conn.fetchval("SELECT COUNT(*) FROM cities")
        expected_websites = await seed_conn.fetchval("SELECT COUNT(*) FROM websites")
        expected_audited = await seed_conn.fetchval(
            "SELECT COUNT(*) FROM websites WHERE audit_status = 'audited'"
        )
        expected_pending = await seed_conn.fetchval(
            "SELECT COUNT(*) FROM websites WHERE audit_status = 'pending'"
        )

        # Point the CLI's global settings at the fixture database so
        # get_pool() connects here, not to the ambient database.
        parsed = urlparse(postgres_dsn)
        monkeypatch.setattr(settings, "pg_host", parsed.hostname or "localhost")
        monkeypatch.setattr(settings, "pg_port", parsed.port or 5432)
        monkeypatch.setattr(settings, "pg_database", (parsed.path or "/agency_audit").lstrip("/"))
        monkeypatch.setattr(settings, "pg_user", parsed.username or "agency_audit")
        monkeypatch.setattr(settings, "pg_password", parsed.password or "")

        result = await asyncio.to_thread(runner.invoke, app, ["stats"])
        assert result.exit_code == 0, f"stats command failed:\n{result.output}"

        # Row-specific assertions: each metric name and its expected
        # value must appear on the same Rich table output line.
        assert "Database Stats" in result.output
        lines = result.output.splitlines()
        for metric, expected in [
            ("Countries", str(expected_countries)),
            ("Cities", str(expected_cities)),
            ("Websites", str(expected_websites)),
            ("Audited", str(expected_audited)),
            ("Pending", str(expected_pending)),
        ]:
            assert any(metric in line and expected in line for line in lines), (
                f"Expected '{metric}' row to contain '{expected}', "
                f"but no matching line was found in:\n{result.output}"
            )
    finally:
        await seed_conn.close()


# ──────────────────────────────────────────────────────────────────────
# run command (full loop for one country)
# ──────────────────────────────────────────────────────────────────────


def test_run_command_executes():
    """run command invokes run_country and prints loop results table."""
    with patch("agency_audit.loop.orchestrator.run_country") as mock_run:
        mock_run.return_value = {
            "country": "BG",
            "phases": {},
            "errors": [],
            "duration_seconds": 0.01,
        }
        result = runner.invoke(
            app,
            [
                "run",
                "--country",
                "BG",
                "--skip-discovery",
                "--skip-audit",
                "--skip-qc",
                "--skip-reaudit",
            ],
        )
        assert result.exit_code == 0
        assert "Loop Results" in result.output
        assert "BG" in result.output
        assert "0.01s" in result.output


def test_run_command_with_result_phases():
    """run command prints results for each phase."""
    with patch("agency_audit.loop.orchestrator.run_country") as mock_run:
        mock_run.return_value = {
            "country": "BG",
            "phases": {
                "discovery": {"sources_refreshed": 1, "places_found": 10, "websites_created": 3},
                "audit": {"audits_succeeded": 8, "audits_failed": 2, "websites_audited": 10},
                "qc": {"findings": 2, "suspicious_scores": 1, "duplicate_domains": 1},
                "reaudit": {"succeeded": 4, "failed": 1, "duration_seconds": 2.0},
            },
            "errors": [],
            "duration_seconds": 5.5,
        }
        result = runner.invoke(app, ["run", "--country", "BG"])
        assert result.exit_code == 0
        assert "Loop Results" in result.output
        assert "BG" in result.output
        assert "Discovery" in result.output
        assert "1 sources refreshed" in result.output
        assert "10 places" in result.output
        assert "3 new websites" in result.output
        assert "Audit" in result.output
        assert "✓" in result.output
        assert "✗" in result.output
        assert "QC" in result.output
        assert "2 findings" in result.output
        assert "Re-audit" in result.output
        assert "4 ✓ / 1 ✗ (2.0s)" in result.output
        assert "5.5s" in result.output


@pytest.mark.parametrize(
    ("flags", "checked"),
    [
        ([], ["db", "audit"]),
        (["--skip-discovery"], ["db", "audit"]),
        (["--skip-audit"], ["db", "audit"]),
        (["--skip-reaudit"], ["db", "audit"]),
        (["--skip-audit", "--skip-reaudit"], ["db"]),
    ],
)
def test_run_command_checks_the_configuration_of_the_phases_that_run(
    flags: list[str], checked: list[str]
):
    """run checks the audit configuration unless the audit and re-audit phases are skipped."""
    with (
        patch("agency_audit.loop.orchestrator.run_country") as mock_run,
        patch.object(type(settings), "ensure_ready_for") as mock_check,
    ):
        mock_run.return_value = {
            "country": "BG",
            "phases": {},
            "errors": [],
            "duration_seconds": 0.01,
        }
        result = runner.invoke(app, ["run", "--country", "BG", *flags])
    assert result.exit_code == 0, result.output
    assert [c.args[0] for c in mock_check.call_args_list] == checked


def test_run_command_prints_errors_with_brackets():
    """run prints the errors and a phase error as they are, brackets included."""
    with patch("agency_audit.loop.orchestrator.run_country") as mock_run:
        mock_run.return_value = {
            "country": "BG",
            "phases": {"audit": {"error": "[bold] boom"}},
            "errors": ["discovery: [no] release", "audit: [/x] closed"],
            "duration_seconds": 0.01,
        }
        result = runner.invoke(app, ["run", "--country", "BG"])
    assert result.exit_code == 0, result.output
    assert "discovery: [no] release" in result.output
    assert "audit: [/x] closed" in result.output
    assert "ERROR: [bold] boom" in result.output


# ──────────────────────────────────────────────────────────────────────
# run-all command
# ──────────────────────────────────────────────────────────────────────


def test_run_all_command_executes():
    """run-all command invokes run_all_countries and prints summary table."""
    with patch("agency_audit.loop.orchestrator.run_all_countries") as mock_run:
        mock_run.return_value = {
            "results": {},
            "totals": {
                "countries_processed": 0,
                "sources_refreshed": 0,
                "places_found": 0,
                "websites_audited": 0,
                "audits_succeeded": 0,
                "audits_failed": 0,
                "qc_findings": 0,
                "reaudits_succeeded": 0,
                "reaudits_failed": 0,
                "errors": [],
            },
        }
        result = runner.invoke(app, ["run-all", "--countries", "BG"])
        assert result.exit_code == 0
        assert "Run-All Results" in result.output
        assert "Countries processed" in result.output


def test_run_all_command_prints_country_error_with_brackets():
    """run-all prints the error of a country as it is, brackets included."""
    with patch("agency_audit.loop.orchestrator.run_all_countries") as mock_run:
        mock_run.return_value = {
            "results": {
                "BG": {"error": "[/x] boom"},
                "ES": {"phases": {}, "duration_seconds": 1.0},
            },
            "totals": {
                "countries_processed": 2,
                "sources_refreshed": 0,
                "places_found": 0,
                "websites_audited": 0,
                "audits_succeeded": 0,
                "audits_failed": 0,
                "qc_findings": 0,
                "reaudits_succeeded": 0,
                "reaudits_failed": 0,
                "errors": ["BG: [/x] boom"],
            },
        }
        result = runner.invoke(app, ["run-all", "--countries", "BG,ES"])
    assert result.exit_code == 0, result.output
    assert "[/x] boom" in result.output


# ──────────────────────────────────────────────────────────────────────
# qc command
# ──────────────────────────────────────────────────────────────────────


def test_qc_run_action():
    """qc --action run invokes run_qc_checks and prints results table."""
    with patch("agency_audit.loop.qc.run_qc_checks") as mock_qc:
        mock_qc.return_value = {
            "suspicious_scores": 2,
            "duplicate_domains": 1,
            "total_findings": 3,
        }
        result = runner.invoke(app, ["qc", "--action", "run"])
        assert result.exit_code == 0
        assert "QC Check Results" in result.output
        assert "Suspicious scores" in result.output
        assert "3" in result.output


def test_qc_list_review_action():
    """qc --action list-review invokes get_websites_needing_review and prints result."""
    with patch("agency_audit.loop.qc.get_websites_needing_review") as mock_review:
        mock_review.return_value = []
        result = runner.invoke(app, ["qc", "--action", "list-review"])
        assert result.exit_code == 0
        assert "No websites flagged" in result.output


def test_qc_list_review_action_with_data():
    """qc --action list-review with flagged websites prints review table."""
    with patch("agency_audit.loop.qc.get_websites_needing_review") as mock_review:
        mock_review.return_value = [
            {
                "id": 1,
                "url": "https://example.com",
                "label": "Example Agency",
                "score": 0,
                "review_reason": "suspicious score",
                "qc_checks": None,
            },
            {
                "id": 2,
                "url": "https://test.org",
                "label": "Test Agency",
                "score": 100,
                "review_reason": "perfect score",
                "qc_checks": None,
            },
        ]
        result = runner.invoke(app, ["qc", "--action", "list-review"])
        assert result.exit_code == 0
        assert "Websites Needing Review (2)" in result.output
        assert "example.com" in result.output
        assert "test.org" in result.output
        assert "suspicious score" in result.output
        assert "perfect score" in result.output


def test_qc_mark_review_action():
    """qc --action mark-review invokes mark_for_manual_review and prints confirmation."""
    with patch("agency_audit.loop.qc.mark_for_manual_review"):
        result = runner.invoke(
            app,
            [
                "qc",
                "--action",
                "mark-review",
                "--website-id",
                "42",
                "--reason",
                "suspicious",
            ],
        )
        assert result.exit_code == 0
        assert "Flagged website 42 for manual review: suspicious" in result.output


def test_qc_mark_review_missing_args():
    """qc --action mark-review without required args exits with error and message."""
    with patch("agency_audit.loop.qc.mark_for_manual_review"):
        result = runner.invoke(app, ["qc", "--action", "mark-review"])
        assert result.exit_code == 1
        assert "--website-id and --reason are required" in result.output


# ──────────────────────────────────────────────────────────────────────
# reaudit command
# ──────────────────────────────────────────────────────────────────────


def test_reaudit_trigger_action(monkeypatch: pytest.MonkeyPatch):
    """reaudit --action trigger re-audits with the setting's age and prints the result."""
    monkeypatch.setattr(settings, "reaudit_days", 90)
    with patch("agency_audit.loop.reaudit.run_reaudits") as mock_run:
        mock_run.return_value = {"succeeded": 10, "failed": 2}
        result = runner.invoke(app, ["reaudit", "--action", "trigger"])
        assert result.exit_code == 0
        assert "Re-audits: 10 succeeded, 2 failed" in result.output
        mock_run.assert_called_once_with(limit=100, country=None, interval_days=90)


@pytest.mark.parametrize(("action", "checked"), [("trigger", ["audit"]), ("queue", [])])
def test_reaudit_checks_the_audit_configuration_before_it_audits(action: str, checked: list[str]):
    """reaudit --action trigger audits, so it checks the audit configuration; queue does not."""
    with (
        patch("agency_audit.loop.reaudit.run_reaudits") as mock_run,
        patch("agency_audit.loop.reaudit.get_reaudit_queue") as mock_queue,
        patch.object(type(settings), "ensure_ready_for") as mock_check,
    ):
        mock_run.return_value = {"succeeded": 0, "failed": 0}
        mock_queue.return_value = []
        result = runner.invoke(app, ["reaudit", "--action", action])
    assert result.exit_code == 0, result.output
    assert [c.args[0] for c in mock_check.call_args_list] == checked


def test_reaudit_trigger_with_country():
    """reaudit --action trigger filters by country and prints result."""
    with patch("agency_audit.loop.reaudit.run_reaudits") as mock_run:
        mock_run.return_value = {"succeeded": 3, "failed": 0}
        result = runner.invoke(
            app, ["reaudit", "--action", "trigger", "--country", "bg", "--interval", "30"]
        )
        assert result.exit_code == 0
        assert "Re-audits: 3 succeeded, 0 failed" in result.output
        mock_run.assert_called_once_with(limit=100, country="BG", interval_days=30)


def test_reaudit_queue_action_empty():
    """reaudit --action queue shows empty queue message."""
    with patch("agency_audit.loop.reaudit.get_reaudit_queue") as mock_queue:
        mock_queue.return_value = []
        result = runner.invoke(app, ["reaudit", "--action", "queue"])
        assert result.exit_code == 0
        assert "No websites overdue" in result.output


def test_reaudit_queue_action_with_data():
    """reaudit --action queue with results shows table."""
    with patch("agency_audit.loop.reaudit.get_reaudit_queue") as mock_queue:
        mock_queue.return_value = [
            {
                "id": 1,
                "url": "https://example.com",
                "label": "Test",
                "score": 50,
                "last_audited_at": "2026-01-01T00:00:00",
                "age_days": 170,
                "country": "BG",
            }
        ]
        result = runner.invoke(app, ["reaudit", "--action", "queue"])
        assert result.exit_code == 0
        assert "Re-Audit Queue" in result.output
        assert "example.com" in result.output
        assert "170d" in result.output


# ──────────────────────────────────────────────────────────────────────
# progress command
# ──────────────────────────────────────────────────────────────────────


def test_progress_command_with_data():
    """progress command displays progress tables with data."""
    with patch("agency_audit.loop.tracking.get_progress") as mock_prog:
        mock_prog.return_value = {
            "overview": {
                "countries": 44,
                "cities_total": 100,
                "websites_total": 200,
                "websites_audited": 150,
                "websites_pending": 30,
                "websites_failed": 20,
                "websites_needing_review": 5,
                "avg_score": 75.5,
            },
            "per_country": [
                {
                    "iso": "BG",
                    "label": "Bulgaria",
                    "total_cities": 20,
                    "total_websites": 50,
                    "websites_audited": 30,
                    "avg_score": 78.0,
                }
            ],
            "recent_runs": [
                {
                    "id": 1,
                    "country": "BG",
                    "run_type": "full_loop",
                    "started_at": "2026-06-01T00:00:00",
                    "finished_at": "2026-06-01T00:01:00",
                    "duration_seconds": 60.0,
                    "items_processed": 15,
                    "items_succeeded": 12,
                    "items_failed": 3,
                }
            ],
        }
        result = runner.invoke(app, ["progress"])
        assert result.exit_code == 0
        assert "Agency Audit — Pipeline" in result.output
        assert "44" in result.output
        assert "50" in result.output
        assert "150" in result.output
        assert "Bulgaria" in result.output


# ──────────────────────────────────────────────────────────────────────
# discover command
# ──────────────────────────────────────────────────────────────────────


class _FakeSource:
    """A discovery source on release RELEASE whose refresh finds no places, or fails."""

    RELEASE = "2026-12-01.0"

    def __init__(self, name: str = "fake", error: str | None = None) -> None:
        self.name = name
        self.error = error

    async def latest_release(self) -> str:
        return self.RELEASE

    async def refresh(self, conn: asyncpg.Connection, country: str, release: str):
        from agency_audit.places import PlaceRefresh, RebuildResult
        from agency_audit.sources import SourceRefresh, store_refresh

        if self.error is not None:
            raise RuntimeError(self.error)
        await store_refresh(conn, self.name, country, release, 0)
        return SourceRefresh(
            self.name, country, release, 0, PlaceRefresh(0, 0, 0, RebuildResult(0, 0, 0, 0, 0))
        )


async def test_discover_refreshes_each_country_by_each_source(
    fresh_db: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """discover refreshes the countries it is given, and leaves out a source they have."""
    from agency_audit import sources

    monkeypatch.setattr(settings, "discovery_sources", ["fake", "other"])
    monkeypatch.setitem(sources.SOURCES, "fake", _FakeSource)
    monkeypatch.setitem(sources.SOURCES, "other", lambda: _FakeSource("other"))
    await sources.store_refresh(fresh_db, "other", "BG", _FakeSource.RELEASE, 0)

    result = await asyncio.to_thread(runner.invoke, app, ["discover", "--countries", "bg,es"])

    assert result.exit_code == 0, result.output
    assert "Discovery: refresh of the places" in result.output
    rows = await fresh_db.fetch("SELECT source, country FROM place_refreshes ORDER BY 2, 1")
    assert [tuple(r) for r in rows] == [
        ("fake", "BG"),
        ("other", "BG"),
        ("fake", "ES"),
        ("other", "ES"),
    ]
    bg = next(line for line in result.output.splitlines() if "│ BG" in line)
    cells = [cell.strip() for cell in bg.split("│")[1:-1]]
    # Country, Refreshed, Places, New websites, Up to date, Failed
    assert (cells[1], cells[4]) == ("fake", "other")


async def test_discover_defaults_to_the_active_countries(
    fresh_db: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agency_audit import sources

    monkeypatch.setattr(settings, "discovery_sources", ["fake"])
    monkeypatch.setitem(sources.SOURCES, "fake", _FakeSource)

    result = await asyncio.to_thread(runner.invoke, app, ["discover"])

    assert result.exit_code == 0, result.output
    active = await fresh_db.fetch("SELECT iso FROM countries WHERE active ORDER BY iso")
    refreshed = await fresh_db.fetch("SELECT country FROM place_refreshes ORDER BY country")
    assert [r["country"] for r in refreshed] == [r["iso"] for r in active]


async def test_discover_exits_1_and_stores_a_failed_refresh(
    fresh_db: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agency_audit import sources

    monkeypatch.setattr(settings, "discovery_sources", ["fake"])
    monkeypatch.setitem(sources.SOURCES, "fake", lambda: _FakeSource(error="[no] release"))

    # The traceback of the failed refresh is logged; keep it out of the output.
    monkeypatch.setattr(settings, "log_level", "CRITICAL")

    result = await asyncio.to_thread(runner.invoke, app, ["discover", "-c", "BG"])

    assert result.exit_code == 1, result.output
    assert "BG: fake refresh of BG from 2026-12-01.0 failed: [no] release" in result.output
    failure = await fresh_db.fetchrow("SELECT source, country, error FROM place_refresh_failures")
    assert tuple(failure) == ("fake", "BG", "[no] release")


# ──────────────────────────────────────────────────────────────────────
# serve command
# ──────────────────────────────────────────────────────────────────────


def test_serve_command_executes():
    """serve command creates a uvicorn.Server and prints status."""
    with patch("uvicorn.Server") as mock_server_cls:
        mock_server = mock_server_cls.return_value
        mock_server.run = MagicMock()  # prevent actual server start

        with patch("agency_audit.cli._migrate_database"):
            result = runner.invoke(app, ["serve", "--host", "127.0.0.1", "--port", "9999"])
            assert result.exit_code == 0
            assert "Starting Agency Audit dashboard" in result.output
            mock_server.run.assert_called_once()


def test_serve_default_bind_address():
    """serve defaults to loopback (127.0.0.1)."""
    with patch("uvicorn.Server") as mock_server_cls:
        mock_server = mock_server_cls.return_value
        mock_server.run = MagicMock()

        with patch("agency_audit.cli._migrate_database"):
            result = runner.invoke(app, ["serve"])
            assert result.exit_code == 0
            # Verify uvicorn.Config received host="127.0.0.1"
            config_call = mock_server_cls.call_args
            assert config_call is not None
            # Config is the first positional arg
            from uvicorn import Config

            if isinstance(config_call[0][0], Config):
                assert config_call[0][0].host == "127.0.0.1"


def test_serve_applies_migrations_before_start():
    """serve applies the pending migrations before the server starts."""
    calls = MagicMock()
    with (
        patch("uvicorn.Server") as mock_server_cls,
        patch("agency_audit.cli._migrate_database", calls.migrate),
    ):
        mock_server_cls.return_value.run = calls.run
        result = runner.invoke(app, ["serve"])
        assert result.exit_code == 0
        assert [c[0] for c in calls.mock_calls] == ["migrate", "run"]


def test_db_init_applies_migrations():
    """db-init applies the pending migrations."""
    with patch("agency_audit.cli._migrate_database") as mock_migrate:
        result = runner.invoke(app, ["db-init"])
        assert result.exit_code == 0
        mock_migrate.assert_called_once_with()


def test_serve_does_not_start_when_migrations_fail():
    """A failed migration stops serve before the server starts."""
    with (
        patch("uvicorn.Server") as mock_server_cls,
        patch("agency_audit.cli._migrate_database", side_effect=OSError("no database")),
    ):
        result = runner.invoke(app, ["serve"])
        assert result.exit_code != 0
        mock_server_cls.assert_not_called()


async def test_serve_stops_with_status_0_after_using_the_pool(
    fresh_db: asyncpg.Connection, tmp_path: Path
) -> None:
    """SIGTERM stops a dashboard that has opened its pool, with exit status 0.

    The server runs in a process of its own, because uvicorn takes the signal
    only in the main thread. ``/health`` opens the pool.
    """
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    log = tmp_path / "serve.log"
    env = os.environ | {
        "AGENCY_AUDIT_PG_HOST": settings.pg_host,
        "AGENCY_AUDIT_PG_PORT": str(settings.pg_port),
        "AGENCY_AUDIT_PG_USER": settings.pg_user,
        "AGENCY_AUDIT_PG_PASSWORD": settings.pg_password,
        "AGENCY_AUDIT_PG_DATABASE": settings.pg_database,
    }
    with log.open("wb") as output:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            *("-c", "from agency_audit.cli import app; app()"),
            *("serve", "--host", "127.0.0.1", "--port", str(port)),
            env=env,
            stdout=output,
            stderr=output,
        )
    try:
        async with asyncio.timeout(30), httpx.AsyncClient() as client:
            while True:
                assert process.returncode is None, log.read_text()
                try:
                    response = await client.get(f"http://127.0.0.1:{port}/health")
                    break
                except httpx.TransportError:
                    await asyncio.sleep(0.1)
        assert response.status_code == 200, log.read_text()

        process.send_signal(signal.SIGTERM)
        async with asyncio.timeout(30):
            status = await process.wait()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()

    assert status == 0, log.read_text()


# ──────────────────────────────────────────────────────────────────────
# logging — the app callback configures logging for every command
# ──────────────────────────────────────────────────────────────────────


async def test_tick_logs_its_summary(
    fresh_db: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tick writes its summary through the configured JSON log handler."""
    monkeypatch.setattr(settings, "log_format", "json")
    monkeypatch.setattr(settings, "log_level", "INFO")
    monkeypatch.setattr(settings, "discovery_sources", [])

    result = await asyncio.to_thread(runner.invoke, app, ["tick"])

    assert result.exit_code == 0, result.output
    messages = [json.loads(line)["message"] for line in result.output.splitlines()]
    assert "Tick: 0 audited, 0 failed, 0 re-audited, 0 re-audits failed, no refresh due" in messages


def test_log_level_option_overrides_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    """--log-level before the command sets the level of every log handler."""
    monkeypatch.setattr(settings, "log_level", "INFO")

    with patch("agency_audit.cli._migrate_database"):
        result = runner.invoke(app, ["--log-level", "WARNING", "db-init"])

    assert result.exit_code == 0
    assert logging.getLogger().level == logging.WARNING


def test_audit_table_platform_text() -> None:
    """The Platform row of the audit table names the label, its support and the marker."""
    from rich.text import Text

    from agency_audit.audit.models import AuditData
    from agency_audit.cli import _platform_text

    assert _platform_text(AuditData()) == "None"
    zabun = AuditData(platform="zabun", platform_supported=True, platform_marker="files")
    assert _platform_text(zabun) == "Zabun / SkarabeeCMS (supported by the scraper; marker files)"
    marker = r"/wp-json/wp/v2/property(?![\w-])"
    realhomes = AuditData(platform="realhomes", platform_supported=False, platform_marker=marker)
    assert Text.from_markup(_platform_text(realhomes)).plain == (
        f"RealHomes (WordPress theme) (not supported; marker {marker})"
    )

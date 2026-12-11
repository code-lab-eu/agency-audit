"""Tests for the guards in tests/conftest.py that keep the tests off the network."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import duckdb
import pytest

from agency_audit.cities import connect_duckdb

ROOT = Path(__file__).resolve().parents[1]

CONNECTIONS: dict[str, Callable[[], duckdb.DuckDBPyConnection]] = {
    # A call at run time: the guard replaces duckdb.connect after collection.
    "duckdb": lambda: duckdb.connect(),
    "cities": lambda: connect_duckdb(),
}

CAUGHT_CONNECTION = """
import socket


def test_caught_connection():
    try:
        socket.create_connection(("192.0.2.1", 80), timeout=1)
    except Exception:
        pass
"""


def test_a_caught_connection_fails_the_test(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The code under test swallows the refusal; the guard still fails the test.

    The run is a subprocess: in this process the guard of this test would
    record the refusal too.  192.0.2.1 (TEST-NET-1) needs no DNS lookup.
    """
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    pytester.makeconftest("from tests.conftest import fail_on_blocked_connection  # noqa: F401")
    pytester.makepyfile(CAUGHT_CONNECTION)

    result = pytester.runpytest_subprocess(
        "--allow-hosts=127.0.0.1", "-p", "no:cacheprovider", "-p", "no:pytester"
    )

    result.assert_outcomes(passed=1, errors=1)
    result.stdout.fnmatch_lines(["*A test makes no outgoing connection*192.0.2.1*"])


def test_duckdb_refuses_to_download_a_missing_extension(tmp_path: Path) -> None:
    """INSTALL of a missing extension would download it past both guards."""
    with pytest.raises(pytest.fail.Exception, match="httpfs and spatial must be installed"):
        duckdb.connect(config={"extension_directory": str(tmp_path)})


def test_duckdb_installs_no_extension_on_first_use() -> None:
    """A query that needs a known extension, such as INET, would download it."""
    con = duckdb.connect()
    try:
        setting = con.execute("SELECT current_setting('autoinstall_known_extensions')").fetchone()
    finally:
        con.close()
    assert setting == (False,)


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/data.parquet",
        "s3://overturemaps-us-west-2/release/2026-11-18.0/theme=divisions/type=division/*",
    ],
)
@pytest.mark.parametrize("connection", CONNECTIONS)
def test_duckdb_refuses_remote_reads(connection: str, url: str) -> None:
    con = CONNECTIONS[connection]()
    try:
        with pytest.raises(duckdb.PermissionException, match="has been disabled"):
            con.execute(f"SELECT * FROM read_parquet('{url}')")
    finally:
        con.close()

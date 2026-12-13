"""Tests for scripts/check_test_db_mocks.py, the check that rejects database mocks."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_test_db_mocks.py"


@pytest.fixture(scope="module")
def check() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_test_db_mocks", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def scan(check: ModuleType, tmp_path: Path, source: str) -> list[tuple[int, str, str]]:
    path = tmp_path / "test_sample.py"
    path.write_text(source, encoding="utf-8")
    hits: list[tuple[int, str, str]] = check._scan(path)
    return hits


@pytest.mark.parametrize("attribute", ["_get_pool", "get_pool", "create_pool"])
def test_patch_object_on_the_pool_is_flagged(
    check: ModuleType, tmp_path: Path, attribute: str
) -> None:
    source = (
        "async def test_viewport():\n"
        f'    with patch.object(DiscoveryPipeline, "{attribute}", AsyncMock()):\n'
        "        pass\n"
    )

    assert scan(check, tmp_path, source) == [
        (
            2,
            "patching the connection pool",
            f'with patch.object(DiscoveryPipeline, "{attribute}", AsyncMock()):',
        )
    ]


def test_patch_object_split_over_lines_is_flagged(check: ModuleType, tmp_path: Path) -> None:
    """ruff format splits a long call; the check still sees it."""
    source = (
        "async def test_viewport():\n"
        "    with patch.object(\n"
        "        DiscoveryPipeline,\n"
        "        '_get_pool',\n"
        "        AsyncMock(return_value=mock_pool),\n"
        "    ):\n"
        "        pass\n"
    )

    assert scan(check, tmp_path, source) == [
        (2, "patching the connection pool", "with patch.object(")
    ]


def test_patch_object_on_another_attribute_is_not_flagged(
    check: ModuleType, tmp_path: Path
) -> None:
    source = (
        'with patch.object(Path, "exists", return_value=False):\n'
        '    patch.object(type(settings), "ensure_ready_for")\n'
        '    patch.object(pool_factory, "get_pool_size")\n'
    )

    assert scan(check, tmp_path, source) == []


def test_ignore_marker_on_any_line_of_a_split_call(check: ModuleType, tmp_path: Path) -> None:
    source = (
        "with patch.object(\n"
        '    DiscoveryPipeline, "_get_pool"  # db-mock-check: ignore\n'
        "):\n"
        "    pass\n"
    )

    assert scan(check, tmp_path, source) == []


def test_patch_and_cursor_stub_are_still_flagged(check: ModuleType, tmp_path: Path) -> None:
    source = (
        'with patch("agency_audit.db.get_pool"):\n'
        "    conn.execute.return_value = None\n"
        "    conn.fetch.side_effect = RuntimeError  # db-mock-check: ignore\n"
    )

    assert scan(check, tmp_path, source) == [
        (1, "patching the connection pool", 'with patch("agency_audit.db.get_pool"):'),
        (
            2,
            "stubbing an asyncpg cursor method return value",
            "conn.execute.return_value = None",
        ),
    ]


@pytest.mark.parametrize("separator", ["\f", "\x1c", "\u2028"])
def test_other_line_separators_do_not_shift_lines(
    check: ModuleType, tmp_path: Path, separator: str
) -> None:
    """A string literal may hold a character that str.splitlines() breaks on."""
    source = (
        f'name = "Agency{separator}Name"\n'
        "conn.execute.return_value = None  # db-mock-check: ignore\n"
        "conn.fetch.return_value = []\n"
    )

    assert scan(check, tmp_path, source) == [
        (
            3,
            "stubbing an asyncpg cursor method return value",
            "conn.fetch.return_value = []",
        )
    ]

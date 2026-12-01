"""Tests for agency_audit.identity.rekey_websites and the ``rekey-websites`` command.

Migration 014 covers the switch from host + path keys to registrable domains
(tests/test_migration_014.py); these tests change the identity rules after
the rows are keyed, as an edit of ``website_identity.yaml`` does.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import asyncpg
import pytest
from typer.testing import CliRunner

from agency_audit import urls
from agency_audit.cli import app
from agency_audit.identity import rekey_websites
from agency_audit.places import Place, record_place

runner = CliRunner()


def _rules(**changes: frozenset[str]) -> urls.IdentityRules:
    return replace(urls.load_identity_rules(), **changes)


def _set_rules(monkeypatch: pytest.MonkeyPatch, rules: urls.IdentityRules) -> None:
    monkeypatch.setattr(urls, "identity_rules", lambda: rules)


async def _city_id(conn: asyncpg.Connection, slug: str) -> int:
    city_id: int = await conn.fetchval(
        "SELECT id FROM cities WHERE country = 'BG' AND slug = $1", slug
    )
    return city_id


async def _record(conn: asyncpg.Connection, source_id: str, url: str, city: str) -> int:
    recorded = await record_place(
        conn,
        Place(
            source="overture",
            source_id=source_id,
            url=url,
            name=source_id,
            city_id=await _city_id(conn, city),
        ),
    )
    assert recorded is not None
    return recorded.website_id


async def test_rekey_follows_a_new_split_by_country_domain(
    db_conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    website_id = await _record(db_conn, "rx-1", "https://www.remax-test-example.bg/a", "sofia")
    await _record(db_conn, "rx-2", "https://www.remax-test-example.bg/b", "plovdiv")
    await db_conn.execute(
        "UPDATE websites SET audit_status = 'audited', score = 70, phorge_task_id = 1500 "
        "WHERE id = $1",
        website_id,
    )
    _set_rules(monkeypatch, _rules(split_by_country=frozenset({"remax-test-example.bg"})))

    result = await rekey_websites(db_conn)

    assert (result.websites_rekeyed, result.places_rekeyed) == (1, 2)
    assert result.websites_readdressed == 0
    website = await db_conn.fetchrow("SELECT * FROM websites WHERE id = $1", website_id)
    assert website["url_key"] == "remax-test-example.bg|BG"
    assert (website["score"], website["phorge_task_id"]) == (70, 1500)
    keys = await db_conn.fetch("SELECT DISTINCT url_key FROM places")
    assert [k["url_key"] for k in keys] == ["remax-test-example.bg|BG"]


async def test_rekey_deletes_a_newly_excluded_domain(
    db_conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _record(db_conn, "pt-1", "https://www.portal-test-example.bg/x", "sofia")
    agency = await _record(db_conn, "ag-1", "https://agency-test-example.bg/", "sofia")
    _set_rules(
        monkeypatch,
        _rules(
            excluded_domains=urls.identity_rules().excluded_domains | {"portal-test-example.bg"}
        ),
    )

    result = await rekey_websites(db_conn)

    assert (result.websites_excluded, result.places_excluded) == (1, 1)
    ids = await db_conn.fetch("SELECT id FROM websites ORDER BY id")
    assert [r["id"] for r in ids] == [agency]
    assert await db_conn.fetchval("SELECT count(*) FROM places") == 1


async def test_rekey_with_unchanged_rules_changes_nothing(db_conn: asyncpg.Connection) -> None:
    await _record(db_conn, "tc-68", "https://madrid68.tecnocasa-test-example.bg/", "sofia")
    await _record(db_conn, "tc-12", "https://madrid12.tecnocasa-test-example.bg/x", "plovdiv")

    result = await rekey_websites(db_conn)

    assert result == type(result)(0, 0, 0, 0, 0, 0, 0)


async def test_rekey_websites_command(fresh_db: asyncpg.Connection) -> None:
    await _record(fresh_db, "a", "https://a.agency-test-example.bg/", "sofia")
    await fresh_db.execute(
        "INSERT INTO websites (url, url_key) VALUES ('https://b.agency-test-example.bg/', "
        "'b.agency-test-example.bg')"
    )

    result = await asyncio.to_thread(runner.invoke, app, ["rekey-websites"])

    assert result.exit_code == 0, result.output
    assert "1 merged" in result.output
    assert await fresh_db.fetchval("SELECT count(*) FROM websites") == 1


async def test_rekey_websites_command_stops_on_two_phorge_tasks(
    fresh_db: asyncpg.Connection,
) -> None:
    await fresh_db.execute(
        "INSERT INTO websites (url, url_key, phorge_task_id) VALUES "
        "('https://a.agency-test-example.bg/', 'a.agency-test-example.bg', 101), "
        "('https://b.agency-test-example.bg/', 'b.agency-test-example.bg', 102)"
    )

    result = await asyncio.to_thread(runner.invoke, app, ["rekey-websites"])

    assert result.exit_code == 1
    assert "T101" in result.output and "T102" in result.output
    assert await fresh_db.fetchval("SELECT count(*) FROM websites") == 2


async def _website(conn: asyncpg.Connection, url: str, key: str, audited_days_ago: int) -> int:
    website_id: int = await conn.fetchval(
        "INSERT INTO websites (url, url_key, audit_status, last_audited_at, score, audit_data) "
        "VALUES ($1, $2, 'audited', now() - make_interval(days => $3), $3, $4::jsonb) "
        "RETURNING id",
        url,
        key,
        audited_days_ago,
        f'{{"property_count": {audited_days_ago}}}',
    )
    return website_id


async def test_rekey_archives_merged_websites_and_follows_later_merges(
    db_conn: asyncpg.Connection,
) -> None:
    a = await _website(db_conn, "https://a.chain-test-example.bg/", "a.chain-test-example.bg", 9)
    b = await _website(db_conn, "https://b.chain-test-example.bg/", "b.chain-test-example.bg", 5)
    await rekey_websites(db_conn)
    # A website still on a key of older rules, audited more recently than b.
    d = await _website(db_conn, "https://www.chain-test-example.bg/", "chain-old-key", 1)

    result = await rekey_websites(db_conn)

    assert result.websites_merged == 1
    ids = await db_conn.fetch("SELECT id FROM websites")
    assert [r["id"] for r in ids] == [d]
    archived = await db_conn.fetch(
        "SELECT id, merged_into, reason, url_key, score, audit_data FROM removed_websites "
        "ORDER BY id"
    )
    assert [(r["id"], r["merged_into"], r["reason"]) for r in archived] == [
        (a, d, "merged"),
        (b, d, "merged"),
    ]
    assert [(r["url_key"], r["score"]) for r in archived] == [
        ("a.chain-test-example.bg", 9),
        ("chain-test-example.bg", 5),
    ]
    assert json.loads(archived[0]["audit_data"]) == {"property_count": 9}

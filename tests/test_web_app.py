"""Tests for the FastAPI + HTMX web dashboard (web/app.py).

Tests all routes, HTMX partials, API endpoint, template helpers, and query helpers.
Sends the requests with ``httpx.AsyncClient`` on an ``ASGITransport`` against the
real database (no DB-layer mocks).

Each test runs in a transaction that the ``pool_conn`` fixture (conftest.py)
rolls back at teardown: the canonical countries + 20 BG cities seed is present
and the mutable tables start empty.  ``get_pool()`` returns a pool over the
test's connection, and the app runs on the test's event loop, so the app sees
the rows that the test writes.  Tests seed their own websites / places
rows and query actual city IDs instead of hard-coding primary keys; no manual
cleanup is needed and exact-count assertions are safe.
"""

from __future__ import annotations

import base64
import json
import logging
import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlencode

import asyncpg
import fastmcp
import httpx
import itsdangerous
import pytest
from fastapi.routing import iter_route_contexts
from fastmcp.client.transports import StreamableHttpTransport
from starlette.datastructures import QueryParams
from starlette.middleware.sessions import SessionMiddleware

from agency_audit.audit.platform_detection import PLATFORM_RULES, platform_label
from agency_audit.claims import release_stale_claims
from agency_audit.config import settings
from agency_audit.db import get_pool
from agency_audit.loop.audits import store_audit_result
from agency_audit.phorge import ConduitError, PhorgeTask
from agency_audit.places import Place, link_phorge_task, record_place, refresh_places
from agency_audit.reviews import (
    NO_REVIEW,
    ReviewResult,
    reject_website,
    review_state,
    withdraw_rejection,
)
from agency_audit.sources import due_refresh, store_failure, store_refresh
from agency_audit.web.app import (
    WebsiteFilters,
    WebsitesPage,
    _audit_date,
    _audit_status,
    _count,
    _day_month,
    _long_date,
    _percent,
    _platform_tag,
    _population,
    _radar_tag,
    _relative_date,
    _score_badge,
    app,
)
from tests.db_helpers import insert_city, link_city

# ──────────────────────────────────────────────────────────────────────
# Client fixture — the FastAPI app runs against the per-test database
# ──────────────────────────────────────────────────────────────────────


#: The user of the session of the ``client`` fixture.
USER = {"phid": "PHID-USER-ana", "name": "Ana Ivanova"}


def _session_cookie(session: dict[str, Any]) -> str:
    """The cookie of *session*, signed as ``SessionMiddleware`` signs it: the base64
    of its JSON, signed with a timestamp with the secret key of the app."""
    [middleware] = [m for m in app.user_middleware if m.cls is SessionMiddleware]
    signer = itsdangerous.TimestampSigner(str(middleware.kwargs["secret_key"]))
    return signer.sign(base64.b64encode(json.dumps(session).encode())).decode()


def _app_client(*, signed_in: bool, user: dict[str, str] = USER) -> httpx.AsyncClient:
    """A client that runs the app on the test's event loop, with the session of
    *user* when *signed_in*, else without a session."""
    cookies = {"session": _session_cookie({"user": user})} if signed_in else None
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", cookies=cookies
    )


@pytest.fixture
async def client(pool_conn: asyncpg.Connection) -> AsyncIterator[httpx.AsyncClient]:
    """A client of the app signed in as :data:`USER`, whose ``get_pool()`` returns the
    pool of ``pool_conn``.

    ``TestClient`` would run the app on an event loop of its own, which cannot
    use the test's connection.
    """
    async with _app_client(signed_in=True) as client:
        yield client


@pytest.fixture
async def anonymous_client(pool_conn: asyncpg.Connection) -> AsyncIterator[httpx.AsyncClient]:
    """A client of the app without a session, as the ``client`` fixture otherwise."""
    async with _app_client(signed_in=False) as client:
        yield client


# ──────────────────────────────────────────────────────────────────────
# Seeding helpers — write on pool_conn, the connection that the app's
# get_pool() uses too, so the app sees the rows.
# ──────────────────────────────────────────────────────────────────────


@pytest.fixture
async def sofia_city_id(pool_conn: asyncpg.Connection) -> int:
    """Sofia's primary key in this test's database."""
    sid: int | None = await pool_conn.fetchval(
        "SELECT id FROM cities WHERE country = 'BG' AND slug = 'sofia'"
    )
    assert sid is not None, "Sofia must exist in the seeded database"
    return sid


@pytest.fixture
async def _test_website(pool_conn: asyncpg.Connection) -> int:
    """Insert a test website and return its id."""
    row = await pool_conn.fetchrow(
        """\
        INSERT INTO websites (url, url_key, label, score, audit_data, audit_status, last_audited_at)
        VALUES ('https://test-website.example.com', 'test-website.example.com', 'Test Agency', 75,
                '{"score":75,"modules":{}}', 'audited', now())
        RETURNING id\
        """
    )
    website_id: int = row["id"]
    return website_id


@pytest.fixture
async def _test_website_with_listing_fields(
    pool_conn: asyncpg.Connection, sofia_city_id: int
) -> int:
    """Insert a test website with listings_have_prices and listings_have_locations
    set to true in audit_data, and link it to Sofia."""
    audit_data = {
        "score": 80,
        "listings_have_prices": True,
        "listings_have_locations": True,
        "listings_have_images": False,
    }
    row = await pool_conn.fetchrow(
        """\
        INSERT INTO websites (url, url_key, label, score, audit_data, audit_status, last_audited_at)
        VALUES ($1, $2, $3, $4, $5, 'audited', now())
        RETURNING id\
        """,
        "https://price-location-test.example.com",
        "price-location-test.example.com",
        "Price & Location Agency",
        80,
        json.dumps(audit_data),
    )
    website_id: int = row["id"]
    await link_city(pool_conn, website_id, sofia_city_id)
    return website_id


async def _bg_city_id(conn: asyncpg.Connection, slug: str) -> int:
    """The id of the seeded BG city with this slug."""
    city_id: int = await conn.fetchval(
        "SELECT id FROM cities WHERE country = 'BG' AND slug = $1", slug
    )
    return city_id


@pytest.fixture
async def _seed_bg_website(pool_conn: asyncpg.Connection) -> int:
    """Insert a test website linked to Sofia and return its id."""
    city_id = await pool_conn.fetchval(
        "SELECT id FROM cities WHERE country = 'BG' AND slug = 'sofia'"
    )
    assert city_id is not None, "Sofia must exist in the seeded database"
    row = await pool_conn.fetchrow(
        """\
        INSERT INTO websites (url, url_key, label, score, audit_status, last_audited_at)
        VALUES ('https://test-bg.example.com', 'test-bg.example.com',
            'Example BG Agency', 42, 'audited', now())
        RETURNING id\
        """
    )
    website_id: int = row["id"]
    await link_city(pool_conn, website_id, city_id)
    return website_id


@pytest.fixture
async def _test_brussels_city(pool_conn: asyncpg.Connection) -> int:
    """Insert a test Brussels (BE) city and return its id."""
    return await insert_city(
        pool_conn, "test-brussels", 1000000, country="BE", label="Brussels (test)"
    )


# ──────────────────────────────────────────────────────────────────────
# Template helpers (no database needed)
# ──────────────────────────────────────────────────────────────────────

_AUDITED_AT = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("score", "last_audited_at", "level"),
    [
        (50, _AUDITED_AT, "High"),
        (49, _AUDITED_AT, "Mid"),
        (20, _AUDITED_AT, "Mid"),
        (19, _AUDITED_AT, "Low"),
        (-5, _AUDITED_AT, "Low"),
        (0, None, "None"),
    ],
)
def test_score_badge_level(score: int, last_audited_at: datetime | None, level: str) -> None:
    """The badge of an audited website has the level of its score; a website without an
    audit, whose score is 0 by default, has none and shows a dash."""
    badge = str(_score_badge(score, last_audited_at))

    match = re.fullmatch(
        r'<span class="score-badge score-(\w+)" title="[^"]*">([^<]*)</span>', badge
    )
    assert match is not None
    assert match.groups() == (level.lower(), "—" if level == "None" else str(score))


@pytest.mark.parametrize(
    ("average", "audited", "level", "text"),
    [
        (Decimal("49.50"), True, "high", "50"),
        # A half rounds up, not to the even number: 48.50 shows as 49 and 18.50 as 19.
        (Decimal("48.50"), True, "mid", "49"),
        (Decimal("18.50"), True, "low", "19"),
        (Decimal("19.40"), True, "low", "19"),
        (Decimal("0.00"), False, "none", "—"),
    ],
)
def test_score_badge_of_an_average(average: Decimal, audited: bool, level: str, text: str) -> None:
    """An average shows rounded, with the level of the figure shown; without an audited
    website it is a dash."""
    badge = str(_score_badge(average, audited))

    assert f'class="score-badge score-{level}"' in badge
    assert badge.endswith(f">{text}</span>")


@pytest.mark.parametrize(
    ("status", "css", "name"),
    [
        ("pending", "pending", "Pending"),
        ("auditing", "auditing", "Auditing"),
        ("audited", "audited", "Audited"),
        ("failed", "failed", "Failed"),
        ("unknown_status", "pending", "Unknown status"),
    ],
)
def test_audit_status(status: str, css: str, name: str) -> None:
    """A status is a dot in the colour of the status and its name."""
    assert str(_audit_status(status)) == (
        f'<span class="audit-status audit-status-{css}">'
        f'<span class="audit-status-dot" aria-hidden="true"></span>{name}</span>'
    )


@pytest.mark.parametrize(
    ("supported", "css", "title"),
    [(True, "supported", "Supported"), (False, "unsupported", "Not supported")],
)
def test_platform_tag(supported: bool, css: str, title: str) -> None:
    """The tag names the platform and says in its title whether it is supported, never
    by what."""
    assert str(_platform_tag("zabun", supported)) == (
        f'<span class="platform-tag platform-tag-{css}" title="{title}">Zabun / SkarabeeCMS</span>'
    )


def test_radar_tag() -> None:
    """The In Real Estate Radar tag is a check mark and the task number, linked to the
    task."""
    tag = str(_radar_tag(1452))

    assert tag.startswith(f'<a class="radar-tag" href="{settings.phorge_url}/T1452"')
    assert re.search(r"<svg [^>]*aria-hidden=\"true\">.*</svg>T1452</a>$", tag)


def test_population_filter() -> None:
    assert _population(1286383) == "1,286,383"
    assert _population(None) == "—"


def test_percentages_and_dates_of_the_overview() -> None:
    """Percentages are whole with a half rounded up, and dates are a day and a month,
    as in the design."""
    assert _percent(4485, 34590) == "13 %"
    assert _percent(1, 8) == "13 %"  # 12.5
    assert _percent(0, 24) == "0 %"
    assert _percent(3, 0) == "—"
    assert _day_month(datetime(2026, 12, 1, 23, 0, tzinfo=UTC)) == "1 Dec"


@pytest.mark.parametrize(
    ("number", "text"),
    [(0, "0"), (50, "50"), (1208, "1\u00a0208"), (1234567, "1\u00a0234\u00a0567")],
)
def test_count_filter(number: int, text: str) -> None:
    """A count separates the thousands with a no-break space, as the design does."""
    assert _count(number) == text


@pytest.mark.parametrize(
    ("before", "text"),
    [
        (timedelta(seconds=-30), "just now"),
        (timedelta(seconds=59), "just now"),
        (timedelta(minutes=1), "1 minute ago"),
        (timedelta(minutes=59, seconds=59), "59 minutes ago"),
        (timedelta(hours=1), "1 hour ago"),
        (timedelta(hours=23), "23 hours ago"),
        (timedelta(days=2, hours=5), "2 days ago"),
        (timedelta(days=7), "1 week ago"),
        (timedelta(days=29), "4 weeks ago"),
        (timedelta(days=30), "1 month ago"),
        (timedelta(days=364), "12 months ago"),
        (timedelta(days=800), "2 years ago"),
    ],
)
def test_relative_date(before: timedelta, text: str) -> None:
    """A relative date is in its longest whole unit; a time in the future is "just now"."""
    assert _relative_date(_AUDITED_AT - before, _AUDITED_AT) == text


def test_audit_date() -> None:
    """The audit date is relative, with the date and time in UTC in its title; a dash
    without an audit."""
    audited_at = datetime.now(UTC) - timedelta(days=3, minutes=5)

    assert str(_audit_date(audited_at)) == (
        f'<time datetime="{audited_at.isoformat()}"'
        f' title="{audited_at:%Y-%m-%d %H:%M} UTC">3 days ago</time>'
    )
    assert str(_audit_date(None)) == '<span class="text-muted" title="Not audited yet">—</span>'


# ──────────────────────────────────────────────────────────────────────
# Route: / (overview)
# ──────────────────────────────────────────────────────────────────────


async def test_overview_route_templates_exist(client: httpx.AsyncClient) -> None:
    """Sanity check: the overview page renders with real (seeded) data."""
    response = await client.get("/")
    assert response.status_code == 200
    assert "<html" in response.text.lower() or "DOCTYPE" in response.text


def _text(html: str) -> str:
    """*html* without its tags, its white space collapsed."""
    return " ".join(re.sub(r"<[^>]+>", " ", html).split())


def _coverage_rows(html: str) -> dict[str, str]:
    """The text of each row of the City coverage by country table in *html*, by ISO code,
    in the order of the table."""
    return {
        iso: _text(row)
        for iso, row in re.findall(r'<tr id="coverage-(\w+)">(.*?)</tr>', html, re.DOTALL)
    }


def _stat_cards(html: str) -> dict[str, tuple[str, str]]:
    """The figure and the text below it of each stat card in *html*, by its label: the
    caption, or the text of the bar of the Audited card for screen readers and its
    legend."""
    return {
        label: (_text(figure), _text(below))
        for label, figure, below in re.findall(
            r'<div class="stat-label">(.*?)</div>\s*<div class="stat-figure">(.*?)</div>'
            r"(.*?)</div></div>",
            html,
            re.DOTALL,
        )
    }


async def test_overview_lists_the_city_coverage_of_each_active_country(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection, sofia_city_id: int
) -> None:
    """The Overview lists each active country, in discovery order, with its websites, its
    cities covered and their percentage, and its average score; it has no chart."""
    await insert_city(pool_conn, "test-ghent", settings.city_min_population, country="BE")
    # An inactive country counts in no figure of the Overview.
    await insert_city(pool_conn, "test-berlin", settings.city_min_population, country="DE")
    in_radar = await pool_conn.fetchval(
        "INSERT INTO websites (url, url_key, label, score, audit_status, last_audited_at,"
        " phorge_task_id) VALUES ('https://radar.example.bg', 'radar.example.bg', 'Radar', 61,"
        " 'audited', now(), 7) RETURNING id"
    )
    await link_city(pool_conn, in_radar, sofia_city_id)

    for url in ("/", "/htmx/stats"):
        html = (await client.get(url)).text

        # A list of the items, so that the order of the rows counts.
        assert list(_coverage_rows(html).items()) == [
            ("ES", "Spain 0 — — Not refreshed yet"),
            ("BE", "Belgium 0 0 of 1 · 0 % — Not refreshed yet"),
            ("BG", "Bulgaria 1 1 of 20 · 5 % 61 Not refreshed yet"),
            ("RS", "Serbia 0 — — Not refreshed yet"),
        ], url
        assert 'href="/countries/bulgaria">Bulgaria</a>' in html
        assert '<div class="progress-bar bg-success" style="width: 5.0%"></div>' in html
        assert '<div class="coverage-target" style="left: 20%"></div>' in html
        assert '<a class="card-header-link" href="/countries">All countries</a>' in html
        assert "Cities covered · target 20 %" in html
        assert _stat_cards(html) == {
            "Websites discovered": ("1", "in 4 countries and 21 cities"),
            "Audited": (
                "1",
                "1 audited, 0 failed and 0 waiting of 1 websites discovered 0 failed 0 waiting",
            ),
            "Cities covered": ("1", "5 % of 21 cities, target 20 %"),
            "Average score": ("61.0", "of the audited websites, out of 100"),
            "In Real Estate Radar": ("1", "websites chosen for Real Estate Radar"),
        }
        assert "chart" not in html.lower()
        assert "<canvas" not in html


async def _log_tick(conn: asyncpg.Connection, run_type: str, ago: timedelta) -> datetime:
    """Write the ``audit_log`` row of a run of *run_type* that finished *ago*, as
    ``loop/tracking.py`` writes it at the end of the run; return its end, to the
    minute."""
    finished_at = (datetime.now(UTC) - ago).replace(second=0, microsecond=0)
    await conn.execute(
        "INSERT INTO audit_log (run_type, started_at, finished_at, duration_seconds)"
        " VALUES ($1, $2::timestamptz - interval '20 seconds', $2, 20)",
        run_type,
        finished_at,
    )
    return finished_at


def _tick_alert(html: str) -> str | None:
    """The text of the alert that no tick has finished in *html*, or None."""
    match = re.search(
        r'<div class="alert alert-danger tick-alert" role="alert" id="tick-alert">(.*?)</div>',
        html,
        re.DOTALL,
    )
    return _text(match[1]) if match else None


async def test_overview_says_since_when_no_tick_has_finished(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection
) -> None:
    """The alert names the end of the last tick once it is more than 2 hours ago, above
    the stat cards; a newer run of another kind changes nothing, and without any tick,
    as in a new installation, there is no alert."""

    async def alerts() -> list[str | None]:
        return [_tick_alert((await client.get(url)).text) for url in ("/", "/htmx/stats")]

    # A run of another kind is not a tick.
    await _log_tick(pool_conn, "audit", timedelta(hours=5))
    assert await alerts() == [None, None]

    last_tick = await _log_tick(pool_conn, "tick", timedelta(hours=3))
    await _log_tick(pool_conn, "tick", timedelta(hours=4))
    await _log_tick(pool_conn, "audit", timedelta(minutes=5))
    expected = (
        f"No tick has finished since {last_tick.day} {last_tick:%b %Y, %H:%M}. One normally"
        " finishes every hour, so audits and places refreshes may have stopped."
    )
    assert await alerts() == [expected, expected]
    html = (await client.get("/")).text
    assert html.index('id="tick-alert"') < html.index('class="stat-label"')

    await _log_tick(pool_conn, "tick", timedelta(hours=1))
    assert await alerts() == [None, None]


async def test_overview_shows_the_failed_refreshes_of_the_active_countries(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection
) -> None:
    """A failed refresh of an active country has its alert above the stats and its date in
    the row of its country; an inactive country has neither."""
    await store_refresh(pool_conn, "overture", "ES", "2026-11-18.0", 50115)
    await store_refresh(pool_conn, "overture", "BG", "2026-10-21.0", 900)
    await store_failure(pool_conn, "overture", "BG", "2026-11-18.0", "the S3 read timed out")
    await store_failure(pool_conn, "osm", "DE", "2026-12", "no extract")
    await pool_conn.execute("UPDATE place_refreshes SET refreshed_at = '2026-12-21 02:00+00'")
    await pool_conn.execute("UPDATE place_refresh_failures SET failed_at = '2026-12-20 10:00+00'")

    html = (await client.get("/")).text

    assert _alert(html, "overture", "BG") == (
        "alert-danger",
        "The refresh of Bulgaria from Overture Maps release 2026-11-18.0 failed on 2026-12-20:"
        " the S3 read timed out Next automatic try from 2026-12-27. Retry at the next tick",
    )
    assert html.index('id="refresh-failure-overture-BG"') < html.index('id="overview-stats"')
    assert "refresh-failure-osm-DE" not in html
    rows = _coverage_rows(html)
    assert rows["ES"].endswith(" Refreshed 21 Dec")
    assert rows["BG"].endswith(" Refresh failed 20 Dec")
    assert '<span class="text-danger fw-semibold">Refresh failed 20 Dec</span>' in html
    assert "Germany" not in html


async def test_overview_reloads_its_stats_audits_and_places_every_minute(
    client: httpx.AsyncClient,
) -> None:
    """The stats, the websites audited last and the places discovered last reload every
    60 seconds, without a button."""
    html = (await client.get("/")).text

    assert '<div id="overview-stats" hx-get="/htmx/stats" hx-trigger="every 60s">' in html
    assert '<div id="recent-audits" hx-get="/htmx/recent-audits" hx-trigger="every 60s">' in html
    assert html.index('id="recent-audits"') < html.index('id="recent-activity"')
    assert (
        '<div id="recent-activity" hx-get="/htmx/recent-activity" hx-trigger="every 60s">' in html
    )
    # The top bar holds the button of the user menu.
    main = html.split('<main class="page">', 1)[1]
    assert "<button" not in main
    assert "htmx-indicator" not in main


async def test_audited_card_shows_the_failed_and_waiting_websites(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection
) -> None:
    """The bar of the Audited card has a part for the audited, failed and waiting
    websites, as long as its count; waiting is pending and auditing. ``/api/stats``
    returns the same counts."""
    html = (await client.get("/htmx/stats")).text
    assert re.search(r'<div class="audited-bar audited-bar-empty" id="audited-bar">\s*<span', html)

    await pool_conn.execute(
        """
        INSERT INTO websites (url, url_key, label, audit_status, last_audited_at,
                              audit_claimed_at)
        SELECT 'https://' || s || '.example', s || '.example', s, s,
               CASE WHEN s = 'audited' THEN now() END,
               CASE WHEN s = 'auditing' THEN now() END
        FROM unnest(ARRAY['pending', 'auditing', 'audited', 'failed']) AS s
        """
    )

    for url in ("/", "/htmx/stats"):
        html = (await client.get(url)).text
        assert _stat_cards(html)["Audited"] == (
            "1",
            "1 audited, 1 failed and 2 waiting of 4 websites discovered 1 failed 2 waiting",
        ), url
        assert re.findall(
            r'<div class="audited-bar-(\w+)" style="flex-grow: (\d+)"></div>', html
        ) == [
            ("audited", "1"),
            ("failed", "1"),
            ("waiting", "2"),
        ]
        assert '<span class="audit-status audit-status-failed">' in html

    data = (await client.get("/api/stats")).json()
    assert (
        data["websites_total"],
        data["websites_audited"],
        data["websites_failed"],
        data["websites_pending"],
        data["websites_waiting"],
    ) == (4, 1, 1, 1, 2)


def _score_bars(html: str) -> list[tuple[str, str, str, str]]:
    """The label, level, width and count of each bar of the score distribution in *html*."""
    return re.findall(
        r'<span class="score-bar-label">(.*?)</span>.*?'
        r'<div class="score-bar score-bar-(\w+)" style="width: ([\d.]+)%"></div>.*?'
        r'<span class="score-bar-count">(.*?)</span>',
        html,
        re.DOTALL,
    )


async def test_overview_draws_the_score_distribution_as_bars(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection
) -> None:
    """A bar per score bucket, best first, in the colour of its level, as long as its
    count against the largest; an empty bucket has an empty bar."""
    await pool_conn.execute(
        """
        INSERT INTO websites (url, url_key, label, score, audit_status, last_audited_at)
        SELECT 'https://' || k || '.example.com', k || '.example.com', k, s, 'audited', now()
        FROM (VALUES ('a', 30), ('b', 45), ('c', 20), ('d', 10), ('e', -5)) AS v (k, s)
        """
    )

    html = (await client.get("/")).text

    assert _score_bars(html) == [
        ("50 – 100", "high", "0.0", "0"),
        ("20 – 49", "mid", "100.0", "3"),
        ("0 – 19", "low", "33.3", "1"),
        ("Below 0", "none", "33.3", "1"),
    ]
    assert "5 audited websites" in _text(html)


# ──────────────────────────────────────────────────────────────────────
# Route: /countries
# ──────────────────────────────────────────────────────────────────────


async def test_countries_route(client: httpx.AsyncClient) -> None:
    """Countries page renders with seeded active countries."""
    response = await client.get("/countries")
    assert response.status_code == 200


async def test_countries_show_the_refresh_of_each_source(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection
) -> None:
    """A country shows its last refresh, and the attempt that failed since."""
    no_cities = "RS has no cities: import them first with agency-audit import-cities"
    long_error = "IO Error: " + "x" * 200
    await store_refresh(pool_conn, "overture", "ES", "2026-11-18.0", 50115)
    await store_refresh(pool_conn, "overture", "BG", "2026-10-21.0", 900)
    await store_failure(pool_conn, "overture", "BG", "2026-11-18.0", long_error)
    await store_failure(pool_conn, "overture", "RS", "2026-11-18.0", no_cities)

    countries = (await client.get("/countries")).text
    bg = (await client.get("/countries/bulgaria")).text
    be = (await client.get("/countries/belgium")).text

    date = r"\d{4}-\d{2}-\d{2}"
    cells = {
        iso: " ".join(re.sub(r"<[^>]+>", " ", cell).split())
        for iso, cell in re.findall(
            r'href="/countries/([\w-]+)".*?<td class="text-nowrap">(.*?)</td>', countries, re.DOTALL
        )
    }
    assert "<th>Places refreshed</th>" in countries
    # The table has the date and a badge; the error is on the page of the country.
    assert re.fullmatch(date, cells["spain"])
    assert re.fullmatch(rf"{date} Refresh failed", cells["bulgaria"])
    assert cells["serbia"] == "— Refresh failed"
    assert cells["belgium"] == "—"
    assert "has no cities" not in countries
    assert "IO Error" not in countries
    assert re.search(
        rf"Places last refreshed on {date} from Overture Maps release 2026-10-21\.0\.", bg
    )
    assert re.search(
        rf"The refresh of Bulgaria from Overture Maps release 2026-11-18\.0 failed on {date}:"
        r" IO Error: x{200}\s",
        bg,
    )
    assert "refreshed" not in be
    assert "failed" not in be


def _alert(html: str, source: str, iso: str) -> tuple[str, str]:
    """The colour and the text, without tags, of the alert of a failed refresh in *html*."""
    match = re.search(
        rf'<div class="alert (alert-\w+)[^"]*" role="alert"\s+id="refresh-failure-{source}-{iso}">'
        r"(.*?</div>\s*</div>\s*(?:<button.*?</button>\s*)?)</div>",
        html,
        re.DOTALL,
    )
    assert match is not None, html
    return match[1], " ".join(re.sub(r"<[^>]+>", " ", match[2]).split())


async def test_a_failed_refresh_offers_a_retry_at_the_next_tick(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection
) -> None:
    """The alert gives the error and the next automatic try, with the button of an active
    country; an inactive country has no button."""
    await store_failure(pool_conn, "overture", "BG", "2026-11-18.0", "IO Error")
    await store_failure(pool_conn, "osm", "DE", "2026-12", "no extract")
    await pool_conn.execute("UPDATE place_refresh_failures SET failed_at = '2026-12-20 10:00+00'")

    bg = (await client.get("/countries/bulgaria")).text
    de = (await client.get("/countries/germany")).text

    assert _alert(bg, "overture", "BG") == (
        "alert-danger",
        "The refresh of Bulgaria from Overture Maps release 2026-11-18.0 failed on 2026-12-20:"
        " IO Error"
        " Next automatic try from 2026-12-27. Retry at the next tick",
    )
    assert 'hx-post="/htmx/refresh-failure/overture/BG/retry"' in bg
    assert _alert(de, "osm", "DE") == (
        "alert-danger",
        "The refresh of Germany from OpenStreetMap release 2026-12 failed on 2026-12-20:"
        " no extract"
        " The tick tries again once the country is active.",
    )
    assert "/retry" not in de


async def test_the_retry_route_queues_the_retry(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection
) -> None:
    """The route sets retry_requested_at and returns the alert in its queued state; a
    repeated request keeps the time of the first."""
    await store_failure(pool_conn, "overture", "BG", "2026-11-18.0", "IO Error")
    await pool_conn.execute("UPDATE place_refresh_failures SET failed_at = '2026-12-20 10:00+00'")

    response = await client.post("/htmx/refresh-failure/overture/bg/retry")

    assert response.status_code == 200
    assert _alert(response.text, "overture", "BG") == (
        "alert-primary",
        "The refresh of Bulgaria from Overture Maps release 2026-11-18.0 failed on 2026-12-20:"
        " IO Error"
        " Retry queued for the next tick, within the hour.",
    )
    assert "<button" not in response.text
    page = (await client.get("/countries/bulgaria")).text
    assert _alert(page, "overture", "BG") == _alert(response.text, "overture", "BG")

    await pool_conn.execute(
        "UPDATE place_refresh_failures SET retry_requested_at = '2026-12-20 11:00+00'"
    )
    again = await client.post("/htmx/refresh-failure/overture/BG/retry")
    assert again.status_code == 200
    assert (
        str(await pool_conn.fetchval("SELECT retry_requested_at FROM place_refresh_failures"))
        == "2026-12-20 11:00:00+00:00"
    )


async def test_the_retry_route_refuses_an_unknown_failure_and_an_inactive_country(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection
) -> None:
    await store_failure(pool_conn, "osm", "DE", "2026-12", "no extract")

    assert (await client.post("/htmx/refresh-failure/overture/BG/retry")).status_code == 404
    assert (await client.post("/htmx/refresh-failure/overture/DE/retry")).status_code == 404
    assert (await client.post("/htmx/refresh-failure/osm/DE/retry")).status_code == 409
    assert await pool_conn.fetchval("SELECT retry_requested_at FROM place_refresh_failures") is None


async def test_a_retried_failure_is_due_at_the_next_tick_until_it_fails_again(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection
) -> None:
    """A country whose refresh failed an hour ago is not due; once the retry route has been
    called for it, it is due before a country never refreshed; a new failure makes it wait
    again."""
    overture = {"overture": "2026-11-18.0"}
    await store_failure(pool_conn, "overture", "BG", "2026-11-18.0", "IO Error")
    await pool_conn.execute(
        "UPDATE place_refresh_failures SET failed_at = now() - interval '1 hour'"
    )
    assert await due_refresh(pool_conn, overture, ["BG"]) is None
    assert await due_refresh(pool_conn, overture, ["BG", "BE"]) == ("overture", "BE")

    assert (await client.post("/htmx/refresh-failure/overture/BG/retry")).status_code == 200
    assert await due_refresh(pool_conn, overture, ["BE", "BG"]) == ("overture", "BG")

    await store_failure(pool_conn, "overture", "BG", "2026-11-18.0", "IO Error again")
    assert await due_refresh(pool_conn, overture, ["BG"]) is None
    assert await due_refresh(pool_conn, overture, ["BE", "BG"]) == ("overture", "BE")


async def test_countries_rows_link_to_country(client: httpx.AsyncClient) -> None:
    """Each country row has a real link to its page by its slug, not a script handler."""
    response = await client.get("/countries")
    links = re.findall(r'<a href="(/countries/[^"]*)"', response.text)
    assert len(links) == 44
    assert "/countries/bulgaria" in links
    assert "/countries/bosnia-and-herzegovina" in links
    assert 'href="/country/' not in response.text
    assert "onclick" not in response.text


def _country_rows(html: str) -> dict[str, str]:
    """The text of each country row of the Countries table, by ISO code, in table order."""
    return {
        iso: " ".join(re.sub(r"<[^>]+>", " ", row).split())
        for iso, row in re.findall(r'<tr[^>]*id="country-(\w+)"[^>]*>(.*?)</tr>', html, re.DOTALL)
    }


async def test_countries_list_every_country_by_discovery_rank(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection
) -> None:
    """The inactive countries are listed too, in discovery_rank order, not by name."""
    # Albania, first by name, swaps rank 38 with Spain.
    await pool_conn.execute("UPDATE countries SET discovery_rank = 0 WHERE iso = 'AL'")
    await pool_conn.execute("UPDATE countries SET discovery_rank = 38 WHERE iso = 'ES'")
    await pool_conn.execute("UPDATE countries SET discovery_rank = 1 WHERE iso = 'AL'")
    ranked = [
        row["iso"]
        for row in await pool_conn.fetch("SELECT iso FROM countries ORDER BY discovery_rank")
    ]

    html = (await client.get("/countries")).text
    rows = _country_rows(html)

    assert list(rows) == ranked
    assert len(rows) == 44
    assert rows["AL"].startswith("1 Albania (AL)")
    assert rows["ES"].startswith("38 Spain (ES)")
    assert _active_switch(html, "AL") == (False, "Activate Albania")
    assert _active_switch(html, "ES") == (True, "Deactivate Spain")


def _active_switch(html: str, iso: str) -> tuple[bool, str]:
    """Whether the Active switch in the row of *iso* is on, and its title (the action)."""
    row = re.search(rf'id="country-{iso}".*?</tr>', html, re.DOTALL)
    assert row is not None
    switch = re.search(r'<input class="form-check-input"[^>]*>', row.group())
    assert switch is not None
    title = re.search(r'title="([^"]*)"', switch.group())
    assert title is not None
    return " checked" in switch.group(), title.group(1)


def _coverage_bar(html: str, iso: str) -> tuple[str, str]:
    """The colour class and the width of the city coverage bar in the row of *iso*."""
    row = re.search(rf'id="country-{iso}".*?</tr>', html, re.DOTALL)
    assert row is not None
    bar = re.search(r'class="progress-bar (bg-\w+)" style="width: ([\d.]+%)"', row.group())
    assert bar is not None
    return bar.group(1), bar.group(2)


async def test_countries_show_city_coverage_and_websites_audited(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection, sofia_city_id: int
) -> None:
    """Of the cities of at least city_min_population, those with a website that has a
    Phorge task, against the target; the websites with a place in the country, audited
    of all."""
    cities = [
        await insert_city(pool_conn, f"be-city-{n}", 100_000 - n, country="BE") for n in range(5)
    ]
    town = await insert_city(pool_conn, "be-town", settings.city_min_population - 1, country="BE")
    no_population = await insert_city(pool_conn, "be-village", None, country="BE")
    websites = []
    for n, status in enumerate(["audited", "pending", "audited", "failed"]):
        websites.append(
            await pool_conn.fetchval(
                "INSERT INTO websites (url, url_key, label, score, audit_status, last_audited_at) "
                "VALUES ($1, $2, 'Agency', $3, $4, CASE WHEN $4 = 'audited' THEN now() END)"
                " RETURNING id",
                f"https://be-{n}.example.com",
                f"be-{n}.example.com",
                40 + n,
                status,
            )
        )
    # Websites 0 and 2 have a Phorge task.
    await pool_conn.execute(
        "UPDATE websites SET phorge_task_id = 1000 + id WHERE id = ANY($1::int[])",
        [websites[0], websites[2]],
    )
    # A website with a task in the largest city, one without a task in the second,
    # one with a task in a town below the threshold and one in a city without a
    # population: 1 of the 5 cities has a website with a task, the target.
    await link_city(pool_conn, websites[0], cities[0])
    await link_city(pool_conn, websites[1], cities[1])
    await link_city(pool_conn, websites[2], town)
    await link_city(pool_conn, websites[3], no_population)
    # A website in two Belgian cities counts once, in the total and in the average.
    await link_city(pool_conn, websites[2], no_population)
    # A website in Belgium and in Bulgaria counts in both.
    await link_city(pool_conn, websites[0], sofia_city_id)
    # A website whose place is in Belgium but in no city counts in the websites,
    # not in the cities.
    await pool_conn.execute(
        "INSERT INTO websites (url, url_key, label, audit_status) "
        "VALUES ($1, $2, 'Agency', 'pending')",
        "https://be-cityless.example.com",
        "be-cityless.example.com",
    )
    await pool_conn.execute(
        "INSERT INTO places (source, source_id, url, url_key, name, country) "
        "VALUES ('osm', 'be-cityless', $1, $2, 'Agency', 'BE')",
        "https://be-cityless.example.com",
        "be-cityless.example.com",
    )

    html = (await client.get("/countries")).text
    rows = _country_rows(html)

    # Rank, country, cities covered, websites audited, average score, refresh.
    assert rows["BE"] == "2 Belgium (BE) 1 / 5 2 / 5 41 —"
    # Sofia is 1 of the 20 seeded Bulgarian cities.
    assert rows["BG"] == "3 Bulgaria (BG) 1 / 20 1 / 1 40 —"
    # A country without cities and websites.
    assert rows["DE"] == "4 Germany (DE) — 0 / 0 — —"
    # The bar is green from the target of 20% on.
    assert _coverage_bar(html, "BE") == ("bg-success", "20.0%")
    assert _coverage_bar(html, "BG") == ("bg-warning", "5.0%")
    assert 'class="coverage-target" style="left: 20%"' in html


async def test_countries_bar_below_the_target_by_less_than_a_tenth(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection
) -> None:
    """80 of 401 cities, 19.95%, shows as 20.0% but stays below the target of 20%."""
    website = await pool_conn.fetchval(
        "INSERT INTO websites (url, url_key, label, phorge_task_id) "
        "VALUES ('https://rs.example.com', 'rs.example.com', 'Agency', 1000) RETURNING id"
    )
    for n in range(401):
        city = await insert_city(pool_conn, f"rs-city-{n}", 100_000 - n, country="RS")
        if n < 80:
            await link_city(pool_conn, website, city)

    html = (await client.get("/countries")).text

    assert "80 / 401" in _country_rows(html)["RS"]
    assert _coverage_bar(html, "RS") == ("bg-warning", "20.0%")


async def test_country_active_switch_activates_and_deactivates_the_country(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection
) -> None:
    """The switch sets countries.active and returns the updated row; repeating it changes
    nothing."""
    activated = await client.post("/htmx/country/de/active", data={"active": "true"})
    active_after_activation = await pool_conn.fetchval(
        "SELECT active FROM countries WHERE iso = 'DE'"
    )
    again = await client.post("/htmx/country/DE/active", data={"active": "true"})
    deactivated = await client.post("/htmx/country/DE/active", data={"active": "false"})

    assert activated.status_code == 200
    assert active_after_activation is True
    assert re.fullmatch(
        r'\s*<tr class="position-relative" id="country-DE">.*</tr>\s*', activated.text, re.DOTALL
    )
    assert _country_rows(activated.text)["DE"] == "4 Germany (DE) — 0 / 0 — —"
    assert _active_switch(activated.text, "DE") == (True, "Deactivate Germany")
    assert 'if (!confirm("Deactivate Germany? The tick' in activated.text
    assert 'hx-vals=\'{"active": "false"}\'' in activated.text
    assert again.text == activated.text

    assert deactivated.status_code == 200
    assert _active_switch(deactivated.text, "DE") == (False, "Activate Germany")
    assert 'if (!confirm("Activate Germany? The tick' in deactivated.text
    assert 'hx-vals=\'{"active": "true"}\'' in deactivated.text
    assert 'hx-post="/htmx/country/DE/active"' in deactivated.text
    assert await pool_conn.fetchval("SELECT active FROM countries WHERE iso = 'DE'") is False
    # The other countries keep their state.
    assert await pool_conn.fetchval("SELECT count(*) FROM countries WHERE active") == 4


async def test_country_active_toggle_of_unknown_country_404(client: httpx.AsyncClient) -> None:
    response = await client.post("/htmx/country/XX/active", data={"active": "true"})
    assert response.status_code == 404


async def test_country_active_toggle_needs_a_boolean(client: httpx.AsyncClient) -> None:
    response = await client.post("/htmx/country/DE/active", data={"active": "maybe"})
    assert response.status_code == 422


# ──────────────────────────────────────────────────────────────────────
# Route: /countries/{country_slug}
# ──────────────────────────────────────────────────────────────────────


async def test_country_detail_route_found(client: httpx.AsyncClient) -> None:
    """Country detail page for a seeded country (BG)."""
    response = await client.get("/countries/bulgaria")
    assert response.status_code == 200
    assert '<h1 class="page-title">Bulgaria</h1>' in response.text
    assert ">No websites discovered yet</td>" in response.text
    assert "websites-footer" not in response.text


@pytest.mark.parametrize(
    "path", ["/countries/no-such-country", "/countries/BG", "/countries/Bulgaria", "/country/BG"]
)
async def test_country_detail_route_not_found(client: httpx.AsyncClient, path: str) -> None:
    """An unknown slug is 404, and so are the ISO code and the old /country/{iso} URL."""
    response = await client.get(path)
    assert response.status_code == 404


async def test_country_detail_cities_link_to_city_page(client: httpx.AsyncClient) -> None:
    """The city name in the Cities table links to the city page, under the country slug."""
    response = await client.get("/countries/bulgaria")
    assert '<a href="/countries/bulgaria/sofia"' in response.text
    assert 'href="/country/' not in response.text


async def test_country_of_several_words_links_to_its_city_page(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection
) -> None:
    """A country whose label has several words has a slug with dashes in its URLs."""
    await insert_city(pool_conn, "sarajevo", 275000, country="BA", label="Sarajevo")
    country = await client.get("/countries/bosnia-and-herzegovina")
    city = await client.get("/countries/bosnia-and-herzegovina/sarajevo")
    assert country.status_code == 200
    assert '<a href="/countries/bosnia-and-herzegovina/sarajevo"' in country.text
    assert city.status_code == 200
    assert 'href="/countries/bosnia-and-herzegovina"' in city.text


# ──────────────────────────────────────────────────────────────────────
# Route: /countries/{country_slug}/{city_slug}
# ──────────────────────────────────────────────────────────────────────


@pytest.fixture
async def _seed_plovdiv_website(pool_conn: asyncpg.Connection) -> int:
    """Insert a test website linked to Plovdiv and return its id."""
    website_id: int = await pool_conn.fetchval(
        """\
        INSERT INTO websites (url, url_key, label, score, audit_status, last_audited_at)
        VALUES ('https://test-plovdiv.example.com', 'test-plovdiv.example.com',
            'Example Plovdiv Agency', 30, 'audited', now())
        RETURNING id\
        """
    )
    await link_city(pool_conn, website_id, await _bg_city_id(pool_conn, "plovdiv"))
    return website_id


async def test_city_page_lists_only_its_websites(
    client: httpx.AsyncClient, _seed_bg_website: int, _seed_plovdiv_website: int
) -> None:
    """The city page shows the city's websites, not those of other cities of the country."""
    response = await client.get("/countries/bulgaria/sofia")
    assert response.status_code == 200
    assert "Sofia" in response.text
    assert 'href="/countries/bulgaria"' in response.text
    assert f'href="/website/{_seed_bg_website}"' in response.text
    assert f'href="/website/{_seed_plovdiv_website}"' not in response.text
    assert f"/htmx/website/{_seed_bg_website}/audit" in response.text


async def test_city_page_shows_website_of_several_cities_on_each(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection, _seed_bg_website: int
) -> None:
    """A website linked to two cities shows on the page of each."""
    await link_city(pool_conn, _seed_bg_website, await _bg_city_id(pool_conn, "plovdiv"))
    for slug in ("sofia", "plovdiv"):
        response = await client.get(f"/countries/bulgaria/{slug}")
        assert response.status_code == 200
        assert response.text.count(f'href="/website/{_seed_bg_website}"') == 1


@pytest.mark.parametrize(
    "path",
    [
        "/countries/bulgaria/no-such-city",
        "/countries/no-such-country/sofia",
        "/countries/BG/sofia",
        "/country/BG/sofia",
        "/countries/bulgaria/test-brussels",
    ],
)
async def test_city_page_unknown_city_404(
    client: httpx.AsyncClient, _test_brussels_city: int, path: str
) -> None:
    """An unknown country slug, an unknown city slug, the ISO code instead of the
    country slug, the old /country/{iso} URL or the slug of another country's city is 404."""
    assert (await client.get(path)).status_code == 404


# ──────────────────────────────────────────────────────────────────────
# Route: /website/{website_id}
# ──────────────────────────────────────────────────────────────────────


async def test_website_detail_route_found(client: httpx.AsyncClient, _test_website: int) -> None:
    """Website detail page for an existing website, without the old discovery log."""
    response = await client.get(f"/website/{_test_website}")
    assert response.status_code == 200
    assert "Discovery Log" not in response.text


async def _add_places_to_bg_website(conn: asyncpg.Connection) -> None:
    """Give the website of ``_seed_bg_website`` two Overture places and an OSM place."""
    await conn.execute(
        """\
        INSERT INTO places (source, source_id, url, url_key, name, address, phone, confidence)
        VALUES ('overture', 'ov-retiro', 'https://test-bg.example.com/retiro',
                'test-bg.example.com', 'Agencia Retiro', 'Calle Retiro 1', '+34 91 000', 0.8),
               ('overture', 'ov-low', 'https://test-bg.example.com/low',
                'test-bg.example.com', 'Low Name', NULL, '+34 low', 0.2),
               ('osm', 'node/42', 'https://test-bg.example.com', 'test-bg.example.com',
                'OSM Name', NULL, '+34 osm', 1.0)\
        """
    )


async def test_website_page_shows_name_and_phone_of_most_confident_place(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection, _seed_bg_website: int
) -> None:
    """The name, phone and address come from the place with the highest confidence, OSM
    records last; every place of the website is listed."""
    await _add_places_to_bg_website(pool_conn)

    html = (await client.get(f"/website/{_seed_bg_website}")).text

    assert '<h1 class="page-title">Agencia Retiro</h1>' in html
    assert "<td>+34 91 000</td>" in html
    assert "<td>Calle Retiro 1</td>" in html
    for listed in ("OSM Name", "node/42", "Low Name", "Example BG Agency"):
        assert listed in html, listed
    assert "<td>+34 osm</td>" not in html
    assert "No longer found by any source" not in html


async def test_city_names_link_to_the_city_page(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection
) -> None:
    """The Cities and Places cards of the website page and the Recent activity table
    of the overview link each city to its page; a place without a city has no link."""
    website_id = await _seed_found_places(pool_conn)

    website = (await client.get(f"/website/{website_id}")).text
    activity = (await client.get("/htmx/recent-activity")).text

    for slug in ("sofia", "plovdiv"):
        assert website.count(f'href="/countries/bulgaria/{slug}"') == 2, slug
    assert activity.count('href="/countries/bulgaria/sofia"') == 2
    assert activity.count('href="/countries/bulgaria/plovdiv"') == 1


async def test_website_page_of_a_website_without_places_says_no_source_finds_it(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection
) -> None:
    """A website with a Phorge task stays when its places are gone."""
    website_id = await pool_conn.fetchval(
        "INSERT INTO websites (url, url_key, label, phorge_task_id)"
        " VALUES ('https://gone-test.example.com/', 'gone-test.example.com', 'Gone', 12)"
        " RETURNING id"
    )

    html = (await client.get(f"/website/{website_id}")).text

    assert (
        "No longer found by any source."
        " This website is kept because its agency is in Real Estate Radar."
    ) in html


async def test_website_page_of_a_rejected_website_without_places_says_it_was_reviewed(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection
) -> None:
    """A rejected website stays when its places are gone (agency_audit.places.rebuild_websites)."""
    website_id = await pool_conn.fetchval(
        "INSERT INTO websites (url, url_key, label)"
        " VALUES ('https://gone-test.example.com/', 'gone-test.example.com', 'Gone')"
        " RETURNING id"
    )
    result = await reject_website(
        pool_conn, website_id, ["fake"], None, None, "PHID-USER-anna", "Anna Peeters", NO_REVIEW
    )
    assert result is ReviewResult.STORED

    html = (await client.get(f"/website/{website_id}")).text

    assert "No longer found by any source. This website is kept because it was reviewed." in html
    assert "kept because its agency is in Real Estate Radar" not in html


async def test_website_with_a_phorge_task_stays_in_its_lists_when_no_source_finds_it(
    fresh_db: asyncpg.Connection,
) -> None:
    """The refresh keeps the place that lists the website; its page says it was not found.

    The page compares the time of the second refresh with the time the place was
    last seen, in the first: in the one transaction of ``pool_conn``, ``now()``
    has the same value in both.
    """

    async def refresh(*ids: str) -> None:
        places = [
            Place(
                "overture",
                id,
                f"https://{id}-test.bg/",
                f"Agency {id}",
                lat=42.6977,
                lng=23.3219,
                country="BG",
            )
            for id in ids
        ]
        async with fresh_db.transaction():
            await refresh_places(fresh_db, "overture", "BG", places)
            await store_refresh(fresh_db, "overture", "BG", "2026-11-18.0", len(places))

    await refresh("linked", "other")
    linked = await fresh_db.fetchval(
        "UPDATE websites SET phorge_task_id = 12 WHERE url_key = 'linked-test.bg' RETURNING id"
    )
    other = await fresh_db.fetchval("SELECT id FROM websites WHERE url_key = 'other-test.bg'")

    await refresh("other")

    async with _app_client(signed_in=True) as client:
        country = (await client.get("/countries/bulgaria")).text
        city = (await client.get("/countries/bulgaria/sofia")).text
        linked_page = (await client.get(f"/website/{linked}")).text
        other_page = (await client.get(f"/website/{other}")).text

    assert f'href="/website/{linked}"' in country
    assert f'href="/website/{linked}"' in city
    assert ">Agency linked</a>" in city
    assert "No longer found by any source. This website is kept because its agency" in linked_page
    assert "Not in the latest Overture Maps data. Last seen on 20" in linked_page
    assert "No longer found" not in other_page
    assert "Not in the latest" not in other_page


async def test_country_websites_list_a_website_whose_place_has_no_city(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection
) -> None:
    """A place outside every city is a place of its country."""
    website_id = await pool_conn.fetchval(
        "INSERT INTO websites (url, url_key, label)"
        " VALUES ('https://rural-test.example.com/', 'rural-test.example.com', 'Rural')"
        " RETURNING id"
    )
    await pool_conn.execute(
        "INSERT INTO places (source, source_id, url, url_key, name, country)"
        " VALUES ('overture', 'ov-rural', 'https://rural-test.example.com/',"
        " 'rural-test.example.com', 'Rural Agency', 'BG')"
    )

    bg = (await client.get("/countries/bulgaria")).text
    be = (await client.get("/countries/belgium")).text

    assert f'href="/website/{website_id}"' in bg
    assert f'href="/website/{website_id}"' not in be


async def test_websites_table_shows_name_of_most_confident_place(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection, _seed_bg_website: int
) -> None:
    await _add_places_to_bg_website(pool_conn)

    html = (await client.get("/countries/bulgaria")).text

    assert ">Agencia Retiro</a>" in html
    assert "Example BG Agency" not in html


async def test_website_page_lists_cities_with_sources(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection, _seed_bg_website: int
) -> None:
    """A city is listed once, with the sources of the active places of the website there."""
    await pool_conn.execute(
        "INSERT INTO places (source, source_id, url_key, city_id) "
        "VALUES ('overture', 'ovt-7', 'test-bg.example.com', $1)",
        await _bg_city_id(pool_conn, "sofia"),
    )

    html = (await client.get(f"/website/{_seed_bg_website}")).text

    assert html.count('class="fw-bold">Sofia</a>') == 1
    assert "<small>osm, overture</small>" in html


async def test_website_detail_route_not_found(client: httpx.AsyncClient) -> None:
    """Non-existent website returns 404."""
    response = await client.get("/website/99999")
    assert response.status_code == 404


async def test_website_detail_listings_price_location_yes(
    client: httpx.AsyncClient, _test_website_with_listing_fields: int
) -> None:
    """The detail page renders '✓ Yes' for Price and Location when
    listings_have_prices and listings_have_locations are true in audit_data."""
    response = await client.get(f"/website/{_test_website_with_listing_fields}")
    assert response.status_code == 200
    html = response.text
    assert "Listings Have Price" in html
    assert "Listings Have Location" in html
    # Confirm Yes appears within the same row as each label (anchored to
    # the next row label so the match cannot cross a </tr> boundary).
    assert re.search(r"Listings Have Price.*?✓ Yes.*?Listings Have Location", html, re.DOTALL)
    assert re.search(r"Listings Have Location.*?✓ Yes.*?Listings Have Images", html, re.DOTALL)


@pytest.mark.parametrize(
    ("platform", "supported", "marker", "expected"),
    [
        ("zabun", True, r"\.zabun\.be\b", "Zabun / SkarabeeCMS"),
        ("houzez", False, "wp-content/themes/houzez", "Houzez (WordPress theme)"),
        (None, None, None, None),
    ],
)
async def test_website_detail_platform(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    platform: str | None,
    supported: bool | None,
    marker: str | None,
    expected: str | None,
) -> None:
    """The detail page shows the platform label, its support and the matched marker."""
    audit_data = {
        "score": 50,
        "platform": platform,
        "platform_supported": supported,
        "platform_marker": marker,
    }
    website_id = await pool_conn.fetchval(
        "INSERT INTO websites (url, url_key, label, score, audit_data, audit_status,"
        " last_audited_at) VALUES ($1, $2, 'Platform Agency', 50, $3, 'audited', now())"
        " RETURNING id",
        "https://platform-test.example.com",
        "platform-test.example.com",
        json.dumps(audit_data),
    )

    response = await client.get(f"/website/{website_id}")

    assert response.status_code == 200
    row = response.text.split("<td>Platform</td>")[1].split("</tr>")[0]
    if expected is None:
        assert "supported" not in row
    else:
        assert expected in row
        assert "scraper" not in row
        assert ("— supported" in row) is supported
        assert ("not supported" in row) is not supported
        assert f'<small class="text-muted">{marker}</small>' in row


# ──────────────────────────────────────────────────────────────────────
# Discovery per city is gone
# ──────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "path",
    [
        "/discovery",
        "/htmx/discovery/queue",
        "/htmx/country/BG/websites",
        "/htmx/country/BG/sofia/websites",
    ],
)
async def test_discovery_queue_and_websites_table_refresh_are_gone(
    client: httpx.AsyncClient, path: str
) -> None:
    """Discovery refreshes a whole country: no city is queued, claimed or watched."""
    assert (await client.get(path)).status_code == 404


async def test_top_bar_has_no_discovery_queue(client: httpx.AsyncClient) -> None:
    assert 'href="/discovery"' not in (await client.get("/")).text


async def test_city_row_has_no_discovery_status(client: httpx.AsyncClient) -> None:
    """The Cities table of a country has no status column and no polling row."""
    cities = (
        (await client.get("/countries/bulgaria"))
        .text.split('id="cities-table"')[1]
        .split("</table>")[0]
    )
    assert "<th>Status</th>" not in cities
    assert "hx-get" not in cities


# ──────────────────────────────────────────────────────────────────────
# Top bar, page header and the stylesheet of the theme
# ──────────────────────────────────────────────────────────────────────


class _PageFrame(HTMLParser):
    """The frame of a page: the links of the top bar as ``(href, text, current)``,
    where *current* tells whether the link has ``aria-current="page"``; the classes of
    its ``nav`` elements; the text of its page title and page subtitle."""

    def __init__(self) -> None:
        super().__init__()
        self.tabs: list[tuple[str, str, bool]] = []
        self.nav_classes: list[str] = []
        self.title: list[str] = []
        self.subtitle: list[str] = []
        self._open: tuple[str, list[str]] | None = None
        self._tab: tuple[str, bool] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = dict(attrs)
        classes = (attr.get("class") or "").split()
        if tag == "nav":
            self.nav_classes.append(attr.get("class") or "")
        if tag == "a" and "topbar-tab" in classes:
            self._tab = (attr.get("href") or "", attr.get("aria-current") == "page")
            self._open = ("a", [])
        elif tag == "h1" and "page-title" in classes:
            self._open = ("h1", self.title)
        elif tag == "p" and "page-subtitle" in classes:
            self._open = ("p", self.subtitle)

    def handle_endtag(self, tag: str) -> None:
        if self._open is None or tag != self._open[0]:
            return
        if self._tab is not None:
            href, current = self._tab
            self.tabs.append((href, " ".join("".join(self._open[1]).split()), current))
            self._tab = None
        self._open = None

    def handle_data(self, data: str) -> None:
        if self._open is not None:
            self._open[1].append(data)


def _page_frame(html: str) -> _PageFrame:
    parser = _PageFrame()
    parser.feed(html)
    parser.close()
    return parser


# Pictographs and dingbats, which render as empty boxes without an emoji font.
_EMOJI = re.compile("[\U0001f000-\U0001faff\u2600-\u27bf\ufe0f]")


@pytest.mark.parametrize(
    ("path", "tab"),
    [
        ("/", "/"),
        ("/countries", "/countries"),
        ("/countries/bulgaria", "/countries"),
        ("/countries/bulgaria/sofia", "/countries"),
        ("/websites", "/websites"),
        ("/website/{website_id}", "/websites"),
        ("/identity", "/identity"),
    ],
)
async def test_every_page_has_the_top_bar_and_a_page_header(
    client: httpx.AsyncClient, _seed_bg_website: int, path: str, tab: str
) -> None:
    """The top bar has the four tabs, the tab of the page current, and the API docs;
    the page starts with a title and a subtitle without emoji; no sidebar is left."""
    response = await client.get(path.format(website_id=_seed_bg_website))
    assert response.status_code == 200
    frame = _page_frame(response.text)

    tabs = [
        ("/", "Overview"),
        ("/countries", "Countries"),
        ("/websites", "Websites"),
        ("/identity", "Website identity"),
        ("/api/docs", "API docs"),
    ]
    assert frame.tabs == [(href, text, href == tab) for href, text in tabs]
    assert not [c for c in frame.nav_classes if "sidebar" in c.split()]
    assert 'href="/api/stats"' not in response.text
    title = "".join(frame.title).strip()
    assert title
    assert "".join(frame.subtitle).strip()
    assert not _EMOJI.search(title)


async def test_pages_load_the_stylesheet_of_the_theme(client: httpx.AsyncClient) -> None:
    """The colours and text styles live in the stylesheet, not in an inline style."""
    html = (await client.get("/")).text
    assert '<link rel="stylesheet" href="https://rsms.me/inter/inter.css">' in html
    assert "<style>" not in html

    css = await client.get(_stylesheet_href(html))
    assert css.status_code == 200
    assert css.headers["content-type"].startswith("text/css")
    assert "--aa-bg-canvas: #f6f7f9;" in css.text
    assert "--bs-primary: var(--aa-accent-default);" in css.text


def _stylesheet_href(html: str) -> str:
    """The URL of dashboard.css in the page *html*."""
    match = re.search(r'<link rel="stylesheet" href="(/static/dashboard\.css[^"]*)">', html)
    assert match
    return match[1]


async def test_browser_reuses_the_stylesheet_without_a_request(client: httpx.AsyncClient) -> None:
    """The URL in the page holds the hash of the content, so the browser may keep the file
    for a year. Under a URL without the current hash it asks the server before each reuse."""
    css = await client.get(_stylesheet_href((await client.get("/")).text))

    assert css.status_code == 200
    assert css.headers["cache-control"] == "public, max-age=31536000, immutable"
    for url in ("/static/dashboard.css", "/static/dashboard.css?v=0123456789ab"):
        assert (await client.get(url)).headers["cache-control"] == "no-cache"


async def test_changed_stylesheet_has_another_url(
    client: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page never shows with the previous stylesheet, also after an edit of the file
    without a restart."""
    monkeypatch.setattr("agency_audit.web.app.STATIC_DIR", tmp_path)
    stylesheet = tmp_path / "dashboard.css"
    stylesheet.write_text("body { color: red; }")
    before = _stylesheet_href((await client.get("/")).text)

    stylesheet.write_text("body { color: blue; }")

    assert _stylesheet_href((await client.get("/")).text) != before


async def _stylesheet_rules(client: httpx.AsyncClient) -> tuple[str, dict[str, str]]:
    """The text of dashboard.css and its rules as ``{selector: body}``.

    A selector holds no ``/``, so the comments between the rules are skipped; a
    selector keeps its whitespace inside, so a selector list reads
    ``".a,\\n.b"``; and a repeated selector keeps only its last body.
    """
    css = (await client.get("/static/dashboard.css")).text
    rules = {selector.strip(): body for selector, body in re.findall(r"([^{}/]+)\{([^{}]*)\}", css)}
    return css, rules


async def test_top_bar_follows_the_design(client: httpx.AsyncClient) -> None:
    """docs/design/user-menu.png: the logo before the name, in the accent colour, and the
    current tab in the primary text colour, over a line in the accent colour."""
    html = (await client.get("/")).text
    _css, rules = await _stylesheet_rules(client)

    assert re.search(
        r'<a class="topbar-mark" href="/">\s*<svg .*?</svg>\s*Agency Audit\s*</a>', html
    )
    logo = rules[".topbar-mark svg,\n.sign-in-brand svg"]
    assert "color: var(--aa-accent-default);" in logo
    current = rules['.topbar-tab[aria-current="page"]']
    assert re.search(r"^\s*color: var\(--aa-text-primary\);", current, re.MULTILINE)
    assert "border-bottom-color: var(--aa-accent-default);" in current


async def test_controls_of_the_theme_are_white_on_the_grey_canvas(
    client: httpx.AsyncClient,
) -> None:
    """Bootstrap fills its fields, switches and page links with --bs-body-bg, the
    canvas grey here, and a focused field too: the stylesheet gives them the
    surface colour, so that an enabled control does not look like a disabled one."""
    css, rules = await _stylesheet_rules(client)
    assert "--bs-body-bg: var(--aa-bg-canvas);" in css
    assert "background-color: var(--aa-bg-surface);" in rules[".form-control,\n.form-select"]
    assert "background-color: var(--aa-bg-surface);" in rules[".form-control:focus"]
    assert "--bs-form-check-bg: var(--aa-bg-surface);" in rules[".form-check-input"]
    assert "--bs-pagination-bg: var(--aa-bg-surface);" in rules[".pagination"]


async def test_focused_switch_has_a_knob_in_the_accent_colour(
    client: httpx.AsyncClient,
) -> None:
    """Bootstrap draws the knob of a focused, unchecked switch in its focus blue
    #86b7fe; inside the teal focus ring of the theme it is drawn in the accent."""
    css, rules = await _stylesheet_rules(client)
    knob = rules[".form-switch .form-check-input:focus:not(:checked)"]
    assert "--bs-form-switch-bg:" in knob
    assert "fill='%230f766e'" in knob
    assert "--aa-accent-default: #0f766e;" in css


async def test_buttons_links_and_pills_have_the_focus_ring_of_the_theme(
    client: httpx.AsyncClient,
) -> None:
    """Bootstrap compiles its blue into the focus rings of buttons, page links and
    nav pills, and its red into .btn-outline-danger: the stylesheet maps them onto
    the accent and onto score/low."""
    css, rules = await _stylesheet_rules(client)
    ring = "0 0 0 0.25rem var(--bs-focus-ring-color);"
    primary = rules[".btn-primary,\n.btn-outline-primary"]
    assert "--bs-btn-focus-shadow-rgb: 15, 118, 110;" in primary
    assert f"--bs-pagination-focus-box-shadow: {ring}" in rules[".pagination"]
    assert f"box-shadow: {ring}" in rules[".nav-link:focus-visible"]
    danger = rules[".btn-outline-danger"]
    assert "--bs-btn-color: var(--aa-score-low);" in danger
    assert "--bs-btn-hover-bg: var(--aa-score-low);" in danger
    assert "--bs-btn-focus-shadow-rgb: 185, 28, 28;" in danger
    assert "--aa-score-low: #b91c1c;" in css
    assert "--bs-focus-ring-color: rgba(15, 118, 110, 0.25);" in css


# ──────────────────────────────────────────────────────────────────────
# HTMX partials
# ──────────────────────────────────────────────────────────────────────


async def test_htmx_stats(client: httpx.AsyncClient) -> None:
    response = await client.get("/htmx/stats")
    assert response.status_code == 200


async def test_htmx_discover_city_is_gone(
    client: httpx.AsyncClient, _test_brussels_city: int
) -> None:
    """The dashboard starts no Google discovery: a city row has no button for it."""
    response = await client.post(f"/htmx/country/BE/cities/{_test_brussels_city}/discover")
    country = (await client.get("/countries/belgium")).text

    assert response.status_code in (404, 405)
    assert '/discover"' not in country
    assert "<button" not in country.split('id="cities-table"')[1].split("</table>")[0]


# ──────────────────────────────────────────────────────────────────────
# Websites table of a country
# ──────────────────────────────────────────────────────────────────────


async def test_country_websites_table(client: httpx.AsyncClient, _seed_bg_website: int) -> None:
    response = await client.get("/countries/bulgaria")
    assert response.status_code == 200
    assert "Example BG Agency" in response.text
    assert '<span class="visually-hidden">Actions</span></th>' in response.text
    assert f"/htmx/website/{_seed_bg_website}/audit" in response.text
    assert f'<a href="/website/{_seed_bg_website}"' in response.text
    assert "onclick" not in response.text


async def test_country_websites_lists_multi_city_website_once(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection, _seed_bg_website: int
) -> None:
    """A website linked to two cities of one country is one row, not one per city."""
    await link_city(pool_conn, _seed_bg_website, await _bg_city_id(pool_conn, "plovdiv"))
    response = await client.get("/countries/bulgaria")
    assert response.status_code == 200
    assert response.text.count(f'href="/website/{_seed_bg_website}"') == 1


# ──────────────────────────────────────────────────────────────────────
# Websites table pager
# ──────────────────────────────────────────────────────────────────────


@pytest.fixture
async def _seed_120_sofia_websites(pool_conn: asyncpg.Connection) -> None:
    """Insert 120 websites linked to Sofia, labelled Agency 001 to Agency 120, all with
    score 50, so the table orders them by label: three pages of 50, 50 and 20."""
    await pool_conn.execute(
        """\
        WITH new AS (
            INSERT INTO websites (url, url_key, label, score, audit_status, last_audited_at)
            SELECT 'https://agency-' || n || '.example.com', 'agency-' || n || '.example.com',
                   'Agency ' || lpad(n::text, 3, '0'), 50, 'audited', now()
            FROM generate_series(1, 120) AS n
            RETURNING id, url, url_key, label
        )
        INSERT INTO places (source, source_id, url, url_key, name, city_id)
        SELECT 'overture', 'test-' || new.id, new.url, new.url_key, new.label, ci.id
        FROM new, cities ci WHERE ci.country = 'BG' AND ci.slug = 'sofia'\
        """
    )


def _agencies(html: str) -> list[str]:
    """The labels of the website rows in a Websites table."""
    return re.findall(r">(Agency \d{3})</a>", html)


def _range(html: str) -> str:
    """The range of the rows in the footer of a Websites table, e.g. ``1–50 of 120``."""
    found = re.search(r'<span class="websites-range">([^<]*)</span>', html)
    assert found is not None, "the footer must be rendered"
    return found.group(1)


def _pager_links(html: str) -> list[str]:
    """The href of every link in the pager."""
    nav = re.search(r'<nav [^>]*aria-label="Websites pages".*?</nav>', html, re.S)
    assert nav is not None, "the pager must be rendered"
    return re.findall(r'<a class="page-link" href="([^"]*)"', nav.group(0))


async def test_websites_table_first_page(
    client: httpx.AsyncClient, _seed_120_sofia_websites: None
) -> None:
    """Page 1 shows the first 50 websites, the total and links to the other pages."""
    response = await client.get("/countries/bulgaria")
    assert response.status_code == 200
    agencies = _agencies(response.text)
    assert agencies == [f"Agency {n:03d}" for n in range(1, 51)]
    assert _range(response.text) == "1–50 of 120"
    assert _pager_links(response.text) == [
        "/countries/bulgaria?page=2",
        "/countries/bulgaria?page=3",
        "/countries/bulgaria?page=2",
    ]
    assert '<li class="page-item active" aria-current="page"><span class="page-link">1</span>' in (
        response.text
    )


async def test_websites_table_last_page(
    client: httpx.AsyncClient, _seed_120_sofia_websites: None
) -> None:
    """The last page shows the remaining websites; page 1 links to the page URL without page."""
    response = await client.get("/countries/bulgaria?page=3")
    assert response.status_code == 200
    assert _agencies(response.text) == [f"Agency {n:03d}" for n in range(101, 121)]
    assert _pager_links(response.text) == [
        "/countries/bulgaria?page=2",
        "/countries/bulgaria",
        "/countries/bulgaria?page=2",
    ]


async def test_websites_table_middle_page(
    client: httpx.AsyncClient, _seed_120_sofia_websites: None
) -> None:
    """A middle page links to the pages before and after it."""
    response = await client.get("/countries/bulgaria?page=2")
    assert response.status_code == 200
    assert _agencies(response.text) == [f"Agency {n:03d}" for n in range(51, 101)]
    assert _pager_links(response.text) == [
        "/countries/bulgaria",
        "/countries/bulgaria",
        "/countries/bulgaria?page=3",
        "/countries/bulgaria?page=3",
    ]


async def test_city_websites_table_pages(
    client: httpx.AsyncClient, _seed_120_sofia_websites: None
) -> None:
    """The city page pages the table with the city's own URLs."""
    response = await client.get("/countries/bulgaria/sofia?page=3")
    assert response.status_code == 200
    assert _agencies(response.text) == [f"Agency {n:03d}" for n in range(101, 121)]
    assert _pager_links(response.text)[0] == "/countries/bulgaria/sofia?page=2"


@pytest.mark.parametrize(
    ("path", "first", "page"),
    [
        ("/countries/bulgaria?page=0", 1, 1),
        ("/countries/bulgaria?page=-4", 1, 1),
        ("/countries/bulgaria?page=4", 101, 3),
        ("/countries/bulgaria/sofia?page=99", 101, 3),
    ],
)
async def test_websites_table_page_out_of_range(
    client: httpx.AsyncClient, _seed_120_sofia_websites: None, path: str, first: int, page: int
) -> None:
    """A page below 1 shows the first page, a page past the last shows the last page."""
    response = await client.get(path)
    assert response.status_code == 200
    assert _agencies(response.text)[0] == f"Agency {first:03d}"
    assert f'aria-current="page"><span class="page-link">{page}</span>' in response.text


async def test_websites_table_one_page_has_no_pager(
    client: httpx.AsyncClient, _seed_bg_website: int
) -> None:
    """With one page of websites the footer shows the range of the rows, without a pager."""
    response = await client.get("/countries/bulgaria")
    assert response.status_code == 200
    assert _range(response.text) == "1–1 of 1"
    assert "pagination" not in response.text


@pytest.mark.parametrize(
    ("page", "last_page", "links"),
    [
        (1, 1, [1]),
        (1, 3, [1, 2, 3]),
        (1, 10, [1, 2, 3, None, 10]),
        (5, 10, [1, 2, 3, 4, 5, 6, 7, None, 10]),
        (6, 10, [1, None, 4, 5, 6, 7, 8, 9, 10]),
        (10, 10, [1, None, 8, 9, 10]),
    ],
)
def test_websites_page_links(page: int, last_page: int, links: list[int | None]) -> None:
    """The pager shows the first, the last and two pages on each side of the current one;
    a gap of one page shows that page instead of an ellipsis."""
    assert WebsitesPage([], 0, page, last_page).links == links


# ──────────────────────────────────────────────────────────────────────
# HTMX per-website audit button
# ──────────────────────────────────────────────────────────────────────


def _fake_audit_result(score: int) -> MagicMock:
    result = MagicMock()
    result.score = score
    result.to_dict.return_value = {"score": score, "modules": {}}
    return result


async def _fetch_website(conn: asyncpg.Connection, website_id: int) -> asyncpg.Record:
    row = await conn.fetchrow("SELECT * FROM websites WHERE id = $1", website_id)
    assert row is not None
    return row


async def _set_audit_status(conn: asyncpg.Connection, website_id: int, status: str) -> None:
    await conn.execute("UPDATE websites SET audit_status = $1 WHERE id = $2", status, website_id)


async def test_htmx_audit_website_success(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection, _seed_bg_website: int
) -> None:
    """Clicking the button returns an 'auditing' row; the audit then stores the score."""
    with patch(
        "agency_audit.loop.audits.retry",
        new_callable=AsyncMock,
        return_value=_fake_audit_result(77),
    ) as mock_retry:
        response = await client.post(f"/htmx/website/{_seed_bg_website}/audit")

    assert response.status_code == 200
    assert "Auditing" in response.text
    assert 'hx-trigger="every 3s"' in response.text
    mock_retry.assert_awaited_once()
    assert mock_retry.await_args is not None
    assert mock_retry.await_args.args[1] == "https://test-bg.example.com"

    # Polling the row after the audit shows the new score and stops polling.
    row_response = await client.get(f"/htmx/website/{_seed_bg_website}/row")
    assert row_response.status_code == 200
    assert ">77<" in row_response.text
    assert "every 3s" not in row_response.text
    assert f"/htmx/website/{_seed_bg_website}/audit" in row_response.text

    row = await _fetch_website(pool_conn, _seed_bg_website)
    assert row["audit_status"] == "audited"
    assert row["score"] == 77
    assert row["last_audited_at"] is not None


async def test_htmx_audit_website_failure_marks_failed(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection, _seed_bg_website: int
) -> None:
    """A failed audit of a website never audited marks the row 'failed' with the error."""
    await pool_conn.execute(
        "UPDATE websites SET audit_status = 'pending', last_audited_at = NULL WHERE id = $1",
        _seed_bg_website,
    )
    with patch(
        "agency_audit.loop.audits.retry",
        new_callable=AsyncMock,
        side_effect=RuntimeError("Server disconnected"),
    ):
        response = await client.post(f"/htmx/website/{_seed_bg_website}/audit")
    assert response.status_code == 200

    row = await _fetch_website(pool_conn, _seed_bg_website)
    assert row["audit_status"] == "failed"
    assert row["audit_last_error"] == "Server disconnected"
    assert row["audit_failed_at"] is not None
    assert row["audit_attempts"] == 1


async def test_htmx_failed_audit_with_a_previous_result_shows_its_error(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection, _seed_bg_website: int
) -> None:
    """A failed audit that keeps the previous score marks the row and the detail page."""
    await pool_conn.execute(
        "UPDATE websites SET last_audited_at = now() - interval '1 day' WHERE id = $1",
        _seed_bg_website,
    )
    with patch(
        "agency_audit.loop.audits.retry",
        new_callable=AsyncMock,
        side_effect=RuntimeError("Server <disconnected>"),
    ):
        await client.post(f"/htmx/website/{_seed_bg_website}/audit")

    row = await _fetch_website(pool_conn, _seed_bg_website)
    assert (row["audit_status"], row["score"]) == ("audited", 42)
    assert row["audit_failed_at"] is not None

    row_html = (await client.get(f"/htmx/website/{_seed_bg_website}/row")).text
    assert 'title="Last audit failed: Server &lt;disconnected&gt;"' in row_html
    detail_html = (await client.get(f"/website/{_seed_bg_website}")).text
    assert "Last Audit Error" in detail_html
    assert "Server &lt;disconnected&gt;" in detail_html

    # While the next audit runs, the row shows the spinner, not the old error.
    await _set_audit_status(pool_conn, _seed_bg_website, "auditing")
    row_html = (await client.get(f"/htmx/website/{_seed_bg_website}/row")).text
    assert "Last audit failed" not in row_html
    await _set_audit_status(pool_conn, _seed_bg_website, "audited")

    # A successful audit clears the error, and the mark with it.
    with patch(
        "agency_audit.loop.audits.retry",
        new_callable=AsyncMock,
        return_value=_fake_audit_result(77),
    ):
        await client.post(f"/htmx/website/{_seed_bg_website}/audit")

    row_html = (await client.get(f"/htmx/website/{_seed_bg_website}/row")).text
    assert ">77<" in row_html
    assert "Last audit failed" not in row_html
    row = await _fetch_website(pool_conn, _seed_bg_website)
    assert (row["audit_last_error"], row["audit_failed_at"]) == (None, None)
    assert "Last Audit Error" not in (await client.get(f"/website/{_seed_bg_website}")).text


async def test_htmx_audit_website_unexpected_error_does_not_leave_row_auditing(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection, _seed_bg_website: int
) -> None:
    """If storing the result itself blows up, the claim ends by the failure rule.

    A website with a previous result stays 'audited' with its score; one never
    audited, or one with 3 failed audits in a row, becomes 'failed'. All record
    the error.
    """
    with patch(
        "agency_audit.web.app.audit_and_store_website",
        new_callable=AsyncMock,
        side_effect=RuntimeError("db gone"),
    ):
        await client.post(f"/htmx/website/{_seed_bg_website}/audit")
        row = await _fetch_website(pool_conn, _seed_bg_website)
        assert (row["audit_status"], row["score"], row["audit_last_error"]) == (
            "audited",
            42,
            "db gone",
        )
        assert row["audit_failed_at"] is not None

        await pool_conn.execute(
            "UPDATE websites SET audit_status = 'failed', audit_attempts = 3,"
            " audit_last_error = NULL, audit_failed_at = NULL WHERE id = $1",
            _seed_bg_website,
        )
        await client.post(f"/htmx/website/{_seed_bg_website}/audit")
        row = await _fetch_website(pool_conn, _seed_bg_website)
        assert (row["audit_status"], row["audit_last_error"]) == ("failed", "db gone")

        await pool_conn.execute(
            "UPDATE websites SET audit_status = 'pending', last_audited_at = NULL,"
            " audit_attempts = 0, audit_last_error = NULL, audit_failed_at = NULL"
            " WHERE id = $1",
            _seed_bg_website,
        )
        await client.post(f"/htmx/website/{_seed_bg_website}/audit")

    row = await _fetch_website(pool_conn, _seed_bg_website)
    assert (row["audit_status"], row["audit_last_error"]) == ("failed", "db gone")


async def test_htmx_audit_website_already_auditing_does_not_start_second_audit(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection, _seed_bg_website: int
) -> None:
    await _set_audit_status(pool_conn, _seed_bg_website, "auditing")
    with patch("agency_audit.loop.audits.retry", new_callable=AsyncMock) as mock_retry:
        response = await client.post(f"/htmx/website/{_seed_bg_website}/audit")
    assert response.status_code == 200
    assert "Auditing" in response.text
    mock_retry.assert_not_awaited()


async def test_htmx_audit_website_unknown_id_is_404(client: httpx.AsyncClient) -> None:
    with patch("agency_audit.loop.audits.retry", new_callable=AsyncMock) as mock_retry:
        assert (await client.post("/htmx/website/999999/audit")).status_code == 404
        assert (await client.get("/htmx/website/999999/row")).status_code == 404
    mock_retry.assert_not_awaited()


async def test_htmx_country_website_routes_are_gone(
    client: httpx.AsyncClient, _seed_bg_website: int
) -> None:
    """The audit button and the polling row use the website routes, without a country."""
    assert (
        await client.post(f"/htmx/country/BG/websites/{_seed_bg_website}/audit")
    ).status_code == 404
    assert (
        await client.get(f"/htmx/country/BG/websites/{_seed_bg_website}/row")
    ).status_code == 404


async def test_htmx_website_row_polls_while_auditing(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection, _seed_bg_website: int
) -> None:
    await _set_audit_status(pool_conn, _seed_bg_website, "auditing")
    response = await client.get(f"/htmx/website/{_seed_bg_website}/row")
    assert response.status_code == 200
    assert 'hx-trigger="every 3s"' in response.text
    assert "spinner-border" in response.text
    assert "/audit" not in response.text


# ──────────────────────────────────────────────────────────────────────
# Route: /websites, and the platform badge of a website row
# ──────────────────────────────────────────────────────────────────────


async def _insert_platform_website(
    conn: asyncpg.Connection,
    name: str,
    platform: str | None,
    supported: bool | None,
    *,
    score: int = 50,
) -> int:
    """Insert the website https://{name}-test.example.com whose audit found *platform*,
    with no place, and return its id."""
    audit_data = {"score": score, "platform": platform, "platform_supported": supported}
    website_id: int = await conn.fetchval(
        "INSERT INTO websites (url, url_key, label, score, audit_data, audit_status,"
        " last_audited_at) VALUES ($1, $2, $3, $4, $5, 'audited', now()) RETURNING id",
        f"https://{name}-test.example.com",
        f"{name}-test.example.com",
        f"Agency {name}",
        score,
        json.dumps(audit_data),
    )
    return website_id


def _row(html: str, website_id: int) -> str:
    """The row of the website with this id in a Websites table, from its name on."""
    return html.split(f'<a href="/website/{website_id}"')[1].split("</tr>")[0]


def _listed(html: str) -> set[int]:
    """The ids of the websites that the rows of a Websites table link to."""
    return {int(id) for id in re.findall(r'<a href="/website/(\d+)" class="stretched-link', html)}


class _FilterBar(HTMLParser):
    """The filter bar of a Websites page: the attributes of its form; per filter name,
    the text of its trigger (``triggers``), whether the trigger is set (``set``), its
    groups as ``(title, options)`` with each option as ``(value, label, count, checked)``
    (``menus``), and the link "Select all" of each group by title (``select_all``); the
    href of "Clear filters", if any, and the number of websites found."""

    def __init__(self) -> None:
        super().__init__()
        self.form: dict[str, str | None] = {}
        self.triggers: dict[str, str] = {}
        self.set: dict[str, bool] = {}
        self.menus: dict[str, list[tuple[str | None, list[tuple[str, str, int, bool]]]]] = {}
        self.select_all: dict[str, dict[str | None, str]] = {}
        self.clear: str | None = None
        self.found = ""
        self._menu = ""
        self._trigger = ""
        self._option: dict[str, Any] = {}
        self._text: tuple[str, list[str]] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = dict(attrs)
        classes = (attr.get("class") or "").split()
        if tag == "form" and "filter-bar" in classes:
            self.form = attr
        elif "filter-trigger" in classes:
            self._trigger = (attr.get("id") or "").removeprefix("filter-toggle-")
            self.set[self._trigger] = "filter-trigger-set" in classes
        elif "filter-menu" in classes:
            self._menu = (attr.get("id") or "").removeprefix("filter-menu-")
            self.menus[self._menu] = []
            self.select_all[self._menu] = {}
        elif "filter-group" in classes:
            self.menus[self._menu].append((None, []))
        elif "filter-select-all" in classes:
            title = self.menus[self._menu][-1][0]
            self.select_all[self._menu][title] = attr.get("href") or ""
        elif tag == "input" and self._option == {} and attr.get("name") == self._menu:
            self._option = {"value": attr.get("value"), "checked": "checked" in attr}
        elif "filter-clear" in classes:
            self.clear = attr.get("href")
        for name in (
            "filter-trigger-value",
            "filter-group-title",
            "filter-option-label",
            "filter-option-count",
            "filter-found",
        ):
            if name in classes:
                self._text = (name, [])

    def handle_endtag(self, tag: str) -> None:
        if tag != "span" or self._text is None:
            return
        name, parts = self._text
        text = "".join(parts).strip()
        self._text = None
        if name == "filter-trigger-value":
            self.triggers[self._trigger] = text
        elif name == "filter-group-title":
            self.menus[self._menu][-1] = (text, self.menus[self._menu][-1][1])
        elif name == "filter-option-label":
            self._option["label"] = text
        elif name == "filter-option-count":
            option = self._option
            count = int(text.replace("\u00a0", ""))
            self.menus[self._menu][-1][1].append(
                (option["value"], option["label"], count, option["checked"])
            )
            self._option = {}
        else:
            self.found = text

    def handle_data(self, data: str) -> None:
        if self._text is not None:
            self._text[1].append(data)


def _filter_bar(html: str) -> _FilterBar:
    parser = _FilterBar()
    parser.feed(html)
    parser.close()
    return parser


def _counts(bar: _FilterBar, name: str) -> dict[str, int]:
    """The count of each option of the menu *name*, by value."""
    return {value: count for _, options in bar.menus[name] for value, _, count, _ in options}


async def test_platform_menu_lists_each_platform_in_its_group_with_its_count(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection
) -> None:
    """The Platform menu lists the platforms of PLATFORM_RULES in the groups Supported
    and Detected, not supported, by label, then the option of no platform; each with
    its websites under the other filters set, and its own filter left out."""
    for name, platform, radar in [
        ("zabun-in", "zabun", True),
        ("zabun", "zabun", False),
        ("omnicasa", "omnicasa", False),
        ("houzez", "houzez", True),
        ("none-in-radar", None, True),
        ("none", None, False),
    ]:
        await _insert_filter_case(pool_conn, name, platform=platform, radar=radar)
    await _insert_filter_case(pool_conn, "queued", status="pending")
    everywhere = {"zabun": 2, "omnicasa": 1, "houzez": 1, "none": 3}
    in_radar = {"zabun": 1, "houzez": 1, "none": 1}

    def menu(counts: dict[str, int], checked: set[str]) -> list[Any]:
        def group(supported: bool) -> list[tuple[str, str, int, bool]]:
            rules = sorted(
                (rule for rule in PLATFORM_RULES if rule.supported == supported),
                key=lambda rule: rule.label.lower(),
            )
            return [
                (rule.id, rule.label, counts.get(rule.id, 0), rule.id in checked) for rule in rules
            ]

        return [
            ("Supported", group(True)),
            ("Detected, not supported", group(False)),
            (None, [("none", "No platform detected", counts["none"], "none" in checked)]),
        ]

    for query, counts, checked in [
        ("", everywhere, set()),
        ("platform=zabun&platform=none", everywhere, {"zabun", "none"}),
        ("radar=in", in_radar, set()),
        ("radar=in&platform=houzez", in_radar, {"houzez"}),
    ]:
        bar = _filter_bar((await client.get(f"/websites?{query}")).text)
        assert bar.menus["platform"] == menu(counts, checked), query
    assert {rule.id for rule in PLATFORM_RULES} <= set(_counts(bar, "platform"))


async def test_every_menu_counts_its_options_under_the_other_filters(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection, _filter_cases: dict[str, int]
) -> None:
    """Every option counts the websites that it would find with the other filters set;
    a website counts once in each country of its places."""
    bar = _filter_bar((await client.get("/websites?country=FR&status=audited")).text)

    countries = _counts(bar, "country")
    assert {iso: n for iso, n in countries.items() if n} == {"BE": 1, "BG": 1, "FR": 1}
    assert len(countries) == await pool_conn.fetchval("SELECT count(*) FROM countries")
    assert _counts(bar, "platform")["none"] == 1
    assert _counts(bar, "radar") == {"": 1, "in": 0, "out": 1}
    assert _counts(bar, "score") == {"high": 0, "mid": 0, "low": 1, "none": 0}
    assert _counts(bar, "status") == {"pending": 0, "auditing": 0, "audited": 1, "failed": 1}

    bar = _filter_bar((await client.get("/websites")).text)

    assert _counts(bar, "radar") == {"": 6, "in": 2, "out": 4}
    assert _counts(bar, "score") == {"high": 2, "mid": 1, "low": 1, "none": 2}
    assert _counts(bar, "status") == {"pending": 1, "auditing": 1, "audited": 3, "failed": 1}


@pytest.mark.parametrize(
    ("query", "triggers"),
    [
        ("", {}),
        ("platform=zabun", {"platform": "Zabun / SkarabeeCMS"}),
        ("platform=realhomes&platform=zabun&platform=omnicasa", {"platform": "Supported (3)"}),
        ("platform=houzez&platform=whise", {"platform": "Not supported (2)"}),
        ("platform=zabun&platform=houzez", {"platform": "2 selected"}),
        (
            "platform=zabun&platform=omnicasa&platform=realhomes&platform=none",
            {"platform": "4 selected"},
        ),
        ("radar=in", {"radar": "Yes"}),
        ("radar=out&country=be", {"radar": "No", "country": "Belgium"}),
        (
            "score=high&status=failed&status=audited",
            {"score": "50 and above", "status": "2 selected"},
        ),
        ("q=immo", {}),
    ],
)
async def test_filter_triggers_show_their_values(
    client: httpx.AsyncClient, query: str, triggers: dict[str, str]
) -> None:
    """A trigger shows "Any", its one value, a whole group as "Supported (3)", or the
    number of its values; a set trigger has the accent colours, and the search field
    keeps its text."""
    html = (await client.get(f"/websites?{query}")).text
    bar = _filter_bar(html)

    names = ["country", "platform", "radar", "score", "status"]
    assert bar.triggers == {name: triggers.get(name, "Any") for name in names}
    assert bar.set == {name: name in triggers for name in names}
    if query == "q=immo":
        assert 'name="q" value="immo"' in html


async def test_filter_bar_is_a_get_form_that_reloads_the_table_with_htmx(
    client: httpx.AsyncClient, _filter_cases: dict[str, int]
) -> None:
    """The bar is a GET form of /websites in the table card, whose change reloads the
    card with htmx and pushes its URL; "Clear filters" shows when a filter is set; the
    number of websites found is on the right, and the platform links are gone."""
    html = (await client.get("/websites")).text
    bar = _filter_bar(html)

    assert bar.form["method"] == "get"
    assert bar.form["action"] == "/websites"
    assert bar.form["hx-get"] == "/websites"
    assert bar.form["hx-push-url"] == "true"
    assert bar.form["hx-target"] == bar.form["hx-select"] == "#websites-results"
    assert html.index('id="websites-results"') < html.index('class="filter-bar"')
    assert html.index('class="filter-bar"') < html.index('class="websites-table')
    assert list(bar.menus) == ["country", "platform", "radar", "score", "status"]
    assert bar.clear is None
    assert bar.found == "6 websites"
    assert "</caption>" not in html
    assert 'aria-label="Platform filter"' not in html
    assert "Any supported platform" not in html

    filtered = _filter_bar((await client.get("/websites?status=audited&platform=zabun")).text)

    assert filtered.clear == "/websites"
    assert filtered.found == "1 website"


async def test_select_all_adds_the_platforms_of_its_group_to_the_filters(
    client: httpx.AsyncClient,
) -> None:
    """ "Select all" links to the filters set with every platform of its group added."""
    bar = _filter_bar((await client.get("/websites?radar=in&platform=houzez&platform=none")).text)

    supported = "&".join(f"platform={rule.id}" for rule in PLATFORM_RULES if rule.supported)
    assert bar.select_all["platform"]["Supported"] == (
        f"/websites?{supported}&platform=houzez&platform=none&radar=in"
    )
    assert bar.select_all["platform"]["Detected, not supported"] == (
        "/websites?platform=whise&platform=houzez&platform=none&radar=in"
    )


@pytest.mark.parametrize(
    "path",
    ["/websites", "/websites?platform=", "/websites?platform=wix", "/websites?platform=supported"],
)
async def test_websites_page_without_a_known_platform_lists_all_websites(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection, _seed_bg_website: int, path: str
) -> None:
    """All websites of all countries, audited or not; an unknown platform shows "All"."""
    zabun = await _insert_platform_website(pool_conn, "zabun", "zabun", True)
    pending = await pool_conn.fetchval(
        "INSERT INTO websites (url, url_key) VALUES ('https://pending-test.example.com',"
        " 'pending-test.example.com') RETURNING id"
    )
    be_website = await pool_conn.fetchval(
        "INSERT INTO websites (url, url_key, label) VALUES ('https://be-test.example.com',"
        " 'be-test.example.com', 'BE Agency') RETURNING id"
    )
    await pool_conn.execute(
        "INSERT INTO places (source, source_id, url, url_key, name, country)"
        " VALUES ('overture', 'ov-be', 'https://be-test.example.com', 'be-test.example.com',"
        " 'BE Agency', 'BE')"
    )

    html = (await client.get(path)).text

    assert _listed(html) == {_seed_bg_website, zabun, pending, be_website}
    assert _filter_bar(html).found == "4 websites"
    assert _filter_bar(html).triggers["platform"] == "Any"
    assert _range(html) == "1–4 of 4"
    assert "wix" not in html
    assert "No website matches" not in html


@pytest.mark.parametrize(
    "query", ["platform=whise", "radar=in", "q=nowhere", "country=ES&status=failed"]
)
async def test_websites_page_with_no_website_matching_the_filters(
    client: httpx.AsyncClient, _seed_bg_website: int, query: str
) -> None:
    """Filters that match no website say so, not that no website was discovered."""
    html = (await client.get(f"/websites?{query}")).text

    assert _filter_bar(html).found == "0 websites"
    assert "websites-footer" not in html
    assert ">No website matches these filters</td>" in html
    assert "No websites discovered yet" not in html


async def _insert_filter_case(
    conn: asyncpg.Connection,
    name: str,
    *,
    status: str = "audited",
    score: int = 0,
    platform: str | None = None,
    radar: bool = False,
    country: str | None = None,
    place_name: str | None = None,
) -> int:
    """Insert the website https://{name}-test.example.com labelled "Agency {name}", in
    *status* with *score* and the *platform* of its audit (no audit when pending or
    auditing), with a Phorge task when *radar*, and with a place named *place_name* in
    *country* when it is given; return its id."""
    audited = status in ("audited", "failed")
    supported = None if platform is None else platform != "houzez"
    website_id: int = await conn.fetchval(
        "INSERT INTO websites (url, url_key, label, score, audit_data, audit_status,"
        " last_audited_at, audit_attempts, phorge_task_id)"
        " VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9) RETURNING id",
        f"https://{name}-test.example.com",
        f"{name}-test.example.com",
        f"Agency {name}",
        score,
        json.dumps({"score": score, "platform": platform, "platform_supported": supported})
        if audited
        else None,
        status,
        datetime.now(UTC) if audited else None,
        1 if status == "failed" else 0,
        5000 + len(name) if radar else None,
    )
    if country is not None:
        await conn.execute(
            "INSERT INTO places (source, source_id, url, url_key, name, country)"
            " VALUES ('overture', $1, $2, $3, $4, $5)",
            f"ov-{name}",
            f"https://{name}-test.example.com",
            f"{name}-test.example.com",
            place_name or f"Agency {name}",
            country,
        )
    return website_id


@pytest.fixture
async def _filter_cases(pool_conn: asyncpg.Connection, sofia_city_id: int) -> dict[str, int]:
    """One website per case of the filters of the Websites page, by name:

    - antwerp: in Belgium, on Zabun (supported), audited with score 80, in Radar;
    - sofia: in Sofia (Bulgaria, through its city), on Houzez (not supported), audited
      with score 30;
    - paris: in France, whose place is named "Maison Parisienne", audited with score 10
      and no platform;
    - lyon: in France, on Omnicasa (supported), failed after an audit with score 55;
    - queued: no place, pending without an audit, in Radar;
    - running: no place, auditing without an audit.
    """
    cases = {
        "antwerp": await _insert_filter_case(
            pool_conn, "antwerp", score=80, platform="zabun", radar=True, country="BE"
        ),
        "sofia": await _insert_filter_case(pool_conn, "sofia", score=30, platform="houzez"),
        "paris": await _insert_filter_case(
            pool_conn, "paris", score=10, country="FR", place_name="Maison Parisienne"
        ),
        "lyon": await _insert_filter_case(
            pool_conn, "lyon", status="failed", score=55, platform="omnicasa", country="FR"
        ),
        "queued": await _insert_filter_case(pool_conn, "queued", status="pending", radar=True),
        "running": await _insert_filter_case(pool_conn, "running", status="auditing"),
    }
    await link_city(pool_conn, cases["sofia"], sofia_city_id)
    return cases


@pytest.mark.parametrize(
    ("query", "listed"),
    [
        ("", {"antwerp", "sofia", "paris", "lyon", "queued", "running"}),
        # q: the name of the display place, else the label, and the URL, in any case.
        ("q=maison", {"paris"}),
        ("q=AGENCY+L", {"lyon"}),
        ("q=Sofia-Test.Example", {"sofia"}),
        ("q=++", {"antwerp", "sofia", "paris", "lyon", "queued", "running"}),
        # country: a place in one of the countries, by its own country or its city's.
        ("country=BE", {"antwerp"}),
        ("country=fr&country=BG", {"sofia", "paris", "lyon"}),
        ("country=XX", {"antwerp", "sofia", "paris", "lyon", "queued", "running"}),
        # platform: the platforms, and none for no platform, without an audit too.
        ("platform=zabun", {"antwerp"}),
        ("platform=zabun&platform=omnicasa&platform=realhomes", {"antwerp", "lyon"}),
        ("platform=none", {"paris", "queued", "running"}),
        ("platform=houzez&platform=none", {"sofia", "paris", "queued", "running"}),
        # radar: in or out of Real Estate Radar.
        ("radar=in", {"antwerp", "queued"}),
        ("radar=out", {"sofia", "paris", "lyon", "running"}),
        ("radar=maybe", {"antwerp", "sofia", "paris", "lyon", "queued", "running"}),
        # score: the band of an audited website, none without an audit.
        ("score=high", {"antwerp", "lyon"}),
        ("score=mid", {"sofia"}),
        ("score=low", {"paris"}),
        ("score=none", {"queued", "running"}),
        ("score=mid&score=low", {"sofia", "paris"}),
        # status: the audit status.
        ("status=pending", {"queued"}),
        ("status=audited", {"antwerp", "sofia", "paris"}),
        ("status=auditing&status=failed", {"running", "lyon"}),
        # Two filters combined: AND between names.
        ("country=FR&score=high", {"lyon"}),
        ("radar=in&platform=none", {"queued"}),
        ("q=agency&status=audited&score=high&score=mid", {"antwerp", "sofia"}),
    ],
)
async def test_websites_page_filters(
    client: httpx.AsyncClient, _filter_cases: dict[str, int], query: str, listed: set[str]
) -> None:
    """Each filter lists its websites; filters of different names combine with AND, the
    values of one name with OR, and an unknown value is dropped."""
    response = await client.get(f"/websites?{query}")

    assert response.status_code == 200
    assert _listed(response.text) == {_filter_cases[name] for name in listed}


def test_website_filters_drop_unknown_values_and_keep_the_order_of_their_choices() -> None:
    query = QueryParams(
        "q=+Immo+&country=fr&country=ZZ&country=be&platform=none&platform=zabun"
        "&platform=wix&radar=out&score=low&score=high&score=top&status=failed&status=done"
    )

    filters = WebsiteFilters.parse(query, ["BE", "BG", "FR"])

    assert filters == WebsiteFilters(
        q="Immo",
        countries=("BE", "FR"),
        platforms=("zabun", "none"),
        radar="out",
        scores=("high", "low"),
        statuses=("failed",),
    )
    assert filters.query() == [
        ("q", "Immo"),
        ("country", "BE"),
        ("country", "FR"),
        ("platform", "zabun"),
        ("platform", "none"),
        ("radar", "out"),
        ("score", "high"),
        ("score", "low"),
        ("status", "failed"),
    ]
    assert not WebsiteFilters.parse(QueryParams("platform=supported&radar=&page=2"), ["BE"])


async def test_websites_page_is_sorted_by_score(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection
) -> None:
    low = await _insert_platform_website(pool_conn, "low", "zabun", True, score=10)
    high = await _insert_platform_website(pool_conn, "high", "zabun", True, score=90)

    html = (await client.get("/websites?platform=zabun")).text

    assert html.index(f'href="/website/{high}"') < html.index(f'href="/website/{low}"')


async def test_websites_page_pager_keeps_the_filters(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection
) -> None:
    """The pager of a filtered page links to the pages of the same filters."""
    await pool_conn.execute(
        """\
        INSERT INTO websites (url, url_key, label, score, audit_data, audit_status,
                              last_audited_at)
        SELECT 'https://agency-' || n || '.example.com', 'agency-' || n || '.example.com',
               'Agency ' || lpad(n::text, 3, '0'), 50,
               '{"platform": "zabun", "platform_supported": true}', 'audited', now()
        FROM generate_series(1, 60) AS n\
        """
    )
    await _insert_platform_website(pool_conn, "other", "houzez", False)
    await _insert_platform_website(pool_conn, "low", "zabun", True, score=10)
    filtered = "/websites?q=agency&amp;platform=zabun&amp;platform=none&amp;score=high"

    first = await client.get("/websites?score=high&platform=none&platform=zabun&q=agency")
    second = await client.get("/websites?score=high&platform=none&platform=zabun&q=agency&page=2")

    assert _filter_bar(first.text).found == "60 websites"
    assert _range(first.text) == "1–50 of 60"
    assert _range(second.text) == "51–60 of 60"
    assert _agencies(first.text) == [f"Agency {n:03d}" for n in range(1, 51)]
    assert _pager_links(first.text) == [f"{filtered}&amp;page=2", f"{filtered}&amp;page=2"]
    assert _agencies(second.text) == [f"Agency {n:03d}" for n in range(51, 61)]
    assert _pager_links(second.text) == [filtered, filtered]


@pytest.fixture
async def _sort_cases(pool_conn: asyncpg.Connection, sofia_city_id: int) -> dict[str, int]:
    """Three websites, inserted in this order, that each order of the Websites table
    sorts differently from their ids, by name:

    - charlie: in Sofia (Bulgaria), on Zabun, audited two days ago with score 30, in
      Radar with task T5007;
    - alpha: in Belgium without a city, on Houzez, failed after an audit today with
      score 80, not in Radar;
    - bravo: no place, pending without an audit, in Radar with task T5005.
    """
    cases = {
        "charlie": await _insert_filter_case(
            pool_conn, "charlie", score=30, platform="zabun", radar=True
        ),
        "alpha": await _insert_filter_case(
            pool_conn, "alpha", status="failed", score=80, platform="houzez", country="BE"
        ),
        "bravo": await _insert_filter_case(pool_conn, "bravo", status="pending", radar=True),
    }
    await link_city(pool_conn, cases["charlie"], sofia_city_id)
    await pool_conn.execute(
        "UPDATE websites SET last_audited_at = now() - interval '2 days' WHERE id = $1",
        cases["charlie"],
    )
    return cases


def _rows_in_order(html: str) -> list[int]:
    """The ids of the websites of the rows of a Websites table, in their order."""
    return [int(id) for id in re.findall(r'<a href="/website/(\d+)" class="stretched-link', html)]


@pytest.mark.parametrize(
    ("query", "order"),
    [
        # The default, and an unknown value: the highest score first, unaudited last.
        ("", ["alpha", "charlie", "bravo"]),
        ("sort=bogus", ["alpha", "charlie", "bravo"]),
        ("sort=--score", ["alpha", "charlie", "bravo"]),
        ("sort=-score", ["alpha", "charlie", "bravo"]),
        ("sort=score", ["charlie", "alpha", "bravo"]),
        # The name of the row.
        ("sort=name", ["alpha", "bravo", "charlie"]),
        ("sort=-name", ["charlie", "bravo", "alpha"]),
        # The country, then the city; no location last.
        ("sort=location", ["alpha", "charlie", "bravo"]),
        ("sort=-location", ["charlie", "alpha", "bravo"]),
        # The platform id; no platform last.
        ("sort=platform", ["alpha", "charlie", "bravo"]),
        ("sort=-platform", ["charlie", "alpha", "bravo"]),
        # The audit status.
        ("sort=status", ["charlie", "alpha", "bravo"]),
        ("sort=-status", ["bravo", "alpha", "charlie"]),
        # In Real Estate Radar first, by task; then the others.
        ("sort=radar", ["bravo", "charlie", "alpha"]),
        ("sort=-radar", ["alpha", "charlie", "bravo"]),
        # The date of the audit; no audit last.
        ("sort=audited", ["charlie", "alpha", "bravo"]),
        ("sort=-audited", ["alpha", "charlie", "bravo"]),
    ],
)
async def test_websites_page_sorts_by_a_column(
    client: httpx.AsyncClient, _sort_cases: dict[str, int], query: str, order: list[str]
) -> None:
    """The query parameter sort orders the table by a column, descending with a "-" in
    front; an unknown value gives the default, the highest score first."""
    response = await client.get(f"/websites?{query}")

    assert response.status_code == 200
    assert _rows_in_order(response.text) == [_sort_cases[name] for name in order]


@pytest.mark.parametrize("path", ["/websites", "/websites?sort=score", "/countries/bulgaria"])
async def test_websites_list_equal_scores_by_name(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection, sofia_city_id: int, path: str
) -> None:
    """At equal score, the order by score lists the websites by name, in both directions
    and on the country page, not by id."""
    cases = {
        name: await _insert_filter_case(pool_conn, name, score=50)
        for name in ("charlie", "alpha", "bravo")
    }
    for website_id in cases.values():
        await link_city(pool_conn, website_id, sofia_city_id)

    html = (await client.get(path)).text

    assert _rows_in_order(html) == [cases[name] for name in ("alpha", "bravo", "charlie")]


def _sort_headers(html: str) -> dict[str, tuple[str, str | None]]:
    """The link and the aria-sort of each sortable header of a Websites table, by title."""
    return {
        title: (unescape(href), (re.findall(r'aria-sort="(\w+)"', attrs) or [None])[0])
        for attrs, href, title in re.findall(
            r'<th([^>]*)><a class="sort-link[^"]*" href="([^"]*)">([^<]*)', html
        )
    }


@pytest.mark.parametrize(
    ("query", "headers"),
    [
        (
            "",
            {
                "Website": ("/websites?sort=name", None),
                "Location": ("/websites?sort=location", None),
                "Platform": ("/websites?sort=platform", None),
                "Score": ("/websites?sort=score", "descending"),
                "Status": ("/websites?sort=status", None),
                "In Radar": ("/websites?sort=radar", None),
                "Audited": ("/websites?sort=-audited", None),
            },
        ),
        (
            "sort=name&radar=out&q=agency",
            {
                "Website": ("/websites?q=agency&radar=out&sort=-name", "ascending"),
                "Location": ("/websites?q=agency&radar=out&sort=location", None),
                "Platform": ("/websites?q=agency&radar=out&sort=platform", None),
                "Score": ("/websites?q=agency&radar=out", None),
                "Status": ("/websites?q=agency&radar=out&sort=status", None),
                "In Radar": ("/websites?q=agency&radar=out&sort=radar", None),
                "Audited": ("/websites?q=agency&radar=out&sort=-audited", None),
            },
        ),
        (
            "sort=-audited&platform=none",
            {
                "Website": ("/websites?platform=none&sort=name", None),
                "Location": ("/websites?platform=none&sort=location", None),
                "Platform": ("/websites?platform=none&sort=platform", None),
                "Score": ("/websites?platform=none", None),
                "Status": ("/websites?platform=none&sort=status", None),
                "In Radar": ("/websites?platform=none&sort=radar", None),
                "Audited": ("/websites?platform=none&sort=audited", "descending"),
            },
        ),
    ],
)
async def test_websites_headers_sort_by_their_column(
    client: httpx.AsyncClient,
    _sort_cases: dict[str, int],
    query: str,
    headers: dict[str, tuple[str, str | None]],
) -> None:
    """Each header links to the order by its column with the filters kept; the sorted
    column has aria-sort and an arrow, and its link flips the direction. The score and
    the audit date sort in descending order first, the other columns in ascending."""
    html = (await client.get(f"/websites?{query}")).text

    assert _sort_headers(html) == headers
    assert html.count("aria-sort=") == 1
    assert html.count('class="sort-arrow"') == 1


async def test_websites_filters_keep_the_order(
    client: httpx.AsyncClient, _sort_cases: dict[str, int]
) -> None:
    """The filter bar keeps the order of the table: the form sends it, and "Clear
    filters" and "Select all" link to it; the default order stays out of the URL."""
    html = (await client.get("/websites?sort=-name&radar=in")).text
    bar = _filter_bar(html)

    assert '<input type="hidden" name="sort" value="-name">' in html
    assert bar.clear == "/websites?sort=-name"
    assert bar.select_all["platform"]["Detected, not supported"] == (
        "/websites?platform=whise&platform=houzez&radar=in&sort=-name"
    )

    default = (await client.get("/websites?radar=in&sort=-score")).text

    assert 'name="sort"' not in default
    assert _filter_bar(default).clear == "/websites"


async def test_websites_pager_keeps_the_order(
    client: httpx.AsyncClient, _seed_120_sofia_websites: None
) -> None:
    """The pager of a sorted page links to the pages of the same order."""
    first = await client.get("/websites?sort=-name")
    second = await client.get("/websites?sort=-name&page=2")

    assert _agencies(first.text) == [f"Agency {n:03d}" for n in range(120, 70, -1)]
    assert _pager_links(first.text)[0] == "/websites?sort=-name&amp;page=2"
    assert _agencies(second.text) == [f"Agency {n:03d}" for n in range(70, 20, -1)]
    assert _pager_links(second.text)[0] == "/websites?sort=-name"


@pytest.mark.parametrize(
    "path", ["/countries/bulgaria?sort=-name", "/countries/bulgaria/sofia?sort=-name"]
)
async def test_country_and_city_websites_keep_the_default_order_and_plain_headers(
    client: httpx.AsyncClient, _seed_120_sofia_websites: None, path: str
) -> None:
    """The Websites tables of a country and of a city ignore sort: the highest score
    first, by name at equal score, with headers that are no links."""
    html = (await client.get(path)).text

    assert _agencies(html) == [f"Agency {n:03d}" for n in range(1, 51)]
    assert "sort-link" not in html
    assert "aria-sort" not in html
    assert "<th>Website</th>" in html
    assert '<th class="text-end">Score</th>' in html
    assert "sort=" not in "".join(_pager_links(html))


@pytest.mark.parametrize(
    ("platform", "supported", "tag"),
    [
        ("zabun", True, '<span class="platform-tag platform-tag-supported" title="Supported">'),
        (
            "houzez",
            False,
            '<span class="platform-tag platform-tag-unsupported" title="Not supported">',
        ),
        (None, None, None),
    ],
)
async def test_website_row_shows_the_platform_tag(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    platform: str | None,
    supported: bool | None,
    tag: str | None,
) -> None:
    """The row shows the platform label in an accent tag when the platform is supported,
    grey when not, and no tag without a platform."""
    website_id = await _insert_platform_website(pool_conn, "badge", platform, supported)

    for html in (
        (await client.get("/websites")).text,
        (await client.get(f"/htmx/website/{website_id}/row")).text,
    ):
        row = _row(html, website_id)
        if tag is None:
            assert "platform-tag" not in row
        else:
            assert f"{tag}{platform_label(platform)}</span>" in row


async def test_website_rows_show_the_score_badge_and_the_status(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection
) -> None:
    """An audited website shows the badge of its score; one never audited, with the
    default score 0, a dash."""
    audited = await _insert_platform_website(pool_conn, "audited", None, None, score=35)
    pending = await pool_conn.fetchval(
        "INSERT INTO websites (url, url_key, label) VALUES ('https://pending-test.example.com',"
        " 'pending-test.example.com', 'Agency pending') RETURNING id"
    )
    html = (await client.get("/websites")).text

    for website_id, badge, status in (
        (audited, '<span class="score-badge score-mid" title="Mid score">35</span>', "Audited"),
        (
            pending,
            '<span class="score-badge score-none" title="Not audited yet">—</span>',
            "Pending",
        ),
    ):
        row = _row(html, website_id)
        assert badge in row
        assert f'<span class="audit-status-dot" aria-hidden="true"></span>{status}</span>' in row


async def test_website_row_shows_location_platform_radar_and_audit_date(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection, sofia_city_id: int
) -> None:
    """A row of /websites, of the country and city pages and of the HTMX partial shows
    the city and country of the display place, the platform tag, the In Real Estate
    Radar tag with the task number, and the audit date, relative, with the date in its
    title; its menu offers a re-audit."""
    audited_at = datetime.now(UTC) - timedelta(days=2, hours=1)
    website_id: int = await pool_conn.fetchval(
        "INSERT INTO websites (url, url_key, label, score, audit_data, audit_status,"
        " last_audited_at, phorge_task_id) VALUES ('https://row-test.example.com',"
        " 'row-test.example.com', 'Agency row', 85, $1, 'audited', $2, 1452) RETURNING id",
        json.dumps({"score": 85, "platform": "realhomes", "platform_supported": True}),
        audited_at,
    )
    await link_city(pool_conn, website_id, sofia_city_id)

    for path in (
        "/websites",
        "/countries/bulgaria",
        "/countries/bulgaria/sofia",
        f"/htmx/website/{website_id}/row",
    ):
        row = _row((await client.get(path)).text, website_id)
        assert re.search(
            r'<td class="website-location">\s*Sofia<div class="website-country">Bulgaria</div>',
            row,
        ), path
        # The tags and the audit date sit above the row's stretched link, so that
        # their titles can be hovered.
        lift = '<span class="position-relative z-2">'
        assert f"{lift}{_platform_tag('realhomes', True)}</span>" in row
        assert f"{lift}{_radar_tag(1452)}</span>" in row
        assert (
            f'{lift}<time datetime="{audited_at.isoformat()}"'
            f' title="{audited_at:%Y-%m-%d %H:%M} UTC">2 days ago</time></span>'
        ) in row
        assert f'hx-post="/htmx/website/{website_id}/audit"' in row
        assert ">Re-audit</button>" in row


async def test_website_row_shows_the_city_of_the_display_place(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection, sofia_city_id: int
) -> None:
    """A website with places in two cities shows the city of its display place, the
    Overture place before the OpenStreetMap one."""
    website_id = await _insert_platform_website(pool_conn, "two", None, None)
    await link_city(pool_conn, website_id, sofia_city_id)
    await pool_conn.execute(
        "INSERT INTO places (source, source_id, url, url_key, name, city_id)"
        " VALUES ('overture', 'ov-two', 'https://two-test.example.com', 'two-test.example.com',"
        " 'Agency two', $1)",
        await _bg_city_id(pool_conn, "plovdiv"),
    )

    row = _row((await client.get("/websites")).text, website_id)

    assert re.search(r'<td class="website-location">\s*Plovdiv<div', row)
    assert "Sofia" not in row


async def test_website_rows_without_a_city_a_place_or_an_audit(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection
) -> None:
    """A website whose place has a country but no city shows the country alone; one
    without a place, a dash. A website never audited shows a dash for its audit date
    and an "Audit" in its menu; one without a Phorge task, no In Radar tag."""
    country_only = await _insert_filter_case(pool_conn, "country", country="BE")
    pending = await _insert_filter_case(pool_conn, "pending", status="pending")

    html = (await client.get("/websites")).text

    row = _row(html, country_only)
    assert re.search(r'<td class="website-location">\s*Belgium\s*</td>', row)
    assert ">Re-audit</button>" in row
    row = _row(html, pending)
    assert re.search(r'<td class="website-location">\s*<span class="text-muted">—</span>', row)
    assert str(_audit_date(None)) in row
    assert ">Audit</button>" in row
    assert "radar-tag" not in row


async def test_websites_page_audits_a_website_without_a_country(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection
) -> None:
    """The audit button of the Websites page works for a website that has no place."""
    website_id = await _insert_platform_website(pool_conn, "nowhere", None, None)
    html = (await client.get("/websites")).text
    assert f'hx-post="/htmx/website/{website_id}/audit"' in html

    with patch(
        "agency_audit.loop.audits.retry",
        new_callable=AsyncMock,
        return_value=_fake_audit_result(66),
    ):
        response = await client.post(f"/htmx/website/{website_id}/audit")

    assert response.status_code == 200
    row = await _fetch_website(pool_conn, website_id)
    assert (row["audit_status"], row["score"]) == ("audited", 66)


# ──────────────────────────────────────────────────────────────────────
# HTMX recent activity
# ──────────────────────────────────────────────────────────────────────


async def test_htmx_recent_activity(client: httpx.AsyncClient) -> None:
    """Recent activity renders (empty) with seeded data."""
    response = await client.get("/htmx/recent-activity")
    assert response.status_code == 200


# ──────────────────────────────────────────────────────────────────────
# API endpoint
# ──────────────────────────────────────────────────────────────────────


async def test_api_stats(client: httpx.AsyncClient) -> None:
    """JSON stats endpoint returns expected keys with real (seeded) data."""
    response = await client.get("/api/stats")
    assert response.status_code == 200
    data = response.json()
    assert "countries" in data
    assert "cities_total" in data
    assert "websites_total" in data
    assert "cities_covered" in data
    assert "websites_in_radar" in data
    assert "avg_score" in data


# ──────────────────────────────────────────────────────────────────────
# Query helper integration tests — async, against the real database
# ──────────────────────────────────────────────────────────────────────


@pytest.fixture
async def _app_pool(pool_conn: asyncpg.Connection) -> asyncpg.Pool:
    """The pool that ``get_pool()`` hands the web app's query helpers.

    It is the ``OneConnectionPool`` over ``pool_conn``, not a new pool: the
    queries of the helpers run in the test's transaction, which teardown rolls
    back. The annotation is ``get_pool()``'s ``asyncpg.Pool``, the type that
    the helpers take.
    """
    from agency_audit.db import get_pool

    return await get_pool()


# ── Helper: read baseline counts from the seeded database ─────────────


async def _baseline(pool: asyncpg.Pool) -> dict[str, int]:
    """Return counts of the baseline seed data so tests can compute deltas."""
    async with pool.acquire() as conn:
        return {
            "active_countries": await conn.fetchval("SELECT COUNT(*) FROM countries WHERE active"),
            # Cities the dashboard lists: at or above the threshold.
            "total_cities": await conn.fetchval(
                "SELECT COUNT(*) FROM cities WHERE population >= $1",
                settings.city_min_population,
            ),
            "total_websites": await conn.fetchval("SELECT COUNT(*) FROM websites"),
            "audited_websites": await conn.fetchval(
                "SELECT COUNT(*) FROM websites WHERE audit_status = 'audited'"
            ),
        }


@pytest.mark.asyncio
async def test_overview_stats(_app_pool: asyncpg.Pool) -> None:
    from agency_audit.web.app import _overview_stats

    base = await _baseline(_app_pool)

    # Seed test websites with known scores for distribution testing.
    async with _app_pool.acquire() as conn:
        await conn.execute(
            """\
            INSERT INTO websites (url, url_key, label, score, audit_status, last_audited_at) VALUES
                ('https://test-high.example.com', 'test-high.example.com', 'High', 80, 'audited',
                    now()),
                ('https://test-mid.example.com', 'test-mid.example.com', 'Mid', 30, 'audited',
                    now()),
                ('https://test-low.example.com', 'test-low.example.com', 'Low', 10, 'audited',
                    now()),
                ('https://test-neg.example.com', 'test-neg.example.com', 'Neg', -5, 'audited',
                    now()),
                ('https://test-pending.example.com', 'test-pending.example.com',
                    'Pend', 0, 'pending', NULL)\
            """
        )
        # A website in Real Estate Radar covers Sofia; a city of an inactive country
        # counts nowhere.
        await conn.execute("UPDATE websites SET phorge_task_id = 9 WHERE label = 'High'")
        high = await conn.fetchval("SELECT id FROM websites WHERE label = 'High'")
        await link_city(conn, high, await _bg_city_id(conn, "sofia"))
        await insert_city(conn, "test-berlin", settings.city_min_population, country="DE")

    stats = await _overview_stats(_app_pool)

    # Assert against the baseline + our inserts. The seed has cities in BG alone.
    assert stats["countries"] == base["active_countries"]
    assert stats["cities_total"] == base["total_cities"]
    assert stats["cities_covered"] == 1
    assert stats["websites_in_radar"] == 1
    assert stats["websites_pending"] == 1
    assert stats["avg_score"] == 28.75
    # 4 audited websites added + existing audited
    assert stats["websites_audited"] == base["audited_websites"] + 4
    # 5 total websites (4 audited + 1 pending) + existing
    assert stats["websites_total"] == base["total_websites"] + 5

    # Score distribution — the database is pristine, so the buckets hold
    # exactly our four audited inserts.
    buckets = {b["bucket"]: b["cnt"] for b in stats["score_distribution"]}
    assert buckets["50+"] == 1  # 80
    assert buckets["20-49"] == 1  # 30
    assert buckets["0-19"] == 1  # 10
    assert buckets["negative"] == 1  # -5


@pytest.mark.asyncio
async def test_country_list(_app_pool: asyncpg.Pool) -> None:
    from agency_audit.countries import country_list

    result = await country_list(_app_pool)

    # Every country, the inactive ones too, in discovery order.
    assert len(result) == 44
    assert [(r["iso"], r["slug"]) for r in result[:4]] == [
        ("ES", "spain"),
        ("BE", "belgium"),
        ("BG", "bulgaria"),
        ("DE", "germany"),
    ]
    assert {r["iso"] for r in result if r["active"]} == {"BE", "BG", "ES", "RS"}

    # BG has the 20 seeded cities, all above the threshold, none with a website yet.
    bg = [r for r in result if r["iso"] == "BG"][0]
    assert bg["discovery_rank"] == 3
    assert bg["cities"] == 20
    assert bg["cities_covered"] == 0
    assert bg["coverage"] == 0.0
    # A country without cities has no coverage.
    assert [r for r in result if r["iso"] == "DE"][0]["coverage"] is None
    assert bg["websites_total"] == 0  # no websites yet

    assert await country_list(_app_pool, "BG") == [bg]


@pytest.mark.asyncio
async def test_country_list_with_websites(_app_pool: asyncpg.Pool) -> None:
    """Country list with websites reflecting real JOIN aggregates."""
    from agency_audit.countries import country_list

    async with _app_pool.acquire() as conn:
        # Resolve Sofia's actual ID.
        sofia_id = await conn.fetchval(
            "SELECT id FROM cities WHERE country = 'BG' AND slug = 'sofia'"
        )
        assert sofia_id is not None

        row = await conn.fetchrow(
            """\
            INSERT INTO websites (url, url_key, label, score, audit_status, last_audited_at)
            VALUES ('https://test-list.example.com', 'test-list.example.com',
                'List Agency', 60, 'audited', now())
            RETURNING id\
            """
        )
        website_id = row["id"]
        await link_city(conn, website_id, sofia_id)

    # A website without a Phorge task does not cover its city.
    result = await country_list(_app_pool)
    bg = [r for r in result if r["iso"] == "BG"][0]
    assert bg["cities_covered"] == 0

    async with _app_pool.acquire() as conn:
        await conn.execute("UPDATE websites SET phorge_task_id = 1426 WHERE id = $1", website_id)
    result = await country_list(_app_pool)
    bg = [r for r in result if r["iso"] == "BG"][0]
    assert bg["cities_covered"] == 1
    assert bg["coverage"] == 5.0
    assert bg["websites_total"] == 1
    assert bg["websites_audited"] == 1
    assert float(bg["avg_score"]) == 60.0


@pytest.mark.asyncio
async def test_country_average_counts_each_website_once(_app_pool: asyncpg.Pool) -> None:
    """A website linked to two cities of a country counts once in its average score."""
    from agency_audit.countries import country_list
    from agency_audit.loop.tracking import get_progress

    async with _app_pool.acquire() as conn:
        sofia_id = await conn.fetchval(
            "SELECT id FROM cities WHERE country = 'BG' AND slug = 'sofia'"
        )
        plovdiv_id = await conn.fetchval(
            "SELECT id FROM cities WHERE country = 'BG' AND slug = 'plovdiv'"
        )
        a_id = await conn.fetchval(
            """\
            INSERT INTO websites (url, url_key, label, score, audit_status, last_audited_at)
            VALUES ('https://a.example.com', 'a.example.com', 'A', 80, 'audited', now())
            RETURNING id\
            """
        )
        b_id = await conn.fetchval(
            """\
            INSERT INTO websites (url, url_key, label, score, audit_status, last_audited_at)
            VALUES ('https://b.example.com', 'b.example.com', 'B', 20, 'audited', now())
            RETURNING id\
            """
        )
        await link_city(conn, a_id, sofia_id)
        await link_city(conn, a_id, plovdiv_id)
        await link_city(conn, b_id, sofia_id)

    # (80 + 20) / 2, not (80 + 80 + 20) / 3.
    bg = next(r for r in await country_list(_app_pool) if r["iso"] == "BG")
    assert bg["websites_audited"] == 2
    assert float(bg["avg_score"]) == 50.0

    progress = await get_progress()
    bg_progress = next(c for c in progress["per_country"] if c["iso"] == "BG")
    assert bg_progress["websites_audited"] == 2
    assert bg_progress["avg_score"] == 50.0


@pytest.mark.asyncio
async def test_progress_shows_the_country_average_of_country_list(
    _app_pool: asyncpg.Pool,
) -> None:
    """get_progress shows the two-decimal average of country_list, not a re-rounded one."""
    from agency_audit.countries import country_list
    from agency_audit.loop.tracking import get_progress

    async with _app_pool.acquire() as conn:
        sofia_id = await conn.fetchval(
            "SELECT id FROM cities WHERE country = 'BG' AND slug = 'sofia'"
        )
        for i, score in enumerate((52, 52, 52, 53)):
            website_id = await conn.fetchval(
                """\
                INSERT INTO websites (url, url_key, label, score, audit_status, last_audited_at)
                VALUES ($1, $2, $3, $4, 'audited', now())
                RETURNING id\
                """,
                f"https://tie{i}.example.com",
                f"tie{i}.example.com",
                f"Tie {i}",
                score,
            )
            await link_city(conn, website_id, sofia_id)

    bg = next(r for r in await country_list(_app_pool) if r["iso"] == "BG")
    assert float(bg["avg_score"]) == 52.25

    progress = await get_progress()
    bg_progress = next(c for c in progress["per_country"] if c["iso"] == "BG")
    # Python's round(52.25, 1) would give 52.2.
    assert bg_progress["avg_score"] == 52.25


@pytest.mark.asyncio
async def test_country_detail(_app_pool: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch) -> None:
    from agency_audit.web.app import _country_detail

    monkeypatch.setattr(settings, "city_min_population", 50_000)
    base = await _baseline(_app_pool)
    result = await _country_detail(_app_pool, "bulgaria")
    assert result is not None
    assert result["country"] == {"iso": "BG", "label": "Bulgaria", "slug": "bulgaria"}
    assert "cities" in result
    # Vidin (48,071) and Kardzhali (43,880) are below the population threshold.
    assert len(result["cities"]) == base["total_cities"]
    assert {c["slug"] for c in result["cities"]}.isdisjoint({"vidin", "kardzhali"})
    assert result["min_population"] == 50000


@pytest.mark.asyncio
async def test_country_detail_lists_the_cities_above_the_threshold(
    _app_pool: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agency_audit.web.app import _country_detail

    monkeypatch.setattr(settings, "city_min_population", 300_000)

    result = await _country_detail(_app_pool, "bulgaria")

    assert result is not None
    assert [c["slug"] for c in result["cities"]] == ["sofia", "plovdiv", "varna"]


@pytest.mark.asyncio
async def test_country_detail_none(_app_pool: asyncpg.Pool) -> None:
    from agency_audit.web.app import _country_detail

    result = await _country_detail(_app_pool, "no-such-country")
    assert result is None


@pytest.mark.asyncio
async def test_website_detail(_app_pool: asyncpg.Pool) -> None:
    from agency_audit.web.app import _website_detail

    async with _app_pool.acquire() as conn:
        # Resolve Sofia's actual ID.
        sofia_id = await conn.fetchval(
            "SELECT id FROM cities WHERE country = 'BG' AND slug = 'sofia'"
        )
        assert sofia_id is not None

        row = await conn.fetchrow(
            """\
            INSERT INTO websites (url, url_key, label, score, audit_data, audit_status,
                                  last_audited_at)
            VALUES ('https://test-detail.example.com', 'test-detail.example.com', 'Test Detail', 80,
                    '{"score":80,"modules":{"robots":true}}', 'audited', now())
            RETURNING id\
            """
        )
        website_id = row["id"]
        await link_city(conn, website_id, sofia_id)

    result = await _website_detail(_app_pool, website_id)
    assert result is not None
    assert result["website"]["url"] == "https://test-detail.example.com"
    assert result["website"]["score"] == 80
    assert result["website"]["audit_status"] == "audited"
    assert isinstance(result["website"]["audit_data"], dict)
    assert result["website"]["audit_data"]["modules"]["robots"] is True
    assert "cities" in result
    assert len(result["cities"]) == 1
    assert result["cities"][0]["label"] == "Sofia"
    assert result["cities"][0]["sources"] == "osm"


@pytest.mark.asyncio
async def test_website_detail_none(_app_pool: asyncpg.Pool) -> None:
    from agency_audit.web.app import _website_detail

    result = await _website_detail(_app_pool, 99999)
    assert result is None


@pytest.mark.asyncio
async def test_city_counts_leave_out_cities_below_threshold(
    _app_pool: asyncpg.Pool,
) -> None:
    """A city below the threshold, or without population, is in no city count."""
    from agency_audit.countries import country_list
    from agency_audit.loop.tracking import get_progress
    from agency_audit.web.app import _overview_stats

    base = await _baseline(_app_pool)
    async with _app_pool.acquire() as conn:
        await insert_city(conn, "tiny-village", settings.city_min_population - 1)
        await insert_city(conn, "no-population", None)

    stats = await _overview_stats(_app_pool)
    assert stats["cities_total"] == base["total_cities"]

    bg = await country_list(_app_pool, "BG")
    assert bg[0]["cities"] == base["total_cities"]

    progress = await get_progress()
    assert progress["overview"]["cities_total"] == base["total_cities"]
    bg_progress = next(c for c in progress["per_country"] if c["iso"] == "BG")
    assert bg_progress["total_cities"] == base["total_cities"]


@pytest.mark.asyncio
async def test_recent_activity_empty(_app_pool: asyncpg.Pool) -> None:
    from agency_audit.web.app import _recent_activity

    result = await _recent_activity(_app_pool)
    # Pristine database: no places exist yet.
    assert result == []


async def _seed_found_places(conn: asyncpg.Connection) -> int:
    """Record three BG places found a day apart; return the id of the website of two.

    The OSM place in Sofia is the newest, then the Overture place in Plovdiv of
    the same website, then an Overture place without a website.
    """
    sofia = await _bg_city_id(conn, "sofia")
    plovdiv = await _bg_city_id(conn, "plovdiv")
    await record_place(
        conn,
        Place(
            "overture",
            "ov-plovdiv",
            "https://found.example.com/plovdiv",
            "Found Plovdiv",
            city_id=plovdiv,
        ),
    )
    recorded = await record_place(
        conn, Place("osm", "node/7", "https://found.example.com", "Found Sofia", city_id=sofia)
    )
    assert recorded is not None
    await conn.execute(
        "INSERT INTO places (source, source_id, url, url_key, name, city_id, country)"
        " VALUES ('overture', 'ov-no-site', NULL, NULL, 'No Site', $1, 'BG')",
        sofia,
    )
    await conn.execute(
        """
        UPDATE places SET first_seen = now() - CASE source_id
            WHEN 'node/7' THEN interval '1 day'
            WHEN 'ov-plovdiv' THEN interval '2 days'
            ELSE interval '3 days' END
        """
    )
    return recorded.website_id


@pytest.mark.asyncio
async def test_recent_activity_lists_the_places_found_newest_first(
    _app_pool: asyncpg.Pool,
) -> None:
    from agency_audit.web.app import _recent_activity

    async with _app_pool.acquire() as conn:
        website_id = await _seed_found_places(conn)
        website = await conn.fetchrow(
            "SELECT url, coalesce(wp.name, w.label) AS label FROM websites w"
            " JOIN website_place wp ON wp.website_id = w.id WHERE w.id = $1",
            website_id,
        )

    result = await _recent_activity(_app_pool, limit=50)

    assert [
        (r["source"], r["name"], r["city_label"], r["website_id"], r["website_url"]) for r in result
    ] == [
        ("osm", "Found Sofia", "Sofia", website_id, website["url"]),
        ("overture", "Found Plovdiv", "Plovdiv", website_id, website["url"]),
        ("overture", "No Site", "Sofia", None, None),
    ]
    assert [r["website_label"] for r in result] == [website["label"], website["label"], None]
    assert result[0]["first_seen"] > result[1]["first_seen"] > result[2]["first_seen"]

    assert [r["name"] for r in await _recent_activity(_app_pool, limit=2)] == [
        "Found Sofia",
        "Found Plovdiv",
    ]


async def test_overview_shows_the_places_found(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection
) -> None:
    website_id = await _seed_found_places(pool_conn)

    url_of_website = await pool_conn.fetchval("SELECT url FROM websites WHERE id = $1", website_id)

    for url in ("/", "/htmx/recent-activity"):
        html = (await client.get(url)).text
        assert "<th>When</th><th>Source</th><th>Place and website</th><th>City</th>" in html
        assert (
            f'<a class="fw-semibold text-decoration-none" href="/website/{website_id}">'
            f'Found Sofia</a>\n                <div class="small text-muted">{url_of_website}</div>'
        ) in html
        assert "OpenStreetMap" in html
        assert "Plovdiv" in html
        assert re.search(r"No Site</span>\s*<div class=\"small text-muted\">No website</div>", html)
        assert re.search(r"<td class=\"text-nowrap\">\d{1,2} [A-Z][a-z]{2}, \d\d:\d\d</td>", html)


async def test_recent_audits_lists_the_last_audit_of_each_website_newest_first(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection, sofia_city_id: int
) -> None:
    """A failed audit counts by its time and shows "Failed" with its error, also when
    the website keeps its earlier result; a claim released without a result keeps the
    date and result of the audit before it. Websites waiting for an audit and failures
    without a known time are absent."""

    async def website(key: str, status: str, **columns: Any) -> int:
        """Insert the website *key* with *status* and the values of *columns*."""
        columns = {"audit_status": status, **columns}
        names = ", ".join(columns)
        values = ", ".join(f"${i}" for i in range(4, 4 + len(columns)))
        website_id: int = await pool_conn.fetchval(
            f"INSERT INTO websites (url, url_key, label, {names})"
            f" VALUES ($1, $2, $3, {values}) RETURNING id",
            f"https://{key}.example/",
            f"{key}.example",
            key.capitalize(),
            *columns.values(),
        )
        return website_id

    def at(moment: str) -> datetime:
        return datetime.fromisoformat(f"2026-12-24T{moment}:00+00:00")

    claimed = datetime.now(UTC) - timedelta(hours=3)
    succeeded = await website("succeeded", "audited", score=41, last_audited_at=at("08:58"))
    await link_city(pool_conn, succeeded, sofia_city_id)
    await website(
        "first", "failed", audit_attempts=1, audit_last_error="timeout", audit_failed_at=at("09:00")
    )
    await website(
        "reaudit",
        "audited",
        score=55,
        last_audited_at=at("08:00") - timedelta(days=20),
        audit_attempts=1,
        audit_last_error="Server <disconnected>",
        audit_failed_at=at("08:59"),
    )
    # An exception without a message leaves an empty error.
    await website(
        "silent",
        "audited",
        score=33,
        last_audited_at=at("08:00") - timedelta(days=10),
        audit_attempts=1,
        audit_last_error="",
        audit_failed_at=at("08:55"),
    )
    # Two claims newer than the last audit, which a killed tick left.
    await website(
        "released-ok", "auditing", score=62, last_audited_at=at("08:57"), audit_claimed_at=claimed
    )
    await website(
        "released-failed",
        "auditing",
        score=20,
        last_audited_at=at("08:00") - timedelta(days=30),
        audit_attempts=1,
        audit_last_error="refused",
        audit_failed_at=at("08:56"),
        audit_claimed_at=claimed,
    )
    # Absent: waiting for an audit, and a failure from before audit_failed_at.
    await website("pending", "pending")
    await website("auditing", "auditing", audit_claimed_at=datetime.now(UTC))
    await website("undated", "failed", audit_attempts=3, audit_last_error="gone")
    assert await release_stale_claims(120) == 2

    for url in ("/", "/htmx/recent-audits"):
        html = (await client.get(url)).text
        # The list in the Overview; the partial is the list alone.
        section = html.split('id="recent-audits"', 1)[-1].split('id="recent-activity"', 1)[0]
        assert [_text(row) for row in re.findall(r"<tr>(.*?)</tr>", section, re.DOTALL)] == [
            "When Website City Result",
            "24 Dec, 09:00 First https://first.example/ — Failed",
            "24 Dec, 08:59 Reaudit https://reaudit.example/ — Failed",
            "24 Dec, 08:58 Succeeded https://succeeded.example/ Sofia 41",
            "24 Dec, 08:57 Released-ok https://released-ok.example/ — 62",
            "24 Dec, 08:56 Released-failed https://released-failed.example/ — Failed",
            "24 Dec, 08:55 Silent https://silent.example/ — Failed",
        ], url
        assert 'title="Server &lt;disconnected&gt;"><span class="audit-status-dot"' in section
        assert 'title="refused"' in section
        assert f'href="/website/{succeeded}">Succeeded</a>' in section
        assert (
            '<a class="text-decoration-none" href="/countries/bulgaria/sofia">Sofia</a>' in section
        )


async def test_recent_audits_without_audits_says_so(client: httpx.AsyncClient) -> None:
    assert "No websites audited yet" in (await client.get("/htmx/recent-audits")).text


async def test_recent_audits_shows_15_websites(
    _app_pool: asyncpg.Pool, pool_conn: asyncpg.Connection
) -> None:
    from agency_audit.web.app import _recent_audits

    await pool_conn.execute(
        "INSERT INTO websites (url, url_key, label, score, audit_status, last_audited_at)"
        " SELECT 'https://s' || i || '.example', 's' || i || '.example', 'S' || i, 30,"
        " 'audited', now() - make_interval(mins => i) FROM generate_series(1, 20) AS i"
    )

    assert [r["label"] for r in await _recent_audits(_app_pool)] == [f"S{i}" for i in range(1, 16)]


# ──────────────────────────────────────────────────────────────────────
# Health endpoint
# ──────────────────────────────────────────────────────────────────────


async def test_health_healthy(anonymous_client: httpx.AsyncClient) -> None:
    """Health endpoint returns 200 when database is reachable, without a session."""
    response = await anonymous_client.get("/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "healthy"
    assert data["db"] == "connected"


async def test_health_unhealthy(caplog: pytest.LogCaptureFixture) -> None:
    """Health endpoint returns 503 when database is unreachable.

    The response leaves out the database error, which goes to the log.
    """
    with (
        patch("agency_audit.web.app.get_pool") as mock_get_pool,  # db-mock-check: ignore
        caplog.at_level(logging.ERROR, logger="agency_audit.web.app"),
    ):
        mock_get_pool.side_effect = RuntimeError("connection refused")

        async with _app_client(signed_in=False) as client:
            response = await client.get("/health")
    assert response.status_code == 503
    data = response.json()
    assert data == {"status": "unhealthy", "db": "disconnected"}
    assert "detail" not in data
    assert "connection refused" not in response.text
    [record] = [r for r in caplog.records if r.name == "agency_audit.web.app"]
    assert record.levelno == logging.ERROR
    assert record.exc_info is not None
    assert str(record.exc_info[1]) == "connection refused"


# ──────────────────────────────────────────────────────────────────────
# The sign-in that every page requires (auth.RequireSignIn)
# ──────────────────────────────────────────────────────────────────────

#: The paths of the routes that answer without a session; ``/static`` stands for the
#: paths below ``/static/``.
PUBLIC_ROUTES = {"/health", "/mcp", "/sign-in", "/auth/phorge", "/auth/callback", "/static"}


def _protected_requests() -> list[tuple[str, str]]:
    """The method and path of each request that a route outside :data:`PUBLIC_ROUTES`
    answers, with 1 for each path parameter. ``iter_route_contexts`` includes the
    routes of the included routers, of which ``app.routes`` holds one object each."""
    requests = []
    for context in iter_route_contexts(app.routes):
        if context.path in PUBLIC_ROUTES:
            continue
        path = re.sub(r"\{[^}]+\}", "1", context.path_format)
        for method in sorted(context.methods or {"GET"}):
            requests.append((method, path))
    return requests


def test_protected_requests_include_the_routes_of_routers() -> None:
    requests = _protected_requests()

    assert ("POST", "/sign-out") in requests
    assert ("GET", "/api/docs") in requests
    assert ("GET", "/openapi.json") in requests
    assert ("GET", "/api/stats") in requests
    assert ("POST", "/htmx/website/1/audit") in requests
    assert not [path for _, path in requests if path in PUBLIC_ROUTES]


@pytest.mark.parametrize(("method", "path"), _protected_requests())
async def test_every_route_without_session_leads_to_sign_in(
    anonymous_client: httpx.AsyncClient, method: str, path: str
) -> None:
    """A new route needs a session too: the test walks over the routes of the app."""
    response = await anonymous_client.request(method, path)

    assert response.status_code == 303
    if method in ("GET", "HEAD"):
        expected = f"/sign-in?{urlencode({'next': path})}"
    else:
        expected = "/sign-in?message=ended"
    assert response.headers["location"] == expected
    assert "set-cookie" not in response.headers


@pytest.mark.parametrize("path", ["/unknown", "/health/", "/mcp/", "/static", "/sign-in/x"])
async def test_unknown_path_without_session_leads_to_sign_in(
    anonymous_client: httpx.AsyncClient, path: str
) -> None:
    response = await anonymous_client.get(path, params={"x": "1"})

    assert response.status_code == 303
    assert response.headers["location"] == f"/sign-in?{urlencode({'next': f'{path}?x=1'})}"


async def test_public_paths_answer_without_session(anonymous_client: httpx.AsyncClient) -> None:
    """``/health`` and the stylesheet; ``test_mcp_endpoint_serves_the_read_only_tools``
    reads ``/mcp`` without a session too."""
    health = await anonymous_client.get("/health")
    css = await anonymous_client.get("/static/dashboard.css")
    sign_in = await anonymous_client.get("/sign-in")

    assert (health.status_code, health.json()["status"]) == (200, "healthy")
    assert css.status_code == 200
    assert css.headers["content-type"].startswith("text/css")
    assert sign_in.status_code == 200


async def test_signed_in_client_reaches_the_pages(client: httpx.AsyncClient) -> None:
    response = await client.get("/countries")

    assert response.status_code == 200
    assert '<span class="topbar-user-name">Ana Ivanova</span>' in response.text


async def test_session_without_user_leads_to_sign_in(pool_conn: asyncpg.Connection) -> None:
    """A session that a sign-in left unfinished, with its state and ``next``, is no
    sign-in."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"session": _session_cookie({"next": "/countries", "user": "Ana"})},
    ) as anonymous:
        response = await anonymous.get("/countries")

    assert response.status_code == 303
    assert response.headers["location"] == "/sign-in?next=%2Fcountries"


async def test_htmx_action_without_session_changes_nothing(
    anonymous_client: httpx.AsyncClient, pool_conn: asyncpg.Connection, _seed_bg_website: int
) -> None:
    """htmx follows ``HX-Redirect`` to the sign-in page, which returns to the open page
    after the sign-in; the audit does not start."""
    before = await _fetch_website(pool_conn, _seed_bg_website)

    with patch("agency_audit.loop.audits.retry", new_callable=AsyncMock) as mock_retry:
        response = await anonymous_client.post(
            f"/htmx/website/{_seed_bg_website}/audit",
            headers={
                "HX-Request": "true",
                "HX-Current-URL": "http://testserver/countries/bulgaria?page=2",
            },
        )

    assert response.status_code == 401
    assert response.headers["hx-redirect"] == (
        "/sign-in?message=ended&next=%2Fcountries%2Fbulgaria%3Fpage%3D2"
    )
    assert response.text == ""
    mock_retry.assert_not_awaited()
    row = await _fetch_website(pool_conn, _seed_bg_website)
    assert row["audit_status"] == before["audit_status"] == "audited"
    assert row["audit_attempts"] == before["audit_attempts"]


@pytest.mark.parametrize(
    ("current_url", "expected"),
    [
        ("http://testserver/", "/sign-in?message=ended&next=%2F"),
        ("http://testserver", "/sign-in?message=ended&next=%2F"),
        (None, "/sign-in?message=ended"),
    ],
)
async def test_htmx_poll_without_session_redirects_the_open_page(
    anonymous_client: httpx.AsyncClient, current_url: str | None, expected: str
) -> None:
    """The Overview polls its figures: the open page notices the end of the session."""
    headers = {"HX-Request": "true"}
    if current_url is not None:
        headers["HX-Current-URL"] = current_url

    response = await anonymous_client.get("/htmx/stats", headers=headers)

    assert response.status_code == 401
    assert response.headers["hx-redirect"] == expected


async def test_htmx_history_restore_without_session_is_a_get(
    anonymous_client: httpx.AsyncClient,
) -> None:
    """htmx ignores ``HX-Redirect`` when it restores a page of its history."""
    response = await anonymous_client.get(
        "/websites",
        params={"country": "BG"},
        headers={
            "HX-Request": "true",
            "HX-History-Restore-Request": "true",
            "HX-Current-URL": "http://testserver/countries",
        },
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/sign-in?next=%2Fwebsites%3Fcountry%3DBG"


async def test_lifespan_passes_the_sign_in_middleware() -> None:
    """The ``lifespan`` scope, sent through the whole app with its middleware, starts
    the session manager of ``/mcp``: it has no path and no session."""
    received = [{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}]
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return received.pop(0)

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await app({"type": "lifespan", "asgi": {"version": "3.0"}, "state": {}}, receive, send)

    assert sent == [{"type": "lifespan.startup.complete"}, {"type": "lifespan.shutdown.complete"}]


async def test_lifespan_closes_the_pool(fresh_db: asyncpg.Connection) -> None:
    """The end of the lifespan closes the pool that a request opened."""
    async with app.router.lifespan_context(app):
        pool = await get_pool()
        assert not pool.is_closing()

    assert pool.is_closing()


# ──────────────────────────────────────────────────────────────────────
# Phorge scraping task: /website/{id} button and /htmx/website/{id}/phorge-task
# ──────────────────────────────────────────────────────────────────────


@pytest.fixture
def phorge_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "phorge_api_token", "set")


@pytest.fixture
def conduit() -> MagicMock:
    """The Conduit client the route gets; no request leaves the test."""
    client = MagicMock()
    client.maniphest_search = AsyncMock(return_value=[])
    client.maniphest_edit = AsyncMock(return_value=PhorgeTask(1500, "PHID-TASK-new"))
    with patch("agency_audit.phorge.conduit_client", return_value=client):
        yield client


async def _phorge_task(pool_conn: asyncpg.Connection, website_id: int) -> tuple[Any, Any]:
    row = await pool_conn.fetchrow(
        "SELECT phorge_task_id, phorge_task_phid FROM websites WHERE id = $1", website_id
    )
    return row["phorge_task_id"], row["phorge_task_phid"]


def _hit(task_id: int, name: str) -> dict[str, Any]:
    return {"id": task_id, "phid": f"PHID-TASK-{task_id}", "fields": {"name": name}}


#: The header of the card "Real Estate Radar" on the website page.
RADAR_CARD = '<div class="card-header">Real Estate Radar</div>'

#: The text of a linked website that has no review: every link so far.
INCLUDED_BEFORE_REVIEWS = "Included before reviews were recorded."

#: The text of a website that is not linked and not audited.
INCLUDED_ONCE_AUDITED = "This website can be included once it is audited."


#: The title of the earlier reviews in the card.
EARLIER_REVIEWS = '<div class="earlier-reviews-title">Earlier reviews</div>'


def _earlier_reviews(html: str) -> list[str]:
    """The earlier reviews of the card in *html*, in their order: each one its lines
    joined by `` | ``; none when the card has no earlier review."""
    if EARLIER_REVIEWS not in html:
        assert '<div class="earlier-review">' not in html
        return []
    rest = html[html.index(EARLIER_REVIEWS) :]
    return [
        " | ".join(unescape(line) for line in re.findall(r"<p[^>]*>(.*?)</p>", review))
        for review in re.findall(r'<div class="earlier-review">(.*?)</div>', rest, re.S)
    ]


#: The user of a second session, who sees what the user of ``client`` did.
OTHER_USER = {"phid": "PHID-USER-pieter", "name": "Pieter Frenssen"}


def _meanwhile_alert(name: str) -> str:
    """The alert of the card when *name* reviewed the website after the page showed it."""
    return f"{name} reviewed this website in the meantime. Your action was not saved."


def _shown_state(html: str) -> str:
    """The review state that the actions of the card in *html* send."""
    states = set(re.findall(r"""hx-vals='\{"review_state": "([^"]*)"\}'""", html))
    states |= set(re.findall(r'name="review_state" value="([^"]*)"', html))
    (state,) = states
    return state


async def _link(pool_conn: asyncpg.Connection, website_id: int) -> None:
    await pool_conn.execute(
        "UPDATE websites SET phorge_task_id = 1426, phorge_task_phid = 'PHID-TASK-x' WHERE id = $1",
        website_id,
    )


async def _included_on(pool_conn: asyncpg.Connection) -> str:
    """The date of an inclusion now, as the card shows it, e.g. ``22 December 2026``."""
    return _long_date(await pool_conn.fetchval("SELECT now()"))


def test_long_date_is_the_date_in_utc_with_the_month_in_full() -> None:
    assert _long_date(datetime(2026, 12, 22, 9, 5, tzinfo=UTC)) == "22 December 2026"
    late_in_the_azores = datetime(2026, 12, 31, 23, 30, tzinfo=timezone(timedelta(hours=-1)))
    assert _long_date(late_in_the_azores) == "1 January 2027"


async def test_website_page_shows_phorge_button(
    client: httpx.AsyncClient, _seed_bg_website: int, phorge_token: None
) -> None:
    html = (await client.get(f"/website/{_seed_bg_website}")).text
    assert RADAR_CARD in html
    assert f'hx-post="/htmx/website/{_seed_bg_website}/phorge-task"' in html
    assert '<button class="btn btn-primary btn-sm"' in html
    assert "Include in Real Estate Radar" in html
    assert INCLUDED_ONCE_AUDITED not in html


async def test_website_page_shows_the_radar_card_first_in_the_right_column(
    client: httpx.AsyncClient, _seed_bg_website: int, phorge_token: None
) -> None:
    """The card follows the card "Website info", outside its table, and precedes "Cities"."""
    html = (await client.get(f"/website/{_seed_bg_website}")).text
    right_column = html.index('<div class="col-md-4">')
    assert html.index("</table>") < right_column < html.index(RADAR_CARD)
    assert html.index(RADAR_CARD) < html.index('<div class="card-header">Cities</div>')
    assert '<td class="text-muted">Real Estate Radar</td>' not in html


async def test_website_page_shows_phorge_link(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    _seed_bg_website: int,
    phorge_token: None,
) -> None:
    await _link(pool_conn, _seed_bg_website)
    html = (await client.get(f"/website/{_seed_bg_website}")).text
    assert RADAR_CARD in html
    assert f'href="{settings.phorge_url}/T1426"' in html
    assert INCLUDED_BEFORE_REVIEWS in html
    assert "Include in Real Estate Radar" not in html


@pytest.mark.parametrize("audit_status", ["pending", "auditing", "failed"])
async def test_website_page_shows_the_link_of_a_website_that_is_not_audited(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    _seed_bg_website: int,
    phorge_token: None,
    audit_status: str,
) -> None:
    """A linked website that a rebuild made pending, or that failed its audits,
    still shows its inclusion."""
    await _link(pool_conn, _seed_bg_website)
    await pool_conn.execute(
        "UPDATE websites SET audit_status = $2, last_audited_at = NULL WHERE id = $1",
        _seed_bg_website,
        audit_status,
    )
    html = (await client.get(f"/website/{_seed_bg_website}")).text
    assert RADAR_CARD in html
    assert f'href="{settings.phorge_url}/T1426"' in html
    assert INCLUDED_BEFORE_REVIEWS in html
    assert INCLUDED_ONCE_AUDITED not in html


async def test_website_page_says_a_website_not_audited_can_be_included_once_audited(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    _seed_bg_website: int,
    phorge_token: None,
) -> None:
    await pool_conn.execute(
        "UPDATE websites SET audit_status = 'pending', last_audited_at = NULL WHERE id = $1",
        _seed_bg_website,
    )
    html = (await client.get(f"/website/{_seed_bg_website}")).text
    assert RADAR_CARD in html
    assert INCLUDED_ONCE_AUDITED in html
    assert "hx-post=" not in html
    assert "Include in Real Estate Radar" not in html


@pytest.mark.parametrize("audit_status", ["audited", "pending"])
async def test_website_page_hides_phorge_without_token(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    _seed_bg_website: int,
    monkeypatch: pytest.MonkeyPatch,
    audit_status: str,
) -> None:
    """Without a token the card offers "Reject" only: no inclusion, and no sentence
    about it."""
    monkeypatch.setattr(settings, "phorge_api_token", "")
    if audit_status != "audited":
        await pool_conn.execute(
            "UPDATE websites SET audit_status = $2, last_audited_at = NULL WHERE id = $1",
            _seed_bg_website,
            audit_status,
        )
    html = (await client.get(f"/website/{_seed_bg_website}")).text
    assert RADAR_CARD in html
    assert f'hx-get="/htmx/website/{_seed_bg_website}/rejection"' in html
    assert "Include in Real Estate Radar" not in html
    assert f'hx-post="/htmx/website/{_seed_bg_website}/phorge-task"' not in html
    assert INCLUDED_ONCE_AUDITED not in html
    assert '<td class="text-muted">Real Estate Radar</td>' not in html


async def test_website_page_shows_the_link_without_token(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    _seed_bg_website: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "phorge_api_token", "")
    await _link(pool_conn, _seed_bg_website)
    html = (await client.get(f"/website/{_seed_bg_website}")).text
    assert RADAR_CARD in html
    assert f'href="{settings.phorge_url}/T1426"' in html
    assert INCLUDED_BEFORE_REVIEWS in html
    assert "Include in Real Estate Radar" not in html


async def test_phorge_task_one_match_is_stored(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    _seed_bg_website: int,
    phorge_token: None,
    conduit: MagicMock,
) -> None:
    conduit.maniphest_search.return_value = [_hit(1426, "Scrape https://test-bg.example.com")]

    response = await client.post(f"/htmx/website/{_seed_bg_website}/phorge-task")

    assert f'href="{settings.phorge_url}/T1426"' in response.text
    included_on = await _included_on(pool_conn)
    assert f"Included by Ana Ivanova on {included_on}." in response.text
    assert INCLUDED_BEFORE_REVIEWS not in response.text
    conduit.maniphest_search.assert_awaited_once_with(
        {"projects": [settings.phorge_project_phid], "query": "test-bg.example.com"}
    )
    conduit.maniphest_edit.assert_not_awaited()
    assert await _phorge_task(pool_conn, _seed_bg_website) == (1426, "PHID-TASK-1426")


async def test_an_inclusion_shows_its_reviewer_and_date_to_another_user(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    _seed_bg_website: int,
    phorge_token: None,
    conduit: MagicMock,
) -> None:
    """Ana includes the website; Pieter, signed in on his own, sees her name and the date."""
    await client.post(f"/htmx/website/{_seed_bg_website}/phorge-task")

    async with _app_client(signed_in=True, user=OTHER_USER) as other:
        html = (await other.get(f"/website/{_seed_bg_website}")).text

    assert f'href="{settings.phorge_url}/T1500"' in html
    included_on = await _included_on(pool_conn)
    assert f"Included by Ana Ivanova on {included_on}." in html
    assert "Pieter Frenssen" in html  # the top bar of his session
    assert INCLUDED_BEFORE_REVIEWS not in html
    review = await pool_conn.fetchrow(
        "SELECT outcome, reviewer_phid, reviewer_name FROM website_reviews WHERE website_id = $1",
        _seed_bg_website,
    )
    assert tuple(review) == ("included", USER["phid"], USER["name"])


async def test_website_page_shows_the_date_of_the_inclusion_in_utc(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    _seed_bg_website: int,
) -> None:
    """A website waiting for a new audit still shows its inclusion, dated in UTC."""
    await _link(pool_conn, _seed_bg_website)
    await pool_conn.execute(
        "UPDATE websites SET audit_status = 'pending', last_audited_at = NULL WHERE id = $1",
        _seed_bg_website,
    )
    await pool_conn.execute(
        "INSERT INTO website_reviews"
        " (website_id, outcome, reviewer_phid, reviewer_name, reviewed_at)"
        " VALUES ($1, 'included', 'PHID-USER-pieter', 'Pieter Frenssen',"
        " '2026-12-22 23:30-02')",
        _seed_bg_website,
    )

    html = (await client.get(f"/website/{_seed_bg_website}")).text

    assert "Included by Pieter Frenssen on 23 December 2026." in html
    assert INCLUDED_BEFORE_REVIEWS not in html


async def test_website_page_shows_the_inclusion_with_the_highest_id(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    _seed_bg_website: int,
) -> None:
    """A review stored after a wait can have an earlier date: the ``id`` gives the order.
    The other inclusion is an earlier review."""
    await _link(pool_conn, _seed_bg_website)
    await pool_conn.execute(
        "INSERT INTO website_reviews"
        " (website_id, outcome, reviewer_phid, reviewer_name, reviewed_at)"
        " VALUES ($1, 'included', 'PHID-USER-pieter', 'Pieter Frenssen', '2026-12-23 10:00Z'),"
        " ($1, 'included', 'PHID-USER-ana', 'Ana Ivanova', '2026-12-22 10:00Z')",
        _seed_bg_website,
    )

    html = (await client.get(f"/website/{_seed_bg_website}")).text

    assert _earlier_reviews(html) == ["Included by Pieter Frenssen on 23 December 2026."]
    assert html.index("Included by Ana Ivanova on 22 December 2026.") < html.index(EARLIER_REVIEWS)


async def test_phorge_task_already_linked_shows_its_reviewer(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    _seed_bg_website: int,
    phorge_token: None,
    conduit: MagicMock,
) -> None:
    await link_phorge_task(
        pool_conn,
        _seed_bg_website,
        1426,
        "PHID-TASK-1426",
        OTHER_USER["phid"],
        OTHER_USER["name"],
        NO_REVIEW,
    )

    response = await client.post(f"/htmx/website/{_seed_bg_website}/phorge-task")

    assert f'href="{settings.phorge_url}/T1426"' in response.text
    included_on = await _included_on(pool_conn)
    assert f"Included by Pieter Frenssen on {included_on}." in response.text
    assert _meanwhile_alert("Pieter Frenssen") in response.text
    conduit.maniphest_search.assert_not_awaited()


@pytest.mark.parametrize(("stored", "warned"), [(1499, True), (1500, False)])
async def test_phorge_task_of_a_website_included_meanwhile_shows_that_inclusion(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    _seed_bg_website: int,
    phorge_token: None,
    conduit: MagicMock,
    caplog: pytest.LogCaptureFixture,
    stored: int,
    warned: bool,
) -> None:
    """Another reviewer included the website while the task was created: the first
    reviewer stays, and a task other than the one stored is reported as a duplicate."""

    async def create_while_another_reviewer_includes_the_website(*args: Any) -> PhorgeTask:
        await link_phorge_task(
            pool_conn,
            _seed_bg_website,
            stored,
            f"PHID-TASK-{stored}",
            OTHER_USER["phid"],
            OTHER_USER["name"],
            NO_REVIEW,
        )
        return PhorgeTask(1500, "PHID-TASK-new")

    conduit.maniphest_edit.side_effect = create_while_another_reviewer_includes_the_website

    response = await client.post(f"/htmx/website/{_seed_bg_website}/phorge-task")

    assert f'href="{settings.phorge_url}/T{stored}"' in response.text
    included_on = await _included_on(pool_conn)
    assert f"Included by Pieter Frenssen on {included_on}." in response.text
    assert "Ana Ivanova on" not in response.text
    assert _meanwhile_alert("Pieter Frenssen") in response.text
    assert await _phorge_task(pool_conn, _seed_bg_website) == (stored, f"PHID-TASK-{stored}")
    reviewers = await pool_conn.fetch("SELECT reviewer_name FROM website_reviews")
    assert [r["reviewer_name"] for r in reviewers] == ["Pieter Frenssen"]
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    duplicate = [w for w in warnings if "duplicate" in w]
    assert bool(duplicate) == warned
    assert all("T1499" in w and "T1500" in w for w in duplicate)


async def test_phorge_task_on_a_branch_subdomain_finds_the_domain_task(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    _seed_bg_website: int,
    phorge_token: None,
    conduit: MagicMock,
) -> None:
    await pool_conn.execute(
        "UPDATE websites SET url = 'https://madrid68.tecnocasa.es/', url_key = 'tecnocasa.es' "
        "WHERE id = $1",
        _seed_bg_website,
    )
    conduit.maniphest_search.return_value = [_hit(1426, "Scrape tecnocasa.es")]

    response = await client.post(f"/htmx/website/{_seed_bg_website}/phorge-task")

    assert f'href="{settings.phorge_url}/T1426"' in response.text
    conduit.maniphest_search.assert_awaited_once_with(
        {"projects": [settings.phorge_project_phid], "query": "tecnocasa.es"}
    )
    conduit.maniphest_edit.assert_not_awaited()
    assert await _phorge_task(pool_conn, _seed_bg_website) == (1426, "PHID-TASK-1426")


async def test_phorge_task_several_matches_store_and_create_nothing(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    _seed_bg_website: int,
    phorge_token: None,
    conduit: MagicMock,
) -> None:
    conduit.maniphest_search.return_value = [
        _hit(1426, "Scrape test-bg.example.com"),
        _hit(1427, "Scrape https://www.test-bg.example.com/en"),
    ]

    response = await client.post(f"/htmx/website/{_seed_bg_website}/phorge-task")

    assert "Several tasks match:" in response.text
    assert f'href="{settings.phorge_url}/T1426"' in response.text
    assert f'href="{settings.phorge_url}/T1427"' in response.text
    assert INCLUDED_BEFORE_REVIEWS not in response.text
    conduit.maniphest_edit.assert_not_awaited()
    assert await _phorge_task(pool_conn, _seed_bg_website) == (None, None)


async def test_phorge_task_no_match_creates_task(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    _seed_bg_website: int,
    phorge_token: None,
    conduit: MagicMock,
) -> None:
    conduit.maniphest_search.return_value = [_hit(1426, "Scrape other.example.com")]

    response = await client.post(f"/htmx/website/{_seed_bg_website}/phorge-task")

    assert f'href="{settings.phorge_url}/T1500"' in response.text
    conduit.maniphest_edit.assert_awaited_once()
    (transactions,) = conduit.maniphest_edit.await_args.args
    assert [t["type"] for t in transactions] == [
        "title",
        "description",
        "projects.add",
        "custom.repository",
    ]
    assert transactions[0]["value"] == "Scrape Example BG Agency (Sofia, Bulgaria)"
    assert f"/website/{_seed_bg_website}" in transactions[1]["value"]
    assert transactions[2]["value"] == [settings.phorge_project_phid]
    assert transactions[3]["value"] == settings.phorge_repository
    assert await _phorge_task(pool_conn, _seed_bg_website) == (1500, "PHID-TASK-new")


async def test_phorge_task_of_another_repository_is_not_linked(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    _seed_bg_website: int,
    phorge_token: None,
    conduit: MagicMock,
) -> None:
    """A task of agency-audit that names the website as an example, such as T1443,
    is no scraping task: Include creates one."""
    hit = _hit(1443, "Detect the property count from sale and rent pages")
    hit["fields"]["description"] = {"raw": "Example: https://test-bg.example.com/: detected 1."}
    hit["fields"]["custom.repository"] = "code-lab-eu/agency-audit"
    conduit.maniphest_search.return_value = [hit]

    response = await client.post(f"/htmx/website/{_seed_bg_website}/phorge-task")

    assert f'href="{settings.phorge_url}/T1500"' in response.text
    conduit.maniphest_edit.assert_awaited_once()
    assert await _phorge_task(pool_conn, _seed_bg_website) == (1500, "PHID-TASK-new")


async def test_phorge_task_already_linked_makes_no_conduit_call(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    _seed_bg_website: int,
    phorge_token: None,
    conduit: MagicMock,
) -> None:
    await pool_conn.execute(
        "UPDATE websites SET phorge_task_id = 1426, phorge_task_phid = 'PHID-TASK-x' WHERE id = $1",
        _seed_bg_website,
    )

    response = await client.post(f"/htmx/website/{_seed_bg_website}/phorge-task")

    assert f'href="{settings.phorge_url}/T1426"' in response.text
    conduit.maniphest_search.assert_not_awaited()
    conduit.maniphest_edit.assert_not_awaited()


@pytest.mark.parametrize(
    "error",
    [
        ConduitError("maniphest.edit", "ERR-CONDUIT-CORE", "Invalid transaction"),
        httpx.ReadTimeout("timed out"),
    ],
)
async def test_phorge_task_conduit_error_stores_nothing(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    _seed_bg_website: int,
    phorge_token: None,
    conduit: MagicMock,
    error: Exception,
) -> None:
    conduit.maniphest_edit.side_effect = error

    response = await client.post(f"/htmx/website/{_seed_bg_website}/phorge-task")

    assert response.status_code == 200
    assert "text-danger" in response.text
    assert "Include in Real Estate Radar" not in response.text
    assert await _phorge_task(pool_conn, _seed_bg_website) == (None, None)


async def test_phorge_task_of_a_website_rebuilt_meanwhile_is_not_reported_as_linked(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    _seed_bg_website: int,
    phorge_token: None,
    conduit: MagicMock,
) -> None:
    async def create_while_a_rebuild_deletes_the_website(*args: Any) -> PhorgeTask:
        await pool_conn.execute("DELETE FROM websites WHERE id = $1", _seed_bg_website)
        return PhorgeTask(1500, "PHID-TASK-new")

    conduit.maniphest_edit.side_effect = create_while_a_rebuild_deletes_the_website

    response = await client.post(f"/htmx/website/{_seed_bg_website}/phorge-task")

    assert response.status_code == 200
    assert "T1500 exists, but the website was rebuilt meanwhile" in response.text
    assert f'href="{settings.phorge_url}/T1500"' not in response.text


async def test_phorge_task_of_a_website_rejected_meanwhile_does_not_link_it(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    _seed_bg_website: int,
    phorge_token: None,
    conduit: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The request links the website only in the review state it read at its start;
    the card shows the rejection with the alert, and a warning names the task."""

    async def create_while_another_reviewer_rejects_the_website(*args: Any) -> PhorgeTask:
        result = await reject_website(
            pool_conn,
            _seed_bg_website,
            ["fake"],
            None,
            None,
            OTHER_USER["phid"],
            OTHER_USER["name"],
            NO_REVIEW,
        )
        assert result is ReviewResult.STORED
        return PhorgeTask(1500, "PHID-TASK-new")

    conduit.maniphest_edit.side_effect = create_while_another_reviewer_rejects_the_website

    response = await client.post(f"/htmx/website/{_seed_bg_website}/phorge-task")

    assert response.status_code == 200
    assert _meanwhile_alert("Pieter Frenssen") in response.text
    assert "Rejected by Pieter Frenssen on" in response.text
    assert f'href="{settings.phorge_url}/T1500"' not in response.text
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert [w for w in warnings if "T1500" in w] == [
        f"Website {_seed_bg_website} was reviewed meanwhile;"
        " T1500, found or created for it, is not linked"
    ]
    assert await _phorge_task(pool_conn, _seed_bg_website) == (None, None)
    outcomes = await pool_conn.fetch("SELECT outcome FROM website_reviews")
    assert [r["outcome"] for r in outcomes] == ["rejected"]


async def _reject_as_other_user(pool_conn: asyncpg.Connection, website_id: int) -> None:
    result = await reject_website(
        pool_conn,
        website_id,
        ["fake"],
        None,
        None,
        OTHER_USER["phid"],
        OTHER_USER["name"],
        await review_state(pool_conn, website_id),
    )
    assert result is ReviewResult.STORED


async def test_phorge_task_of_a_rejected_website_makes_no_conduit_call(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    _seed_bg_website: int,
    phorge_token: None,
    conduit: MagicMock,
) -> None:
    """A website rejected before the request is refused before Phorge is asked: a
    request without a review state, such as from a page opened before the
    deployment, counts as ``none``."""
    await _reject_as_other_user(pool_conn, _seed_bg_website)

    response = await client.post(f"/htmx/website/{_seed_bg_website}/phorge-task")

    assert response.status_code == 200
    assert _meanwhile_alert("Pieter Frenssen") in response.text
    assert "Rejected by Pieter Frenssen on" in response.text
    assert "Include in Real Estate Radar" not in response.text
    conduit.maniphest_search.assert_not_awaited()
    conduit.maniphest_edit.assert_not_awaited()
    assert await _phorge_task(pool_conn, _seed_bg_website) == (None, None)
    outcomes = await pool_conn.fetch("SELECT outcome FROM website_reviews")
    assert [r["outcome"] for r in outcomes] == ["rejected"]


async def test_phorge_task_of_a_website_whose_rejection_is_withdrawn_links_it(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    _seed_bg_website: int,
    phorge_token: None,
    conduit: MagicMock,
) -> None:
    await _reject_as_other_user(pool_conn, _seed_bg_website)
    result = await withdraw_rejection(
        pool_conn,
        _seed_bg_website,
        OTHER_USER["phid"],
        OTHER_USER["name"],
        await review_state(pool_conn, _seed_bg_website),
    )
    assert result is ReviewResult.STORED
    shown = _shown_state((await client.get(f"/website/{_seed_bg_website}")).text)

    response = await client.post(
        f"/htmx/website/{_seed_bg_website}/phorge-task", data={"review_state": shown}
    )

    assert f'href="{settings.phorge_url}/T1500"' in response.text
    assert "in the meantime" not in response.text
    conduit.maniphest_edit.assert_awaited_once()
    assert await _phorge_task(pool_conn, _seed_bg_website) == (1500, "PHID-TASK-new")


# ──────────────────────────────────────────────────────────────────────
# Rejection: /htmx/website/{id}/rejection and /htmx/website/{id}/radar-card
# ──────────────────────────────────────────────────────────────────────


#: The message of a rejection form without a reason.
NO_REASON = "Choose at least one reason."

#: The message of a rejection form with "Other" without a text.
NO_OTHER_TEXT = "Describe the other reason."

#: The alert of a rejection that was not saved, which the form holds hidden.
NOT_SAVED = "The rejection was not saved. Try again."


async def _reviews(pool_conn: asyncpg.Connection) -> list[tuple[Any, ...]]:
    rows = await pool_conn.fetch(
        "SELECT outcome, reviewer_name, reasons, other_reason, note, score"
        " FROM website_reviews ORDER BY id"
    )
    return [tuple(r) for r in rows]


async def test_website_page_offers_reject_with_include(
    client: httpx.AsyncClient, _seed_bg_website: int, phorge_token: None
) -> None:
    """To review: "Include in Real Estate Radar" and "Reject", both with the state ``none``."""
    html = (await client.get(f"/website/{_seed_bg_website}")).text

    assert "Include in Real Estate Radar" in html
    assert '<button class="btn btn-outline-secondary btn-sm" type="button"' in html
    assert f'hx-get="/htmx/website/{_seed_bg_website}/rejection"' in html
    assert html.count("""hx-vals='{"review_state": "none"}'""") == 2


async def test_website_page_disables_every_action_while_one_runs(
    client: httpx.AsyncClient, _seed_bg_website: int, phorge_token: None
) -> None:
    """While "Include in Real Estate Radar" or "Reject" waits for its answer, the
    fieldset around both is disabled, so that the other one can't start from a card
    whose review state is out of date."""
    html = (await client.get(f"/website/{_seed_bg_website}")).text

    actions = html[html.index('<fieldset class="radar-actions">') : html.index("</fieldset>")]
    assert "Include in Real Estate Radar" in actions
    assert ">\n    Reject\n</button>" in actions
    assert actions.count('hx-disabled-elt="closest fieldset"') == 2
    assert 'hx-disabled-elt="this"' not in html


async def test_website_page_not_audited_offers_reject(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    _seed_bg_website: int,
    phorge_token: None,
) -> None:
    await pool_conn.execute(
        "UPDATE websites SET audit_status = 'pending', last_audited_at = NULL WHERE id = $1",
        _seed_bg_website,
    )
    html = (await client.get(f"/website/{_seed_bg_website}")).text

    assert INCLUDED_ONCE_AUDITED in html
    assert html.index(INCLUDED_ONCE_AUDITED) < html.index(">\n    Reject\n</button>")
    assert "Include in Real Estate Radar" not in html


async def test_several_matching_tasks_offer_reject_below_them(
    client: httpx.AsyncClient,
    _seed_bg_website: int,
    phorge_token: None,
    conduit: MagicMock,
) -> None:
    conduit.maniphest_search.return_value = [
        _hit(1426, "Scrape test-bg.example.com"),
        _hit(1427, "Scrape https://www.test-bg.example.com/en"),
    ]

    html = (await client.post(f"/htmx/website/{_seed_bg_website}/phorge-task")).text

    assert html.index("Several tasks match:") < html.index(">\n    Reject\n</button>")
    assert "Include in Real Estate Radar" not in html


async def test_rejection_form_lists_the_reasons_in_their_groups(
    client: httpx.AsyncClient, _seed_bg_website: int
) -> None:
    """The form is empty, nothing filled in from the audit, and sends back the state
    of the page unchecked."""
    response = await client.get(
        f"/htmx/website/{_seed_bg_website}/rejection", params={"review_state": "17-withdrawn"}
    )

    html = response.text
    assert response.status_code == 200
    assert html.startswith('<div id="phorge-task"')
    assert "Why is this website not suitable?" in html
    positions = [
        html.index(text)
        for text in (
            "The business",
            "Not a real estate agency",
            "Commercial property only",
            "Fake",
            "Its properties",
            "No or too few properties",
            "No map on the property pages",
            "No structured data",
            "The website",
            "Low quality",
            "Blocks automated visits",
            "Website does not work",
            ">Other</label>",
            "Other reason",
            "Note (optional)",
            ">\n    Reject\n",
            ">\n    Cancel\n",
        )
    ]
    assert positions == sorted(positions)
    assert html.count('type="checkbox" name="reasons"') == 10
    assert " checked" not in html
    assert 'name="review_state" value="17-withdrawn"' in html
    assert f'hx-post="/htmx/website/{_seed_bg_website}/rejection"' in html
    assert f'hx-get="/htmx/website/{_seed_bg_website}/radar-card"' in html
    assert NO_REASON not in html
    assert NO_OTHER_TEXT not in html


async def test_rejection_form_disables_reject_and_cancel_while_one_runs(
    client: httpx.AsyncClient, _seed_bg_website: int
) -> None:
    """The save and "Cancel" disable the fieldset around both buttons, so that
    neither can start while the other waits for its answer."""
    html = (await client.get(f"/htmx/website/{_seed_bg_website}/rejection")).text

    assert 'hx-disabled-elt="find fieldset.radar-actions"' in html
    actions = html[html.index('<fieldset class="radar-actions">') : html.index("</fieldset>")]
    assert '<button class="btn btn-primary btn-sm" type="submit">' in actions
    assert ">\n    Cancel\n</button>" in actions
    assert actions.count('hx-disabled-elt="closest fieldset"') == 1
    assert 'hx-disabled-elt="find button"' not in html


async def test_rejection_form_holds_the_alert_of_a_failed_save(
    client: httpx.AsyncClient, _seed_bg_website: int
) -> None:
    """htmx swaps no 4xx or 5xx answer: the form shows its own alert, hidden until
    then, and stops the event, so that the general alert does not repeat it."""
    html = (await client.get(f"/htmx/website/{_seed_bg_website}/rejection")).text

    assert (
        '<div class="alert alert-danger radar-alert rejection-failed" role="alert" hidden>'
        f"{NOT_SAVED}</div>"
    ) in html
    show = (
        '"if (event.detail.elt === this) { event.stopPropagation();'
        " this.querySelector('.rejection-failed').hidden = false; }\""
    )
    assert f"hx-on:htmx:response-error={show}" in html
    assert f"hx-on:htmx:send-error={show}" in html
    assert 'name="review_state" value="none"' in html


@pytest.mark.parametrize("path", ["rejection", "rejection?review_state=5", "radar-card"])
async def test_rejection_routes_of_an_unknown_website_are_404(
    client: httpx.AsyncClient, path: str
) -> None:
    assert (await client.get(f"/htmx/website/999999/{path}")).status_code == 404


async def test_withdrawing_the_rejection_of_an_unknown_website_is_404(
    client: httpx.AsyncClient,
) -> None:
    response = await client.post(
        "/htmx/website/999999/rejection/withdraw", data={"review_state": "5"}
    )
    assert response.status_code == 404


async def test_rejection_routes_refuse_an_invalid_review_state(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection, _seed_bg_website: int
) -> None:
    url = f"/htmx/website/{_seed_bg_website}"
    form = await client.get(f"{url}/rejection", params={"review_state": "x"})
    rejection = await client.post(
        f"{url}/rejection", data={"reasons": "fake", "review_state": "-1"}
    )
    inclusion = await client.post(f"{url}/phorge-task", data={"review_state": "x"})
    unknown = await client.post(f"{url}/rejection", data={"reasons": "ugly"})
    withdrawal = await client.post(f"{url}/rejection/withdraw", data={"review_state": "1-"})

    responses = (form, rejection, inclusion, unknown, withdrawal)
    assert [r.status_code for r in responses] == [400] * 5
    assert await _reviews(pool_conn) == []


async def test_rejection_routes_need_a_session(
    anonymous_client: httpx.AsyncClient, pool_conn: asyncpg.Connection, _seed_bg_website: int
) -> None:
    url = f"/htmx/website/{_seed_bg_website}"
    headers = {"HX-Request": "true"}
    responses = [
        await anonymous_client.get(f"{url}/rejection", headers=headers),
        await anonymous_client.post(f"{url}/rejection", data={"reasons": "fake"}, headers=headers),
        await anonymous_client.get(f"{url}/radar-card", headers=headers),
        await anonymous_client.post(f"{url}/rejection/withdraw", headers=headers),
    ]

    assert [r.status_code for r in responses] == [401] * 4
    assert all("HX-Redirect" in r.headers for r in responses)
    assert await _reviews(pool_conn) == []


async def test_a_rejection_shows_its_reasons_reviewer_date_and_score_to_another_user(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    _seed_bg_website: int,
    phorge_token: None,
) -> None:
    """Ana rejects the website for two reasons; after a new audit with another score,
    Pieter sees both reasons, her name, the date and the score at the review."""
    shown = _shown_state((await client.get(f"/website/{_seed_bg_website}")).text)

    response = await client.post(
        f"/htmx/website/{_seed_bg_website}/rejection",
        data={
            "reasons": ["no_map", "low_quality"],
            "other_reason": "ignored without Other",
            "note": " The property pages show a photo of the street, no map. ",
            "review_state": shown,
        },
    )
    await store_audit_result(pool_conn, _seed_bg_website, {"platform": "wordpress"}, 71)
    async with _app_client(signed_in=True, user=OTHER_USER) as other:
        html = (await other.get(f"/website/{_seed_bg_website}")).text

    rejected_on = await _included_on(pool_conn)
    for page in (response.text, html):
        text = " ".join(page.split())
        assert '<span class="rejected-tag">' in page
        assert f"Rejected by Ana Ivanova on {rejected_on}." in text
        assert (
            '<ul class="rejection-reasons"> <li>No map on the property pages</li>'
            " <li>Low quality</li> </ul>"
        ) in text
        assert "The property pages show a photo of the street, no map." in text
        assert "Score at the review: 42" in text
        assert "Include in Real Estate Radar" not in page
        assert ">\n    Reject\n</button>" not in page
        assert "in the meantime" not in page
    assert "Score at the review: 71" not in html
    assert await _reviews(pool_conn) == [
        (
            "rejected",
            "Ana Ivanova",
            ["no_map", "low_quality"],
            None,
            "The property pages show a photo of the street, no map.",
            42,
        )
    ]


async def test_a_rejection_before_the_first_audit_shows_the_other_reason_by_its_text(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    _seed_bg_website: int,
    phorge_token: None,
) -> None:
    """ "Other" shows its text in place of the word; the state "rejected" does not
    depend on ``audit_status``."""
    await pool_conn.execute(
        "UPDATE websites SET audit_status = 'pending', last_audited_at = NULL WHERE id = $1",
        _seed_bg_website,
    )

    await client.post(
        f"/htmx/website/{_seed_bg_website}/rejection",
        data={"reasons": ["not_working", "other"], "other_reason": " A parked domain "},
    )
    html = (await client.get(f"/website/{_seed_bg_website}")).text

    assert "<li>Website does not work</li>" in html
    assert "<li>A parked domain</li>" in html
    assert "<li>Other</li>" not in html
    assert "Not audited at the review." in html
    assert INCLUDED_ONCE_AUDITED not in html


@pytest.mark.parametrize(
    ("data", "message", "checked"),
    [
        ({"other_reason": "kept", "note": "A builder of homes."}, NO_REASON, []),
        (
            {"reasons": ["fake", "other"], "other_reason": "  ", "note": "A builder of homes."},
            NO_OTHER_TEXT,
            ["fake", "other"],
        ),
    ],
)
async def test_an_incomplete_rejection_form_comes_back_with_its_message_and_values(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    _seed_bg_website: int,
    data: dict[str, Any],
    message: str,
    checked: list[str],
) -> None:
    response = await client.post(
        f"/htmx/website/{_seed_bg_website}/rejection", data={**data, "review_state": "none"}
    )

    html = response.text
    assert response.status_code == 200
    assert html.startswith('<div id="phorge-task"')
    assert message in html
    assert (NO_REASON in html) != (NO_OTHER_TEXT in html)
    assert re.findall(r'name="reasons" value="(\w+)" checked', html) == checked
    assert 'name="note" value="A builder of homes."' in html
    assert f'name="other_reason" value="{data["other_reason"]}"' in html
    assert 'name="review_state" value="none"' in html
    if message == NO_REASON:
        assert html.index(NO_REASON) < html.index(">\n    Reject\n")
    else:
        assert 'class="form-control is-invalid"' in html
        assert html.index('id="rejection-other-reason"') < html.index(NO_OTHER_TEXT)
        assert html.index(NO_OTHER_TEXT) < html.index("Note (optional)")
    assert await _reviews(pool_conn) == []


async def test_cancel_returns_the_card(
    client: httpx.AsyncClient, _seed_bg_website: int, phorge_token: None
) -> None:
    html = (await client.get(f"/htmx/website/{_seed_bg_website}/radar-card")).text

    assert html.startswith('<div id="phorge-task" class="radar-card">')
    assert "Include in Real Estate Radar" in html
    assert ">\n    Reject\n</button>" in html


@pytest.mark.parametrize("action", ["include", "reject"])
async def test_an_action_after_a_colleague_rejected_the_website_stores_nothing(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    _seed_bg_website: int,
    phorge_token: None,
    conduit: MagicMock,
    action: str,
) -> None:
    """Pieter and Ana open the page; Pieter rejects the website; Ana's action with the
    state of her page shows his rejection and the alert, and stores nothing."""
    page = (await client.get(f"/website/{_seed_bg_website}")).text
    async with _app_client(signed_in=True, user=OTHER_USER) as other:
        other_page = (await other.get(f"/website/{_seed_bg_website}")).text
        await other.post(
            f"/htmx/website/{_seed_bg_website}/rejection",
            data={"reasons": ["no_map", "low_quality"], "review_state": _shown_state(other_page)},
        )

    if action == "include":
        response = await client.post(
            f"/htmx/website/{_seed_bg_website}/phorge-task",
            data={"review_state": _shown_state(page)},
        )
    else:
        form = await client.get(
            f"/htmx/website/{_seed_bg_website}/rejection",
            params={"review_state": _shown_state(page)},
        )
        response = await client.post(
            f"/htmx/website/{_seed_bg_website}/rejection",
            data={"reasons": ["fake"], "review_state": _shown_state(form.text)},
        )

    assert response.status_code == 200
    assert _meanwhile_alert("Pieter Frenssen") in response.text
    assert "Rejected by Pieter Frenssen on" in response.text
    assert "<li>No map on the property pages</li>" in response.text
    conduit.maniphest_search.assert_not_awaited()
    conduit.maniphest_edit.assert_not_awaited()
    assert await _phorge_task(pool_conn, _seed_bg_website) == (None, None)
    assert [r[:3] for r in await _reviews(pool_conn)] == [
        ("rejected", "Pieter Frenssen", ["no_map", "low_quality"])
    ]


async def test_the_alert_names_who_withdrew_the_latest_review(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    _seed_bg_website: int,
    phorge_token: None,
) -> None:
    """Ana's page shows Pieter's rejection; Maria withdraws it meanwhile."""
    await _reject_as_other_user(pool_conn, _seed_bg_website)
    shown = await review_state(pool_conn, _seed_bg_website)
    result = await withdraw_rejection(
        pool_conn, _seed_bg_website, "PHID-USER-maria", "Maria Lopez", shown
    )
    assert result is ReviewResult.STORED

    response = await client.post(
        f"/htmx/website/{_seed_bg_website}/rejection",
        data={"reasons": ["fake"], "review_state": str(shown)},
    )

    assert _meanwhile_alert("Maria Lopez") in response.text
    assert "Include in Real Estate Radar" in response.text
    assert len(await _reviews(pool_conn)) == 1


async def test_a_rejection_of_an_included_website_shows_the_inclusion(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    _seed_bg_website: int,
) -> None:
    """A website included before reviews were recorded has the state ``none``: the
    rejection is refused, and the card shows the inclusion without the alert, as
    the inclusion does."""
    await _link(pool_conn, _seed_bg_website)

    response = await client.post(
        f"/htmx/website/{_seed_bg_website}/rejection",
        data={"reasons": ["fake"], "review_state": "none"},
    )

    assert INCLUDED_BEFORE_REVIEWS in response.text
    assert "in the meantime" not in response.text
    assert await _reviews(pool_conn) == []


# ──────────────────────────────────────────────────────────────────────
# Change and withdraw a rejection, and the earlier reviews:
# /htmx/website/{id}/rejection and /htmx/website/{id}/rejection/withdraw
# ──────────────────────────────────────────────────────────────────────


#: The alert of a withdrawal that failed, which the card of a rejection holds hidden.
NOT_WITHDRAWN = "The rejection was not withdrawn. Try again."

#: The note of the rejections of the design.
NOTE = "The property pages show a photo of the street, no map."


async def _reject_on_the_page(
    client: httpx.AsyncClient, website_id: int, **data: Any
) -> httpx.Response:
    """Reject the website as the user of *client*, with the review state of its page."""
    shown = _shown_state((await client.get(f"/website/{website_id}")).text)
    response = await client.post(
        f"/htmx/website/{website_id}/rejection", data={**data, "review_state": shown}
    )
    assert response.status_code == 200
    return response


def _checked(html: str) -> list[str]:
    """The codes of the reasons that the rejection form in *html* has checked."""
    return re.findall(r'name="reasons" value="(\w+)" checked', html)


async def test_a_rejected_website_offers_change_and_withdraw(
    client: httpx.AsyncClient, _seed_bg_website: int, phorge_token: None
) -> None:
    """ "Change" and "Withdraw" send the state of the card, and disable each other while
    one runs; a failed withdrawal shows the alert that the card holds hidden, as the
    form does.  A website without an earlier review shows no earlier reviews."""
    await _reject_on_the_page(client, _seed_bg_website, reasons=["no_map"])

    html = (await client.get(f"/website/{_seed_bg_website}")).text

    shown = _shown_state(html)
    fieldset = '<fieldset class="radar-actions radar-actions-rejected">'
    actions = html[html.index(fieldset) : html.index("</fieldset>")]
    assert '<button class="btn btn-outline-secondary btn-sm" type="button"' in actions
    assert '<button class="btn btn-ghost btn-sm" type="button"' in actions
    assert f'hx-get="/htmx/website/{_seed_bg_website}/rejection"' in actions
    assert f'hx-post="/htmx/website/{_seed_bg_website}/rejection/withdraw"' in actions
    assert actions.count(f"""hx-vals='{{"review_state": "{shown}"}}'""") == 2
    assert actions.count('hx-disabled-elt="closest fieldset"') == 2
    assert (
        '<div class="alert alert-danger radar-alert withdrawal-failed" role="alert" hidden>'
        f"{NOT_WITHDRAWN}</div>"
    ) in html
    show = (
        '"if (event.detail.elt === this) { event.stopPropagation();'
        " this.closest('.radar-card').querySelector('.withdrawal-failed').hidden = false; }\""
    )
    assert f"hx-on:htmx:response-error={show}" in actions
    assert f"hx-on:htmx:send-error={show}" in actions
    positions = [
        html.index(text)
        for text in ("Score at the review:", NOT_WITHDRAWN, ">\n    Change\n", ">\n    Withdraw\n")
    ]
    assert positions == sorted(positions)
    assert ">\n    Reject\n</button>" not in html
    assert _earlier_reviews(html) == []


async def test_a_change_by_another_user_shows_the_new_review_and_the_first_among_the_earlier(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    _seed_bg_website: int,
    phorge_token: None,
) -> None:
    """Ana rejects the website; Pieter's "Change" opens the form with her reasons and
    note, and "Save"; he adds a reason.  The card shows his review, and hers as an
    earlier one."""
    await _reject_on_the_page(client, _seed_bg_website, reasons=["no_map"], note=NOTE)
    async with _app_client(signed_in=True, user=OTHER_USER) as other:
        shown = _shown_state((await other.get(f"/website/{_seed_bg_website}")).text)
        form = (
            await other.get(
                f"/htmx/website/{_seed_bg_website}/rejection", params={"review_state": shown}
            )
        ).text
        response = await other.post(
            f"/htmx/website/{_seed_bg_website}/rejection",
            data={
                "reasons": ["no_map", "low_quality"],
                "note": NOTE,
                "review_state": _shown_state(form),
            },
        )
    html = (await client.get(f"/website/{_seed_bg_website}")).text

    assert form.startswith('<div id="phorge-task"')
    assert _checked(form) == ["no_map"]
    assert f'name="note" value="{NOTE}"' in form
    assert 'name="other_reason" value=""' in form
    assert ">\n    Save\n" in form
    assert ">\n    Reject\n" not in form
    on = await _included_on(pool_conn)
    for page in (response.text, html):
        text = " ".join(page.split())
        assert f"Rejected by Pieter Frenssen on {on}." in text
        assert (
            '<ul class="rejection-reasons"> <li>No map on the property pages</li>'
            " <li>Low quality</li> </ul>"
        ) in text
        assert "in the meantime" not in page
        assert _earlier_reviews(page) == [
            f"Rejected by Ana Ivanova on {on}. | No map on the property pages | {NOTE}"
        ]
        assert page.index("Rejected by Pieter Frenssen") < page.index(EARLIER_REVIEWS)
    assert [r[:3] for r in await _reviews(pool_conn)] == [
        ("rejected", "Ana Ivanova", ["no_map"]),
        ("rejected", "Pieter Frenssen", ["no_map", "low_quality"]),
    ]


async def test_saving_the_form_without_a_change_adds_no_review(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    _seed_bg_website: int,
    phorge_token: None,
) -> None:
    """The form of "Change" holds the other reason by its text; saved as it is, in
    another order and with spaces, it returns the card as it was."""
    await _reject_on_the_page(
        client,
        _seed_bg_website,
        reasons=["fake", "other"],
        other_reason="A builder of homes",
        note=NOTE,
    )
    page = (await client.get(f"/website/{_seed_bg_website}")).text
    form = (
        await client.get(
            f"/htmx/website/{_seed_bg_website}/rejection",
            params={"review_state": _shown_state(page)},
        )
    ).text

    response = await client.post(
        f"/htmx/website/{_seed_bg_website}/rejection",
        data={
            "reasons": ["other", "fake"],
            "other_reason": " A builder of homes ",
            "note": NOTE,
            "review_state": _shown_state(form),
        },
    )

    assert _checked(form) == ["fake", "other"]
    assert 'name="other_reason" value="A builder of homes"' in form
    assert response.status_code == 200
    assert "Rejected by Ana Ivanova on" in response.text
    assert "<li>A builder of homes</li>" in response.text
    assert "in the meantime" not in response.text
    assert _earlier_reviews(response.text) == []
    assert _shown_state(response.text) == _shown_state(page)
    assert len(await _reviews(pool_conn)) == 1


async def test_an_incomplete_change_comes_back_with_save(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection, _seed_bg_website: int
) -> None:
    await _reject_on_the_page(client, _seed_bg_website, reasons=["fake"])
    shown = _shown_state((await client.get(f"/website/{_seed_bg_website}")).text)

    response = await client.post(
        f"/htmx/website/{_seed_bg_website}/rejection", data={"note": "kept", "review_state": shown}
    )

    html = response.text
    assert html.index(NO_REASON) < html.index(">\n    Save\n")
    assert ">\n    Reject\n" not in html
    assert 'name="note" value="kept"' in html
    assert len(await _reviews(pool_conn)) == 1


async def test_a_withdrawn_rejection_is_an_earlier_review_after_the_inclusion(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    _seed_bg_website: int,
    phorge_token: None,
    conduit: MagicMock,
) -> None:
    """Ana rejects the website; Pieter withdraws the rejection at once, and the card is
    "to review" again; Ana includes the website.  The page shows her inclusion,
    and her rejection, with its reasons and who withdrew it, as an earlier review."""
    await _reject_on_the_page(
        client, _seed_bg_website, reasons=["no_map", "low_quality"], note=NOTE
    )
    async with _app_client(signed_in=True, user=OTHER_USER) as other:
        shown = _shown_state((await other.get(f"/website/{_seed_bg_website}")).text)
        withdrawn = await other.post(
            f"/htmx/website/{_seed_bg_website}/rejection/withdraw", data={"review_state": shown}
        )
    page = (await client.get(f"/website/{_seed_bg_website}")).text
    included = await client.post(
        f"/htmx/website/{_seed_bg_website}/phorge-task",
        data={"review_state": _shown_state(page)},
    )
    html = (await client.get(f"/website/{_seed_bg_website}")).text

    on = await _included_on(pool_conn)
    rejection = (
        f"Rejected by Ana Ivanova on {on}. | No map on the property pages, Low quality"
        f" | {NOTE} | Withdrawn by Pieter Frenssen on {on}."
    )
    assert withdrawn.status_code == 200
    assert withdrawn.text.startswith('<div id="phorge-task" class="radar-card">')
    assert "Include in Real Estate Radar" in withdrawn.text
    assert ">\n    Reject\n</button>" in withdrawn.text
    assert '<span class="rejected-tag">' not in withdrawn.text
    assert "in the meantime" not in withdrawn.text
    assert _earlier_reviews(withdrawn.text) == [rejection]
    for card in (included.text, html):
        assert f"Included by Ana Ivanova on {on}." in card
        assert f'href="{settings.phorge_url}/T1500"' in card
        assert _earlier_reviews(card) == [rejection]
    assert [r[:2] for r in await _reviews(pool_conn)] == [
        ("rejected", "Ana Ivanova"),
        ("included", "Ana Ivanova"),
    ]


async def test_withdrawing_the_rejection_of_a_website_not_audited_offers_reject(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    _seed_bg_website: int,
    phorge_token: None,
) -> None:
    await pool_conn.execute(
        "UPDATE websites SET audit_status = 'pending', last_audited_at = NULL WHERE id = $1",
        _seed_bg_website,
    )
    await _reject_on_the_page(client, _seed_bg_website, reasons=["not_working"])
    shown = _shown_state((await client.get(f"/website/{_seed_bg_website}")).text)

    response = await client.post(
        f"/htmx/website/{_seed_bg_website}/rejection/withdraw", data={"review_state": shown}
    )

    assert INCLUDED_ONCE_AUDITED in response.text
    assert ">\n    Reject\n</button>" in response.text
    assert "Include in Real Estate Radar" not in response.text
    assert _earlier_reviews(response.text)[0].endswith(
        f"Website does not work | Withdrawn by Ana Ivanova on {await _included_on(pool_conn)}."
    )


@pytest.mark.parametrize("action", ["change", "save", "withdraw"])
async def test_change_and_withdraw_after_a_colleague_withdrew_the_rejection_store_nothing(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    _seed_bg_website: int,
    phorge_token: None,
    action: str,
) -> None:
    """Ana's page shows Pieter's rejection, and for "save" her form of "Change"; Pieter
    withdraws the rejection meanwhile.  Ana's action shows the card with the alert,
    and stores nothing."""
    await _reject_as_other_user(pool_conn, _seed_bg_website)
    shown = _shown_state((await client.get(f"/website/{_seed_bg_website}")).text)
    form = ""
    if action == "save":
        form = (
            await client.get(
                f"/htmx/website/{_seed_bg_website}/rejection", params={"review_state": shown}
            )
        ).text
        assert _checked(form) == ["fake"]
    async with _app_client(signed_in=True, user=OTHER_USER) as other:
        await other.post(
            f"/htmx/website/{_seed_bg_website}/rejection/withdraw", data={"review_state": shown}
        )

    if action == "change":
        response = await client.get(
            f"/htmx/website/{_seed_bg_website}/rejection", params={"review_state": shown}
        )
    elif action == "save":
        response = await client.post(
            f"/htmx/website/{_seed_bg_website}/rejection",
            data={"reasons": ["fake", "no_map"], "review_state": _shown_state(form)},
        )
    else:
        response = await client.post(
            f"/htmx/website/{_seed_bg_website}/rejection/withdraw", data={"review_state": shown}
        )

    on = await _included_on(pool_conn)
    assert response.status_code == 200
    assert response.text.startswith('<div id="phorge-task"')
    assert _meanwhile_alert("Pieter Frenssen") in response.text
    assert "Why is this website not suitable?" not in response.text
    assert "Include in Real Estate Radar" in response.text
    assert _earlier_reviews(response.text) == [
        f"Rejected by Pieter Frenssen on {on}. | Fake | Withdrawn by Pieter Frenssen on {on}."
    ]
    rows = await pool_conn.fetch(
        "SELECT reviewer_name, reasons, withdrawn_by_name FROM website_reviews"
    )
    assert [tuple(r) for r in rows] == [("Pieter Frenssen", ["fake"], "Pieter Frenssen")]


# ──────────────────────────────────────────────────────────────────────
# Website identity overrides
# ──────────────────────────────────────────────────────────────────────


async def test_identity_page_lists_the_overrides(client: httpx.AsyncClient) -> None:
    response = await client.get("/identity")

    assert response.status_code == 200
    assert 'href="/identity"' in response.text
    for heading in ("Excluded domains", "Split by subdomain", "Split by country"):
        assert heading in response.text
    for domain in ("idealista.com", "webnode.es", "engelvoelkers.com"):
        assert f"<span>{domain}</span>" in response.text


async def test_adding_a_split_by_country_domain_on_the_dashboard_splits_its_websites(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection, sofia_city_id: int
) -> None:
    madrid = await insert_city(pool_conn, "madrid", 3000000, country="ES", label="Madrid")
    for source_id, city_id in [("s-bg", sofia_city_id), ("s-es", madrid)]:
        await record_place(
            pool_conn,
            Place("overture", source_id, "https://www.sothebysrealty.com/", city_id=city_id),
        )

    response = await client.post(
        "/htmx/identity/add", data={"rule": "split_by_country", "domain": "sothebysrealty.com"}
    )

    assert response.status_code == 200
    assert "Added sothebysrealty.com to split_by_country" in response.text
    assert "2 created" in response.text
    assert "<span>sothebysrealty.com</span>" in response.text
    keys = await pool_conn.fetch("SELECT url_key FROM websites ORDER BY url_key")
    assert [k["url_key"] for k in keys] == ["sothebysrealty.com|BG", "sothebysrealty.com|ES"]


async def test_an_internationalized_override_domain_is_stored_in_ascii_and_shown_in_unicode(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection, sofia_city_id: int
) -> None:
    await record_place(
        pool_conn, Place("overture", "s-bg", "https://www.bücher.de/", city_id=sofia_city_id)
    )

    response = await client.post(
        "/htmx/identity/add", data={"rule": "split_by_country", "domain": "https://bücher.de/x"}
    )

    assert "Added bücher.de to split_by_country" in response.text
    assert "<span>bücher.de</span>" in response.text
    assert 'hx-confirm="Remove bücher.de from Split by country?' in response.text
    assert '"domain": "xn--bcher-kva.de"' in response.text
    assert (
        await pool_conn.fetchval(
            "SELECT domain FROM website_identity_overrides WHERE rule = 'split_by_country'"
            " AND domain LIKE 'xn--%'"
        )
        == "xn--bcher-kva.de"
    )
    assert await pool_conn.fetchval("SELECT url_key FROM websites") == "xn--bcher-kva.de|BG"

    response = await client.post(
        "/htmx/identity/add", data={"rule": "excluded_domains", "domain": "xn--bcher-kva.de"}
    )

    assert "bücher.de is already listed in split_by_country" in response.text

    response = await client.post(
        "/htmx/identity/remove", data={"rule": "split_by_country", "domain": "xn--bcher-kva.de"}
    )

    assert "Removed bücher.de from split_by_country" in response.text
    assert "<span>bücher.de</span>" not in response.text
    assert await pool_conn.fetchval("SELECT url_key FROM websites") == "xn--bcher-kva.de"


async def test_removing_an_override_on_the_dashboard(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection
) -> None:
    response = await client.post(
        "/htmx/identity/remove", data={"rule": "excluded_domains", "domain": "linktr.ee"}
    )

    assert response.status_code == 200
    assert "Removed linktr.ee from excluded_domains" in response.text
    assert "Its places return with the next discovery." in response.text
    assert "<span>linktr.ee</span>" not in response.text
    assert not await pool_conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM website_identity_overrides WHERE domain = 'linktr.ee')"
    )


async def test_adding_a_domain_listed_in_another_rule_is_refused(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/htmx/identity/add", data={"rule": "split_by_country", "domain": "webnode.es"}
    )

    assert response.status_code == 200
    assert "alert-danger" in response.text
    assert "webnode.es is already listed in split_by_subdomain" in response.text


async def test_the_forms_ask_for_confirmation(client: httpx.AsyncClient) -> None:
    response = await client.get("/identity")

    assert 'hx-confirm="Add this domain? The websites are rebuilt;' in response.text
    assert (
        'hx-confirm="Remove linktr.ee from Excluded domains?'
        ' Its places return with the next discovery."' in response.text
    )
    assert 'hx-confirm="Remove webnode.es from Split by subdomain? The websites are rebuilt."' in (
        response.text
    )


async def test_excluding_the_domain_of_a_phorge_task_website_is_refused(
    client: httpx.AsyncClient, pool_conn: asyncpg.Connection, sofia_city_id: int
) -> None:
    """The exclusion would delete the places that keep the website in its lists."""
    await record_place(
        pool_conn,
        Place(
            "overture",
            "portal",
            "https://www.portal-test.es/x",
            "Portal Test",
            city_id=sofia_city_id,
        ),
    )
    await pool_conn.execute("UPDATE websites SET phorge_task_id = 7")

    response = await client.post(
        "/htmx/identity/add", data={"rule": "excluded_domains", "domain": "portal-test.es"}
    )

    assert response.status_code == 200
    text = " ".join(response.text.split())
    website_id = await pool_conn.fetchval("SELECT id FROM websites")
    assert (
        "portal-test.es cannot be excluded: the agency of its website"
        f' <a href="/website/{website_id}" class="alert-link">Portal Test</a>'
        " is in Real Estate Radar."
        " Excluding the domain would remove that website from the lists of its cities."
    ) in text
    assert "Added portal-test.es" not in text
    assert "<span>portal-test.es</span>" not in text
    assert await pool_conn.fetchval("SELECT count(*) FROM places") == 1
    assert await pool_conn.fetchval("SELECT phorge_task_id FROM websites") == 7


@pytest.mark.parametrize(
    ("path", "data", "notice"),
    [
        (
            "/htmx/identity/add",
            {"rule": "split_by_subdomain", "domain": "https://www.webnode.es/"},
            "webnode.es is already listed in split_by_subdomain: nothing changed.",
        ),
        (
            "/htmx/identity/remove",
            {"rule": "split_by_country", "domain": "unlisted-test.es"},
            "unlisted-test.es is not listed in split_by_country: nothing changed.",
        ),
    ],
)
async def test_an_override_change_that_changes_nothing_says_so(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    path: str,
    data: dict[str, str],
    notice: str,
) -> None:
    before = await pool_conn.fetch("SELECT rule, domain FROM website_identity_overrides")

    response = await client.post(path, data=data)

    assert response.status_code == 200
    assert notice in response.text
    assert "alert-success" not in response.text
    assert await pool_conn.fetch("SELECT rule, domain FROM website_identity_overrides") == before


@pytest.mark.parametrize(
    ("path", "data", "error"),
    [
        ("/htmx/identity/add", {"rule": "excluded_domains", "domain": " "}, "not a domain"),
        (
            "/htmx/identity/add",
            {"rule": "split_by_subdomain", "domain": "wixsite.com"},
            "not a registrable domain",
        ),
        ("/htmx/identity/add", {"rule": "split_by_city", "domain": "x.es"}, "unknown identity"),
        ("/htmx/identity/remove", {"rule": "split_by_city", "domain": "x.es"}, "unknown identity"),
    ],
)
async def test_an_invalid_override_change_shows_an_error(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    path: str,
    data: dict[str, str],
    error: str,
) -> None:
    before = await pool_conn.fetchval("SELECT count(*) FROM website_identity_overrides")

    response = await client.post(path, data=data)

    assert response.status_code == 200
    assert "alert-danger" in response.text
    assert error in response.text
    assert await pool_conn.fetchval("SELECT count(*) FROM website_identity_overrides") == before


# ──────────────────────────────────────────────────────────────────────
# The dashboard speaks of agencies in Real Estate Radar, never of the
# mechanism that brings their listings there (Phorge tasks, scrapers)
# ──────────────────────────────────────────────────────────────────────


class _ReadableText(HTMLParser):
    """The text that a reader of a page sees outside its links: the text of the
    elements and of the attributes that a browser shows, such as ``title`` and
    the question of ``hx-confirm``.  Scripts, styles and links are left out."""

    SHOWN_ATTRIBUTES = frozenset({"title", "alt", "placeholder", "aria-label", "hx-confirm"})
    HIDDEN_ELEMENTS = frozenset({"a", "script", "style"})

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._hidden = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.HIDDEN_ELEMENTS:
            self._hidden += 1
        if not self._hidden:
            self.parts += [v for k, v in attrs if k in self.SHOWN_ATTRIBUTES and v]

    def handle_endtag(self, tag: str) -> None:
        if tag in self.HIDDEN_ELEMENTS and self._hidden:
            self._hidden -= 1

    def handle_data(self, data: str) -> None:
        if not self._hidden:
            self.parts.append(data)


def _mechanism_words(html: str) -> list[str]:
    """The words of *html* that name Phorge or scraping, outside links and the
    "Anti-Scraping Detected" audit check, which describes the agency's website."""
    parser = _ReadableText()
    parser.feed(html)
    parser.close()
    text = " ".join(" ".join(parser.parts).split()).replace("Anti-Scraping Detected", "")
    return re.findall(r"\S*(?:phorge|scrap)\S*", text, flags=re.IGNORECASE)


def test_mechanism_words_are_found_outside_links_only() -> None:
    assert _mechanism_words('<p title="Phorge task">x</p><td>Anti-Scraping Detected</td>') == [
        "Phorge"
    ]
    assert _mechanism_words("<p>a scraper</p>") == ["scraper"]
    assert _mechanism_words('<a href="https://phorge.example/T1">Phorge T1</a>') == []
    assert _mechanism_words('<span id="phorge-task" hx-post="/x/phorge-task">T1</span>') == []


async def test_no_dashboard_page_names_phorge_or_scrapers(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    _seed_bg_website: int,
    phorge_token: None,
) -> None:
    """Every page, with each state of a website's review: not included (the
    buttons), included (the link to its task), included but found by no source,
    and rejected."""
    await pool_conn.execute(
        "UPDATE websites SET audit_data = $2 WHERE id = $1",
        _seed_bg_website,
        json.dumps({"score": 42, "has_anti_scraping": True}),
    )
    included = await pool_conn.fetchval(
        "INSERT INTO websites (url, url_key, label, score, audit_data, audit_status,"
        " last_audited_at, phorge_task_id, phorge_task_phid)"
        " VALUES ('https://gone-test.example.com/', 'gone-test.example.com', 'Gone', 60,"
        " '{\"score\": 60}', 'audited', now(), 1426, 'PHID-TASK-x')"
        " RETURNING id"
    )
    rejected = await pool_conn.fetchval(
        "INSERT INTO websites (url, url_key, label)"
        " VALUES ('https://rejected-test.example.com/', 'rejected-test.example.com', 'Rejected')"
        " RETURNING id"
    )
    await _reject_as_other_user(pool_conn, rejected)

    pages = {
        path: (await client.get(path)).text
        for path in (
            "/",
            "/countries",
            "/countries/bulgaria",
            "/countries/bulgaria/sofia",
            f"/website/{_seed_bg_website}",
            f"/website/{included}",
            f"/website/{rejected}",
            "/identity",
        )
    }

    assert "Include in Real Estate Radar" in pages[f"/website/{_seed_bg_website}"]
    assert "Anti-Scraping Detected" in pages[f"/website/{_seed_bg_website}"]
    assert f'href="{settings.phorge_url}/T1426"' in pages[f"/website/{included}"]
    assert "its agency is in Real Estate Radar" in pages[f"/website/{included}"]
    assert "Rejected by Pieter Frenssen on" in pages[f"/website/{rejected}"]
    assert {path: _mechanism_words(html) for path, html in pages.items()} == dict.fromkeys(
        pages, []
    )


async def test_no_dashboard_fragment_names_phorge_or_scrapers(
    client: httpx.AsyncClient,
    pool_conn: asyncpg.Connection,
    sofia_city_id: int,
    phorge_token: None,
    conduit: MagicMock,
) -> None:
    """The fragments that the pages swap in: several matching tasks, the rejection
    form, an exclusion refused for a website in Real Estate Radar, and the summary
    of a rebuild."""
    await record_place(
        pool_conn,
        Place("overture", "p", "https://www.portal-test.es/x", "Portal", city_id=sofia_city_id),
    )
    website_id = await pool_conn.fetchval("SELECT id FROM websites")
    await pool_conn.execute("UPDATE websites SET audit_status = 'audited', last_audited_at = now()")
    conduit.maniphest_search.return_value = [
        _hit(1426, "Scrape portal-test.es"),
        _hit(1427, "Scrape www.portal-test.es"),
    ]

    several = (await client.post(f"/htmx/website/{website_id}/phorge-task")).text
    form = (await client.get(f"/htmx/website/{website_id}/rejection")).text
    await pool_conn.execute("UPDATE websites SET phorge_task_id = 7")
    refused = (
        await client.post(
            "/htmx/identity/add", data={"rule": "excluded_domains", "domain": "portal-test.es"}
        )
    ).text
    rebuilt = (
        await client.post(
            "/htmx/identity/add", data={"rule": "split_by_country", "domain": "portal-test.es"}
        )
    ).text

    assert "Several tasks match:" in several
    assert "Why is this website not suitable?" in form
    assert "is in Real Estate Radar" in refused
    assert "Websites rebuilt:" in rebuilt
    fragments = (several, form, refused, rebuilt)
    assert [_mechanism_words(html) for html in fragments] == [[], [], [], []]


# ──────────────────────────────────────────────────────────────────────
# MCP server at /mcp
# ──────────────────────────────────────────────────────────────────────


async def test_mcp_endpoint_serves_the_read_only_tools(pool_conn: asyncpg.Connection) -> None:
    """A FastMCP client lists the tools at /mcp and calls each of them.

    ``httpx.ASGITransport`` sends no lifespan events, so the test runs the
    lifespan of the app, which starts the session manager of the MCP server.
    The client follows redirects and reads server-sent events as well, so the
    test checks each response: a JSON answer to ``POST /mcp``, with no redirect
    and no session. The client has no session of the dashboard either: the
    reverse proxy protects ``/mcp``.
    """
    await pool_conn.execute(
        """
        INSERT INTO websites (url, url_key, label, score, audit_status, last_audited_at)
        VALUES ('https://test-mcp-example.com/', 'test-mcp-example.com', 'MCP Agency', 60,
                'audited', now())
        """
    )
    await pool_conn.execute(
        """
        INSERT INTO audit_log (run_type, started_at, finished_at, duration_seconds, summary)
        VALUES ('tick', '2026-12-18T03:29:40Z', '2026-12-18T03:30:00Z', 20,
                '{"audited": 9, "failed": 1, "source": null}'::jsonb)
        """
    )

    responses: list[tuple[str, str, int, str, str | None]] = []

    async def record(response: httpx.Response) -> None:
        responses.append(
            (
                response.request.method,
                response.request.url.path,
                response.status_code,
                response.headers.get("content-type", ""),
                response.headers.get("mcp-session-id"),
            )
        )

    def http_client(**kwargs: Any) -> httpx.AsyncClient:
        """The client of the transport, with its arguments, on the app."""
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            event_hooks={"response": [record]},
            **kwargs,
        )

    transport = StreamableHttpTransport("http://testserver/mcp", httpx_client_factory=http_client)
    async with app.router.lifespan_context(app), fastmcp.Client(transport) as mcp_client:
        tools = await mcp_client.list_tools()
        result = await mcp_client.call_tool("get_stats")
        progress = await mcp_client.call_tool("get_country_progress")
        tick_runs = await mcp_client.call_tool("get_tick_runs", {"limit": 5})

    assert responses
    for method, path, status, content_type, session_id in responses:
        assert (method, path, content_type, session_id) == (
            "POST",
            "/mcp",
            "application/json",
            None,
        )
        assert status in (200, 202)
    assert {tool.name for tool in tools} == {
        "get_country_progress",
        "get_platform_counts",
        "get_stats",
        "get_tick_runs",
    }
    assert result.data == {
        "websites_discovered": 1,
        "websites_audited": 1,
        "websites_pending": 0,
        "average_score": 60.0,
    }
    # The rows of the active countries arrive as JSON.
    assert [country["iso"] for country in progress.structured_content["result"]] == [
        "ES",
        "BE",
        "BG",
        "RS",
    ]
    [tick_run] = tick_runs.data
    assert (tick_run["started_at"], tick_run["audit_seconds_per_website"]) == (
        "2026-12-18T03:29:40+00:00",
        2.0,
    )

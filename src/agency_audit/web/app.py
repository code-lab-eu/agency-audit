"""FastAPI + HTMX web dashboard for agency-audit."""

from __future__ import annotations

import hashlib
import logging
import math
import os
import secrets
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlencode

import asyncpg
import httpx
from fastapi import BackgroundTasks, FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from markupsafe import Markup
from starlette.datastructures import QueryParams
from starlette.middleware.sessions import SessionMiddleware
from starlette.types import Scope

from agency_audit import phorge
from agency_audit.audit.platform_detection import PLATFORM_RULES, platform_label
from agency_audit.config import settings
from agency_audit.countries import country_list, refreshes
from agency_audit.db import close_pool, get_pool
from agency_audit.loop.audits import audit_and_store_website
from agency_audit.mcp_server import mcp
from agency_audit.places import (
    RebuildResult,
    ScraperPlannedError,
    add_identity_override,
    link_phorge_task,
    remove_identity_override,
)
from agency_audit.reviews import (
    NO_REVIEW,
    OTHER,
    REASON_CODES,
    REASON_GROUPS,
    LatestReview,
    ReviewResult,
    ReviewState,
    reason_labels,
    reject_website,
    website_reviews,
    withdraw_rejection,
)
from agency_audit.urls import OVERRIDE_RULES, display_domain
from agency_audit.web import auth
from agency_audit.web.templating import templates

logger = logging.getLogger(__name__)

# --- App setup -----------------------------------------------------------------

# The MCP server, stateless with JSON responses: no session state and no
# server-sent events through the reverse proxy. A Route whose endpoint is an ASGI
# app passes every method and the path unchanged, so /mcp needs no redirect to /mcp/.
mcp_app = mcp.http_app(path="/mcp", stateless_http=True, json_response=True)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Run the session manager of the MCP server, and close the pool at shutdown.

    The first request that needs the pool opens it, on the event loop of the
    server. asyncpg closes a pool only on the loop that opened it, so it is closed
    here, before that loop ends.
    """
    try:
        async with mcp_app.lifespan(app):
            yield
    finally:
        await close_pool()


app = FastAPI(
    title="Agency Audit Dashboard",
    docs_url="/api/docs",
    redoc_url=None,
    lifespan=lifespan,
)
app.add_route("/mcp", mcp_app, include_in_schema=False)
# The sign-in with Phorge and the sign-out (web/auth.py), and their session cookie:
# signed, HttpOnly, SameSite=Lax, for 14 days. Without a session_secret a random key
# signs it, so that the sessions end at a restart instead of being signed with "".
# Every page but the public ones needs a session (auth.RequireSignIn); it is added
# first, so that it runs inside SessionMiddleware, which puts the session in the scope.
app.include_router(auth.router)
app.add_middleware(auth.RequireSignIn)
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.session_secret or secrets.token_urlsafe(32),
    https_only=settings.base_url.startswith("https://"),
)


STATIC_DIR = Path(__file__).parent / "static"


def _content_hash(path: Path) -> str:
    """The hash of a static file in its URL. It is computed on every use, so that an edit
    of the file changes its URL without a restart."""
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


def _static_url(name: str) -> str:
    """The URL of the static file *name*, which changes with its content."""
    return f"/static/{name}?v={_content_hash(STATIC_DIR / name)}"


class VersionedStaticFiles(StaticFiles):
    """Static files that a browser reuses for a year without a request, under the URL of
    ``_static_url``: a changed file has another URL.

    Under any other URL, such as one with the hash of a previous version, the browser
    asks the server before it reuses its copy.
    """

    def file_response(
        self,
        full_path: str | os.PathLike[str],
        stat_result: os.stat_result,
        scope: Scope,
        status_code: int = 200,
    ) -> Response:
        response = super().file_response(full_path, stat_result, scope, status_code)
        current = QueryParams(scope["query_string"]).get("v") == _content_hash(Path(full_path))
        response.headers["Cache-Control"] = (
            "public, max-age=31536000, immutable" if current else "no-cache"
        )
        return response


# The stylesheet of the dashboard; the libraries and the font come from CDNs.
app.mount("/static", VersionedStaticFiles(directory=STATIC_DIR), name="static")
templates.env.globals["static_url"] = _static_url


# --- Template helpers ----------------------------------------------------------


# The markers of the design (docs/design/components.png); dashboard.css styles them.


def _rounded(score: float | Decimal) -> int:
    """The score as the badge shows it: a whole number, with a half rounded up, as
    PostgreSQL's ``round`` does. Python's ``round`` rounds a half to the even number,
    so 48.50 would show as 48 and 49.50 as 50."""
    return int(Decimal(str(score)).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _score_level(score: float | Decimal, last_audited_at: datetime | bool | None) -> str:
    """The level of a score: ``High`` from 50, ``Mid`` from 20, ``Low`` below 20, and
    ``None`` without an audit (*last_audited_at* None or False), whatever the score:
    ``websites.score`` is 0 until the first audit. The score is rounded first, as the
    badge shows it."""
    if not last_audited_at:
        return "None"
    rounded = _rounded(score)
    if rounded >= 50:
        return "High"
    if rounded >= 20:
        return "Mid"
    return "Low"


def _score_badge(score: float | Decimal, last_audited_at: datetime | bool | None) -> Markup:
    """The score badge: the score, rounded, in the colours of its level, or a dash
    without an audit. *last_audited_at* is the time of the audit of a website; an
    average passes whether any of its websites has an audit."""
    level = _score_level(score, last_audited_at)
    if level == "None":
        return Markup('<span class="score-badge score-none" title="Not audited yet">—</span>')
    return Markup('<span class="score-badge score-{}" title="{} score">{}</span>').format(
        level.lower(), level, _rounded(score)
    )


templates.env.filters["score_badge"] = _score_badge


def _audit_status(status: str) -> Markup:
    """The audit status of a website: a dot in the colour of the status, and its name."""
    css = status if status in ("pending", "auditing", "audited", "failed") else "pending"
    return Markup(
        '<span class="audit-status audit-status-{}">'
        '<span class="audit-status-dot" aria-hidden="true"></span>{}</span>'
    ).format(css, status.replace("_", " ").capitalize())


templates.env.filters["audit_status"] = _audit_status


def _platform_tag(platform: str, supported: bool | None) -> Markup:
    """The tag of the platform with this id: its label, in the accent colours when
    supported, grey when not."""
    support = "supported" if supported else "unsupported"
    return Markup('<span class="platform-tag platform-tag-{}" title="{}">{}</span>').format(
        support, "Supported" if supported else "Not supported", platform_label(platform)
    )


# A check mark, 9 by 7 px, as in the design.
_CHECK_MARK = Markup(
    '<svg width="9" height="7" viewBox="0 0 9 7" aria-hidden="true">'
    '<path d="M1 3.5 3.5 6 8 1" fill="none" stroke="currentColor" stroke-width="1.75"'
    ' stroke-linecap="round" stroke-linejoin="round"/></svg>'
)


def _radar_tag(task_id: int) -> Markup:
    """The In Real Estate Radar tag of a website with this Phorge task: a check mark and
    the task number, linked to the task."""
    return Markup(
        '<a class="radar-tag" href="{}" target="_blank" rel="noopener"'
        ' title="In Real Estate Radar: T{}">{}T{}</a>'
    ).format(phorge.task_url(task_id), task_id, _CHECK_MARK, task_id)


# A cross, 8 by 8 px, as in the design.
_CROSS = Markup(
    '<svg width="8" height="8" viewBox="0 0 8 8" aria-hidden="true">'
    '<path d="M0 0 8 8M8 0 0 8" fill="none" stroke="currentColor" stroke-width="1.5"/></svg>'
)


def _rejected_tag() -> Markup:
    """The Rejected tag of a rejected website: a cross and the word, grey, because red
    is for errors and low scores."""
    return Markup('<span class="rejected-tag">{}Rejected</span>').format(_CROSS)


templates.env.globals["platform_tag"] = _platform_tag
templates.env.globals["radar_tag"] = _radar_tag
templates.env.globals["rejected_tag"] = _rejected_tag


def _population(population: int | None) -> str:
    """A city population with thousands separators; a dash when Overture has none."""
    return "—" if population is None else f"{population:,}"


templates.env.filters["population"] = _population


def _percent(part: int, whole: int) -> str:
    """*part* as a whole percentage of *whole*, with a half rounded up, e.g. ``13 %``;
    a dash when *whole* is 0."""
    return f"{_rounded(100 * Decimal(part) / whole)} %" if whole else "—"


def _day_month(moment: datetime) -> str:
    """The day and month of *moment*, e.g. ``21 Dec``."""
    return f"{moment.day} {moment:%b}"


templates.env.filters["day_month"] = _day_month


def _date_time(moment: datetime) -> str:
    """The date and time of *moment* in UTC, like the other dates of the dashboard,
    e.g. ``24 Dec 2026, 09:01``."""
    utc = moment.astimezone(UTC)
    return f"{utc.day} {utc:%b %Y, %H:%M}"


templates.env.filters["date_time"] = _date_time


def _long_date(moment: datetime) -> str:
    """The date of *moment* in UTC, like the other dates of the dashboard, with the
    month in full, e.g. ``22 December 2026``."""
    utc = moment.astimezone(UTC)
    return f"{utc.day} {utc:%B %Y}"


templates.env.filters["long_date"] = _long_date
templates.env.globals["percent"] = _percent


def _count(number: int) -> str:
    """A count as the design writes it: thousands separated by a no-break space, e.g.
    ``1 208``."""
    return f"{number:,}".replace(",", "\u00a0")


templates.env.filters["count"] = _count

#: An override domain, stored in ASCII form, as the dashboard shows it: an
#: internationalized domain name in Unicode, e.g. ``bücher.de``.
templates.env.filters["domain"] = display_domain

#: The units of a relative date, longest first: the name and the length in seconds.
_DATE_UNITS = (
    ("year", 365 * 86400),
    ("month", 30 * 86400),
    ("week", 7 * 86400),
    ("day", 86400),
    ("hour", 3600),
    ("minute", 60),
)


def _relative_date(when: datetime, now: datetime | None = None) -> str:
    """How long before *now* (the current time by default) *when* is, in its longest
    whole unit, e.g. ``2 days ago`` or ``1 week ago``; ``just now`` under a minute,
    and for a time after *now*."""
    seconds = ((now or datetime.now(UTC)) - when).total_seconds()
    for unit, length in _DATE_UNITS:
        if seconds >= length:
            number = int(seconds // length)
            return f"{number} {unit}{'s' if number != 1 else ''} ago"
    return "just now"


def _audit_date(when: datetime | None) -> Markup:
    """The date of an audit as a Websites table shows it: the relative date, with the
    date and time in UTC in its ``title``; a dash without an audit."""
    if when is None:
        return Markup('<span class="text-muted" title="Not audited yet">—</span>')
    return Markup('<time datetime="{}" title="{}">{}</time>').format(
        when.isoformat(), when.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC"), _relative_date(when)
    )


templates.env.filters["audit_date"] = _audit_date

#: The discovery sources as the dashboard names them, by ``places.source``.
SOURCE_NAMES = {"overture": "Overture Maps", "osm": "OpenStreetMap"}


def _source_name(source: str) -> str:
    """The name of a discovery source for a reader, e.g. ``Overture Maps`` for ``overture``."""
    return SOURCE_NAMES.get(source, source)


templates.env.filters["source_name"] = _source_name
templates.env.globals["phorge_task_url"] = phorge.task_url
templates.env.globals["platform_label"] = platform_label


# --- Query helpers -------------------------------------------------------------


async def _overview_stats(
    pool: asyncpg.Pool, active: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """The figures of the Overview and of ``/api/stats``.

    The active countries (``countries``), their cities (``cities_total``) and the
    cities covered (``cities_covered``) are the sums of *active*, the
    :func:`~agency_audit.countries.country_list` of the active countries, read when
    not given. The websites of every country count: ``websites_total``, those
    ``audited``, ``failed`` and ``pending``, those waiting for their audit
    (``websites_waiting``: ``pending`` and ``auditing``, so that audited, failed and
    waiting add up to the total), those in Real Estate Radar (``websites_in_radar``:
    with a Phorge task), the average score of the audited ones (``avg_score``) and
    their count per score bucket (``score_distribution``).
    """
    if active is None:
        active = await country_list(pool, active_only=True)
    async with pool.acquire() as conn:
        websites = await conn.fetchrow(
            """
            SELECT COUNT(*) AS total,
                   COUNT(*) FILTER (WHERE audit_status = 'audited') AS audited,
                   COUNT(*) FILTER (WHERE audit_status = 'failed') AS failed,
                   COUNT(*) FILTER (WHERE audit_status = 'pending') AS pending,
                   COUNT(*) FILTER (WHERE audit_status IN ('pending', 'auditing'))
                       AS waiting,
                   COUNT(*) FILTER (WHERE phorge_task_id IS NOT NULL) AS in_radar,
                   COALESCE(AVG(score) FILTER (WHERE audit_status = 'audited'), 0)
                       ::numeric(10,2) AS avg_score
            FROM websites
            """
        )
        dist = await conn.fetch(
            """
            SELECT
                CASE
                    WHEN score >= 50 THEN '50+'
                    WHEN score >= 20 THEN '20-49'
                    WHEN score >= 0  THEN '0-19'
                    ELSE 'negative'
                END AS bucket,
                COUNT(*) AS cnt
            FROM websites
            WHERE audit_status = 'audited'
            GROUP BY bucket
            ORDER BY bucket
            """
        )

    return {
        "countries": len(active),
        "cities_total": sum(c["cities"] for c in active),
        "cities_covered": sum(c["cities_covered"] for c in active),
        "websites_total": websites["total"],
        "websites_audited": websites["audited"],
        "websites_failed": websites["failed"],
        "websites_pending": websites["pending"],
        "websites_waiting": websites["waiting"],
        "websites_in_radar": websites["in_radar"],
        "avg_score": float(websites["avg_score"]),
        "score_distribution": [dict(r) for r in dist],
    }


#: The buckets of ``score_distribution``, best first: the label of the Overview and the
#: score level whose colour the bar takes (``None``: grey).
SCORE_BUCKETS = (
    ("50+", "50 – 100", "high"),
    ("20-49", "20 – 49", "mid"),
    ("0-19", "0 – 19", "low"),
    ("negative", "Below 0", "none"),
)


def _score_bars(distribution: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The bars of the score distribution: per bucket of ``SCORE_BUCKETS``, its label,
    level, count and width in percent of the largest count."""
    counts = {b["bucket"]: b["cnt"] for b in distribution}
    largest = max(counts.values(), default=0)
    return [
        {
            "label": label,
            "level": level,
            "count": counts.get(bucket, 0),
            "width": 100 * counts.get(bucket, 0) / largest if largest else 0,
        }
        for bucket, label, level in SCORE_BUCKETS
    ]


CITY_COVERAGE_TARGET = 20
"""The percentage of a country's cities, of at least ``city_min_population``
inhabitants, that should be covered: have an agency in Real Estate Radar. The
Countries page marks this target; the team activates the next country when
the current one reaches it. Today a website with a Phorge task counts: the
task records the decision to include the agency."""


TICK_OVERDUE = timedelta(hours=2)
"""How long after the end of the last tick the Overview says that no tick has
finished. The timer starts a tick every hour (``systemd/agency-audit-tick.timer``),
so a second hour without one means that the ticks hang or fail. The monitor
"Agency Audit tick" of Uptime Kuma uses the same limit."""


async def _last_tick_finished_at(pool: asyncpg.Pool) -> datetime | None:
    """When the last tick finished, or None without any tick.

    The tick writes its ``audit_log`` row at its end (``loop/tracking.py``,
    ``log_tick_run``); a tick that hangs, is killed or raises leaves none. So this
    is the end of the last tick that finished, not whether one runs now.
    """
    finished_at: datetime | None = await pool.fetchval(
        "SELECT max(finished_at) FROM audit_log WHERE run_type = 'tick'"
    )
    return finished_at


async def _overview_context(pool: asyncpg.Pool) -> dict[str, Any]:
    """The context of ``_stats.html``: the alert that no tick has finished for
    ``TICK_OVERDUE`` (``tick_overdue_since``: the end of the last tick, None when
    the last tick is recent or there is none), the stat cards, the city coverage of
    each active country and the score distribution."""
    active = await country_list(pool, active_only=True)
    stats = await _overview_stats(pool, active)
    last_tick = await _last_tick_finished_at(pool)
    overdue = last_tick is not None and datetime.now(UTC) - last_tick > TICK_OVERDUE
    return {
        "tick_overdue_since": last_tick if overdue else None,
        "stats": stats,
        "countries": active,
        "score_bars": _score_bars(stats["score_distribution"]),
        **_country_row_context(),
    }


def _country_row_context() -> dict[str, int]:
    """The values the row of the Countries table shows next to its country's."""
    return {
        "coverage_target": CITY_COVERAGE_TARGET,
        "min_population": settings.city_min_population,
    }


WEBSITES_PER_PAGE = 50

# The columns of a row of a Websites table (``_website_row.html``), of websites w with
# their display places (_DISPLAY_PLACE).
_WEBSITE_ROW_COLUMNS = """
    SELECT w.id, w.url, coalesce(wp.name, w.label) AS label, w.score, w.last_audited_at,
           w.audit_status, w.audit_last_error, w.audit_data->>'platform' AS platform,
           (w.audit_data->>'platform_supported')::boolean AS platform_supported,
           w.phorge_task_id, ci.label AS city_label, co.label AS country_label
"""

# The display place wp of websites w, with its place p, the city ci of the place and the
# country co of the city, else of the place: the Location of a row of a Websites table.
# Every join is on a key, so a website keeps one row, with NULLs where nothing is known.
# A subquery of a WHERE clause that names its own places p or cities ci hides these.
_DISPLAY_PLACE = """
    LEFT JOIN website_place wp ON wp.website_id = w.id
    LEFT JOIN places p ON p.id = wp.place_id
    LEFT JOIN cities ci ON ci.id = p.city_id
    LEFT JOIN countries co ON co.iso = coalesce(ci.country, p.country)
"""

# The websites of country $1, with a place there, or of its city with slug $2 when $2
# is not NULL, with their display places (_DISPLAY_PLACE).
_WEBSITES_OF_PLACE = f"""
    FROM websites w{_DISPLAY_PLACE}
    WHERE EXISTS (
        SELECT 1 FROM places p
        LEFT JOIN cities ci ON ci.id = p.city_id
        WHERE p.url_key = w.url_key AND coalesce(p.country, ci.country) = $1
          AND ($2::text IS NULL OR ci.slug = $2)
    )
"""

# The websites of all countries, with their display places (_DISPLAY_PLACE), for the
# WHERE clause of WebsiteFilters.
_ALL_WEBSITES = f"""
    FROM websites w{_DISPLAY_PLACE}"""

#: The value of the platform filter for the websites whose audit found no platform,
#: those without an audit included.
NO_PLATFORM = "none"

#: The score filters of the Websites page by value: the condition on websites w. A
#: website without an audit has score 0 and matches ``none`` only.
SCORE_FILTERS = {
    "high": "w.last_audited_at IS NOT NULL AND w.score >= 50",
    "mid": "w.last_audited_at IS NOT NULL AND w.score >= 20 AND w.score < 50",
    "low": "w.last_audited_at IS NOT NULL AND w.score < 20",
    "none": "w.last_audited_at IS NULL",
}

#: The values of the status filter of the Websites page, those of ``websites.audit_status``.
STATUS_FILTERS = ("pending", "auditing", "audited", "failed")

#: The values of the In Real Estate Radar filter: the condition on websites w. A website
#: is in Real Estate Radar when it has a Phorge task.
RADAR_FILTERS = {"in": "w.phorge_task_id IS NOT NULL", "out": "w.phorge_task_id IS NULL"}


@dataclass(frozen=True)
class WebsiteFilters:
    """The filters of the Websites page, from its query string, so that a filtered view
    is a link. Filters of different names combine with AND, the values of one name with
    OR; an empty filter keeps every website.

    Attributes:
        q: Text that the name (of the display place, else the label) or the URL
            contains, case-insensitive.
        countries: ISO codes; the websites with a place in one of these countries.
        platforms: Ids of ``PLATFORM_RULES``, and ``NO_PLATFORM`` for the websites
            whose audit found no platform.
        radar: ``in`` or ``out`` of Real Estate Radar, or None for any.
        scores: Keys of ``SCORE_FILTERS``.
        statuses: Values of ``STATUS_FILTERS``.
    """

    q: str = ""
    countries: tuple[str, ...] = ()
    platforms: tuple[str, ...] = ()
    radar: str | None = None
    scores: tuple[str, ...] = ()
    statuses: tuple[str, ...] = ()

    @classmethod
    def parse(cls, query: QueryParams, countries: Iterable[str]) -> WebsiteFilters:
        """The filters of a query string, with the ISO codes of the known *countries*, in
        capitals; a country may be in small letters in the query. Unknown values are
        dropped; the values of each filter are kept once, in the order of their choices."""

        def chosen(values: Iterable[str], choices: Iterable[str]) -> tuple[str, ...]:
            wanted = set(values)
            return tuple(choice for choice in choices if choice in wanted)

        radar = query.get("radar")
        return cls(
            q=(query.get("q") or "").strip(),
            countries=chosen((iso.upper() for iso in query.getlist("country")), sorted(countries)),
            platforms=chosen(
                query.getlist("platform"), (*(rule.id for rule in PLATFORM_RULES), NO_PLATFORM)
            ),
            radar=radar if radar in RADAR_FILTERS else None,
            scores=chosen(query.getlist("score"), SCORE_FILTERS),
            statuses=chosen(query.getlist("status"), STATUS_FILTERS),
        )

    def __bool__(self) -> bool:
        """Whether a filter is set."""
        return bool(self.query())

    def query(self) -> list[tuple[str, str]]:
        """The query string of these filters, as pairs of name and value."""
        return [
            *([("q", self.q)] if self.q else []),
            *(("country", iso) for iso in self.countries),
            *(("platform", platform) for platform in self.platforms),
            *([("radar", self.radar)] if self.radar else []),
            *(("score", score) for score in self.scores),
            *(("status", status) for status in self.statuses),
        ]

    def where(self) -> tuple[str, tuple[Any, ...]]:
        """The WHERE clause of these filters on websites w and their display places wp,
        with its parameters, numbered from $1."""
        conditions: list[str] = []
        args: list[Any] = []

        def param(value: Any) -> str:
            args.append(value)
            return f"${len(args)}"

        if self.q:
            text = param(self.q)
            conditions.append(
                f"(strpos(lower(coalesce(wp.name, w.label, '')), lower({text})) > 0"
                f" OR strpos(lower(w.url), lower({text})) > 0)"
            )
        if self.countries:
            conditions.append(
                f"""EXISTS (
                    SELECT 1 FROM places p
                    LEFT JOIN cities ci ON ci.id = p.city_id
                    WHERE p.url_key = w.url_key
                      AND coalesce(p.country, ci.country) = ANY({param(list(self.countries))})
                )"""
            )
        if self.platforms:
            detected = [platform for platform in self.platforms if platform != NO_PLATFORM]
            platform = [f"w.audit_data->>'platform' = ANY({param(detected)})"] if detected else []
            if NO_PLATFORM in self.platforms:
                platform.append("w.audit_data->>'platform' IS NULL")
            conditions.append("(" + " OR ".join(platform) + ")")
        if self.radar:
            conditions.append(RADAR_FILTERS[self.radar])
        if self.scores:
            conditions.append(
                "(" + " OR ".join(f"({SCORE_FILTERS[score]})" for score in self.scores) + ")"
            )
        if self.statuses:
            conditions.append(f"w.audit_status = ANY({param(list(self.statuses))})")
        clause = "WHERE " + "\n      AND ".join(conditions) + "\n" if conditions else ""
        return clause, tuple(args)


#: The orders of the Websites table by the value of its query parameter ``sort``: the
#: terms of the ORDER BY on websites w with their display places (_DISPLAY_PLACE),
#: whose ``{}`` takes the direction, ASC or DESC; a term without it keeps its order in
#: both directions, so that an unaudited website comes last by score and websites of
#: equal score are listed by name. ``label`` is the name of the row
#: (``_WEBSITE_ROW_COLUMNS``).
WEBSITE_SORTS = {
    "name": ("label {}",),
    "location": ("co.label {} NULLS LAST", "ci.label {} NULLS LAST"),
    "platform": ("w.audit_data->>'platform' {} NULLS LAST",),
    "score": ("w.last_audited_at IS NULL", "w.score {}", "label"),
    "status": ("w.audit_status {}",),
    "radar": ("w.phorge_task_id IS NULL {}", "w.phorge_task_id {}"),
    "audited": ("w.last_audited_at {} NULLS LAST",),
}

#: The columns that a click on their unsorted header sorts in descending order: the
#: highest score and the latest audit first. The others sort in ascending order first.
SORT_DESCENDING_FIRST = frozenset({"score", "audited"})


@dataclass(frozen=True)
class SortHeader:
    """The header cell of a sortable column of the Websites table: the link that sorts
    by it, and its ``aria-sort``, ``ascending`` or ``descending``, when the table is
    sorted by it, else None."""

    href: str
    direction: str | None = None


@dataclass(frozen=True)
class WebsiteSort:
    """The order of the Websites table, from its query parameter ``sort``: a key of
    ``WEBSITE_SORTS``, with a ``-`` in front for descending. The default is ``-score``,
    the highest score first."""

    column: str = "score"
    descending: bool = True

    @classmethod
    def parse(cls, value: str | None) -> WebsiteSort:
        """The order of a value of ``sort``; an unknown value gives the default."""
        value = value or ""
        column = value.removeprefix("-")
        if column not in WEBSITE_SORTS:
            return cls()
        return cls(column, value.startswith("-"))

    @property
    def value(self) -> str:
        """The value of ``sort`` for this order."""
        return ("-" if self.descending else "") + self.column

    def query(self) -> list[tuple[str, str]]:
        """The query string of this order, as pairs of name and value; none for the
        default."""
        return [] if self == DEFAULT_SORT else [("sort", self.value)]

    def order_by(self) -> str:
        """The ORDER BY clause of this order, which ends with ``w.id`` so that two
        pages never share a row."""
        direction = "DESC" if self.descending else "ASC"
        terms = (term.format(direction) for term in WEBSITE_SORTS[self.column])
        return "ORDER BY " + ", ".join(terms) + ", w.id"

    def headers(self, query: list[tuple[str, str]]) -> dict[str, SortHeader]:
        """The header cells of the sortable columns of ``/websites`` by key of
        ``WEBSITE_SORTS``: links that keep the parameters of *query*, such as the
        filters; the link of the sorted column flips its direction."""

        def header(column: str) -> SortHeader:
            if column == self.column:
                order = WebsiteSort(column, not self.descending)
                direction: str | None = "descending" if self.descending else "ascending"
            else:
                order = WebsiteSort(column, column in SORT_DESCENDING_FIRST)
                direction = None
            pairs = query + order.query()
            return SortHeader("/websites" + ("?" + urlencode(pairs) if pairs else ""), direction)

        return {column: header(column) for column in WEBSITE_SORTS}


#: The default order of a Websites table, the highest score first.
DEFAULT_SORT = WebsiteSort()


#: The options of the score filter of the Websites page: value and label.
SCORE_OPTIONS = (
    ("high", "50 and above"),
    ("mid", "20 to 49"),
    ("low", "Below 20"),
    ("none", "Not audited"),
)

#: The options of the In Real Estate Radar filter: value ("" for any), label, and the
#: text of the filter trigger when chosen.
RADAR_OPTIONS = (
    ("", "Any", "Any"),
    ("in", "In Real Estate Radar", "Yes"),
    ("out", "Not in Real Estate Radar", "No"),
)


@dataclass(frozen=True)
class FilterOption:
    """An option of a menu of the filter bar of the Websites page.

    Attributes:
        value: The value of the query parameter; "" for the option "Any".
        label: The text of the option.
        count: The websites that this option finds under the other filters set.
        checked: Whether the filters set choose this option.
        short: The text of the filter trigger when this option alone is chosen, the
            label when None.
    """

    value: str
    label: str
    count: int
    checked: bool
    short: str | None = None


@dataclass(frozen=True)
class FilterGroup:
    """A group of options of a menu, with its title (None for a group without one),
    the name of the group in the filter trigger when all its options are chosen
    (*short*), and the link that chooses all its options (*select_all*)."""

    title: str | None
    options: tuple[FilterOption, ...]
    short: str | None = None
    select_all: str | None = None


@dataclass(frozen=True)
class FilterMenu:
    """The dropdown of one filter of the Websites page: its query parameter (*name*),
    its title, its groups of options, checkboxes when *multiple* else radio buttons,
    and the placeholder of a search field over its options (*search*), if any."""

    name: str
    title: str
    groups: tuple[FilterGroup, ...]
    multiple: bool = True
    search: str | None = None

    @property
    def chosen(self) -> list[FilterOption]:
        """The options that the filters set choose, "Any" left out."""
        return [o for group in self.groups for o in group.options if o.checked and o.value]

    @property
    def value(self) -> str:
        """The text of the trigger: "Any"; the chosen option; the short name of a group
        and its size, such as "Supported (3)", when all of a group of several options
        and no other are chosen; else the number of chosen options."""
        chosen = self.chosen
        if not chosen:
            return "Any"
        if len(chosen) == 1:
            return chosen[0].short or chosen[0].label
        values = {o.value for o in chosen}
        for group in self.groups:
            if group.short and values == {o.value for o in group.options}:
                return f"{group.short} ({len(values)})"
        return f"{len(chosen)} selected"


async def _filter_counts(pool: asyncpg.Pool, filters: WebsiteFilters) -> dict[str, dict[str, int]]:
    """The websites of each option of each filter of the Websites page, under the other
    filters set, by filter name and option value: the ISO code of a country (a website
    counts in each country of its places), a platform id or ``NO_PLATFORM``, ``""`` (any),
    ``in`` and ``out`` of Real Estate Radar, a key of ``SCORE_FILTERS`` and an audit
    status. An option without a website may be missing."""

    def without(**cleared: Any) -> tuple[str, tuple[Any, ...]]:
        return replace(filters, **cleared).where()

    async def by_condition(
        conn: asyncpg.Connection, conditions: dict[str, str], **cleared: Any
    ) -> dict[str, int]:
        where, args = without(**cleared)
        counts = ", ".join(f"count(*) FILTER (WHERE {c})" for c in conditions.values())
        row = await conn.fetchrow(f"SELECT {counts} " + _ALL_WEBSITES + where, *args)
        return dict(zip(conditions, row, strict=True))

    async def grouped(
        conn: asyncpg.Connection, value: str, joins: str = "", **cleared: Any
    ) -> dict[Any, int]:
        where, args = without(**cleared)
        rows = await conn.fetch(
            f"SELECT {value} AS value, count(DISTINCT w.id) AS websites "
            + _ALL_WEBSITES
            + joins
            + where
            + "GROUP BY 1",
            *args,
        )
        return {row["value"]: row["websites"] for row in rows}

    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        countries = await grouped(
            conn,
            "coalesce(cp.country, cci.country)",
            # Other names than the p and ci of the display place of _ALL_WEBSITES.
            "JOIN places cp ON cp.url_key = w.url_key\n"
            "LEFT JOIN cities cci ON cci.id = cp.city_id\n",
            countries=(),
        )
        platforms = await grouped(conn, "w.audit_data->>'platform'", platforms=())
        radar = await by_condition(conn, {"": "true", **RADAR_FILTERS}, radar=None)
        scores = await by_condition(conn, SCORE_FILTERS, scores=())
        statuses = await grouped(conn, "w.audit_status", statuses=())
    platforms[NO_PLATFORM] = platforms.pop(None, 0)
    return {
        "country": countries,
        "platform": platforms,
        "radar": radar,
        "score": scores,
        "status": statuses,
    }


def _filter_menus(
    filters: WebsiteFilters,
    counts: dict[str, dict[str, int]],
    countries: Iterable[Any],
    sort: WebsiteSort = DEFAULT_SORT,
) -> tuple[FilterMenu, ...]:
    """The menus of the filter bar of the Websites page, with the *counts* of
    ``_filter_counts`` and the *countries*, rows of ``iso`` and ``label`` in menu
    order. The Platform menu groups the platforms of ``PLATFORM_RULES`` by support,
    by label, before the option of no platform; its links keep the *sort*."""

    def option(
        name: str, value: str, label: str, checked: bool, short: str | None = None
    ) -> FilterOption:
        return FilterOption(value, label, counts[name].get(value, 0), checked, short)

    def platform_group(title: str, short: str, supported: bool) -> FilterGroup:
        rules = sorted(
            (rule for rule in PLATFORM_RULES if rule.supported == supported),
            key=lambda rule: rule.label.lower(),
        )
        ids = {rule.id for rule in rules}
        chosen = replace(
            filters,
            platforms=tuple(
                rule.id for rule in PLATFORM_RULES if rule.id in ids or rule.id in filters.platforms
            )
            + ((NO_PLATFORM,) if NO_PLATFORM in filters.platforms else ()),
        )
        return FilterGroup(
            title,
            tuple(
                option("platform", rule.id, rule.label, rule.id in filters.platforms)
                for rule in rules
            ),
            short,
            "/websites?" + urlencode(chosen.query() + sort.query()),
        )

    return (
        FilterMenu(
            "country",
            "Country",
            (
                FilterGroup(
                    None,
                    tuple(
                        option("country", c["iso"], c["label"], c["iso"] in filters.countries)
                        for c in countries
                    ),
                ),
            ),
        ),
        FilterMenu(
            "platform",
            "Platform",
            (
                platform_group("Supported", "Supported", True),
                platform_group("Detected, not supported", "Not supported", False),
                FilterGroup(
                    None,
                    (
                        option(
                            "platform",
                            NO_PLATFORM,
                            "No platform detected",
                            NO_PLATFORM in filters.platforms,
                        ),
                    ),
                ),
            ),
            search="Find a platform",
        ),
        FilterMenu(
            "radar",
            "In Radar",
            (
                FilterGroup(
                    None,
                    tuple(
                        option("radar", value, label, (filters.radar or "") == value, short)
                        for value, label, short in RADAR_OPTIONS
                    ),
                ),
            ),
            multiple=False,
        ),
        FilterMenu(
            "score",
            "Score",
            (
                FilterGroup(
                    None,
                    tuple(
                        option("score", value, label, value in filters.scores)
                        for value, label in SCORE_OPTIONS
                    ),
                ),
            ),
        ),
        FilterMenu(
            "status",
            "Status",
            (
                FilterGroup(
                    None,
                    tuple(
                        option("status", status, status.capitalize(), status in filters.statuses)
                        for status in STATUS_FILTERS
                    ),
                ),
            ),
        ),
    )


@dataclass(frozen=True)
class WebsitesPage:
    """One page of a Websites table."""

    rows: list[dict[str, Any]]
    total: int
    page: int
    last_page: int

    @property
    def first(self) -> int:
        """The position of the first row of the page among all rows, from 1."""
        return (self.page - 1) * WEBSITES_PER_PAGE + 1

    @property
    def last(self) -> int:
        """The position of the last row of the page among all rows."""
        return self.first + len(self.rows) - 1

    @property
    def links(self) -> list[int | None]:
        """Page numbers of the pager: the first, the last and two on each side of the
        current page, with None for a gap of more than one page."""
        shown = {1, self.last_page, *range(self.page - 2, self.page + 3)}
        links: list[int | None] = []
        previous = 0
        for number in sorted(n for n in shown if 1 <= n <= self.last_page):
            if number - previous == 2:
                links.append(number - 1)
            elif number - previous > 2:
                links.append(None)
            links.append(number)
            previous = number
        return links


async def _websites_page(
    pool: asyncpg.Pool,
    websites: str,
    args: tuple[Any, ...],
    page: int,
    sort: WebsiteSort = DEFAULT_SORT,
) -> WebsitesPage:
    """One page of the *websites*, a FROM clause on websites w and their display places
    (_DISPLAY_PLACE) with the parameters *args*, in the order of *sort*, highest score
    first by default. A page number out of range gives the nearest valid page."""
    limit = len(args) + 1
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        total: int = await conn.fetchval("SELECT count(*) " + websites, *args)
        last_page = max(1, math.ceil(total / WEBSITES_PER_PAGE))
        page = min(max(page, 1), last_page)
        rows = await conn.fetch(
            _WEBSITE_ROW_COLUMNS
            + websites
            + sort.order_by()
            + f" LIMIT ${limit} OFFSET ${limit + 1}",
            *args,
            WEBSITES_PER_PAGE,
            (page - 1) * WEBSITES_PER_PAGE,
        )
    return WebsitesPage([dict(r) for r in rows], total, page, last_page)


async def _country_websites(
    pool: asyncpg.Pool, iso: str, city_slug: str | None = None, page: int = 1
) -> WebsitesPage:
    """One page of the websites discovered for a country, or for one of its cities, in
    the default order of ``WebsiteSort``. A page number out of range gives the nearest
    valid page."""
    return await _websites_page(pool, _WEBSITES_OF_PLACE, (iso.upper(), city_slug), page)


async def _filtered_websites(
    pool: asyncpg.Pool, filters: WebsiteFilters, page: int = 1, sort: WebsiteSort = DEFAULT_SORT
) -> WebsitesPage:
    """One page of the websites of all countries that match *filters*, in the order of
    *sort*. A page number out of range gives the nearest valid page."""
    where, args = filters.where()
    return await _websites_page(pool, _ALL_WEBSITES + where, args, page, sort)


async def _city(pool: asyncpg.Pool, country_slug: str, city_slug: str) -> dict[str, Any] | None:
    """The city with this slug in the country with this slug, with its country, or None."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT ci.label, ci.slug, co.iso AS country_iso, co.label AS country_label,
                   co.slug AS country_slug
            FROM cities ci
            JOIN countries co ON co.iso = ci.country
            WHERE co.slug = $1 AND ci.slug = $2
            """,
            country_slug,
            city_slug,
        )
    return dict(row) if row else None


async def _website_row_data(pool: asyncpg.Pool, website_id: int) -> dict[str, Any] | None:
    """One row of a Websites table, or None if no website has this id."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            _WEBSITE_ROW_COLUMNS + "FROM websites w" + _DISPLAY_PLACE + "WHERE w.id = $1",
            website_id,
        )
    return dict(row) if row else None


async def _run_website_audit(website_id: int, url: str) -> None:
    """Background task: audit one website and store the result.

    ``audit_and_store_website`` marks the row ``audited`` or ``failed``; a failed
    audit that keeps a previous result leaves the row ``audited`` with its old
    score, and the row shows the error of that audit (``audit_last_error``). If even
    that bookkeeping raises (e.g. the database dropped), record the error and end
    the claim by the same rule, ``failed`` for a website without a previous result
    or with 3 failed audits in a row, else ``audited``, so its polling row stops
    spinning instead of staying ``auditing`` forever.
    """
    pool = await get_pool()
    try:
        await audit_and_store_website(pool, website_id, url)
    except Exception as exc:
        logger.exception("Dashboard audit failed for website %d", website_id)
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE websites SET audit_status = CASE WHEN last_audited_at IS NULL"
                " OR audit_attempts >= 3 THEN 'failed' ELSE 'audited' END,"
                " audit_last_error = $1, audit_failed_at = now()"
                " WHERE id = $2 AND audit_status = 'auditing'",
                str(exc)[:500],
                website_id,
            )


async def _country_detail(pool: asyncpg.Pool, country_slug: str) -> dict[str, Any] | None:
    """The country with this slug, with its cities and refreshes, or None."""
    async with pool.acquire() as conn:
        country = await conn.fetchrow(
            "SELECT iso, label, slug FROM countries WHERE slug = $1", country_slug
        )
        if country is None:
            return None

        cities = await conn.fetch(
            """
            SELECT
                ci.id, ci.label, ci.slug, ci.population,
                COUNT(DISTINCT wc.website_id) AS website_count,
                COUNT(DISTINCT CASE WHEN w.audit_status = 'audited'
                    THEN wc.website_id END) AS audited_count
            FROM cities ci
            LEFT JOIN website_cities wc ON wc.city_id = ci.id
            LEFT JOIN websites w ON w.id = wc.website_id
            WHERE ci.country = $1 AND ci.population >= $2
            GROUP BY ci.id, ci.label, ci.slug, ci.population
            ORDER BY ci.population DESC
            """,
            country["iso"],
            settings.city_min_population,
        )
        of_country = await refreshes(conn, country["iso"])

    return {
        "country": dict(country),
        "cities": [dict(r) for r in cities],
        "min_population": settings.city_min_population,
        "refreshes": of_country.get(country["iso"], []),
    }


async def _website_detail(pool: asyncpg.Pool, website_id: int) -> dict[str, Any] | None:
    """The website page of *website_id*; ``None`` when the website does not exist.

    The page holds the website, its cities, its places, whether a source found it
    (``found``), its latest review (``latest``, see
    :class:`agency_audit.reviews.LatestReview`), its review state
    (``review_state``, see :class:`agency_audit.reviews.ReviewState`), whether it
    is rejected (``rejected``), the review that is its present decision
    (``decision``) and every other review (``earlier``), the latest first.

    The present decision of a website with a Phorge task is its latest review
    ``included``, none for a website included before reviews were recorded; of
    a rejected website, its latest review; a website that is neither has none.
    All reviews are read in one query, so that they agree with each other.
    """
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT w.id, w.url, w.url_key, coalesce(wp.name, w.label) AS label, w.score,
                   w.audit_data, w.audit_status, w.audit_last_error, w.last_audited_at,
                   w.created_at, wp.address,
                   wp.phone, w.phorge_task_id, w.phorge_task_phid
            FROM websites w
            LEFT JOIN website_place wp ON wp.website_id = w.id
            WHERE w.id = $1
            """,
            website_id,
        )
        if row is None:
            return None

        cities = await conn.fetch(
            """
            SELECT c.id, c.label, c.slug, c.country, c.population,
                   co.label AS country_label, co.slug AS country_slug,
                   string_agg(DISTINCT p.source, ', ' ORDER BY p.source) AS sources
            FROM websites w
            JOIN places p ON p.url_key = w.url_key
            JOIN cities c ON c.id = p.city_id
            JOIN countries co ON co.iso = c.country
            WHERE w.id = $1
            GROUP BY c.id, co.iso
            ORDER BY c.population DESC NULLS LAST, c.label
            """,
            website_id,
        )

        places = await conn.fetch(
            """
            SELECT p.id, p.source, p.source_id, p.url, p.name, p.address, p.phone,
                   p.confidence, p.last_seen, c.label AS city_label, c.slug AS city_slug,
                   co.slug AS country_slug,
                   coalesce(p.last_seen < r.refreshed_at, false) AS not_found
            FROM websites w
            JOIN places p ON p.url_key = w.url_key
            LEFT JOIN cities c ON c.id = p.city_id
            LEFT JOIN countries co ON co.iso = c.country
            -- A place older than the refresh of its source and country was not
            -- found by it: the refresh kept it for a website with a Phorge task.
            LEFT JOIN place_refreshes r ON r.source = p.source AND r.country = p.country
            WHERE w.id = $1
            ORDER BY p.source = 'osm', p.confidence DESC NULLS LAST, p.last_seen DESC, p.id
            """,
            website_id,
        )

        reviews = await website_reviews(conn, website_id)

    import json

    audit_data = row["audit_data"]
    if isinstance(audit_data, str):
        audit_data = json.loads(audit_data)

    latest = LatestReview(reviews[0] if reviews else None)
    decision = None
    if row["phorge_task_id"] is not None:
        decision = next((r for r in reviews if r["outcome"] == "included"), None)
    elif latest.rejected:
        decision = latest.latest
    return {
        "website": {**dict(row), "audit_data": audit_data},
        "cities": [dict(c) for c in cities],
        "places": [dict(p) for p in places],
        "found": any(not p["not_found"] for p in places),
        "latest": latest,
        "review_state": latest.state,
        "rejected": latest.rejected,
        "decision": decision,
        "earlier": [r for r in reviews if r is not decision],
    }


@dataclass(frozen=True)
class RadarCard:
    """The content of the card "Real Estate Radar" of a website page
    (``_phorge_task.html``), which htmx puts in place of ``#phorge-task``.

    The card shows, in this order of precedence: the Phorge task of a website in
    Real Estate Radar (*task_id*) with the review that included it
    (*inclusion*); the present rejection (*rejection*) with "Change" and
    "Withdraw"; else the several matching tasks (*matches*) or an error of the
    inclusion (*error*), the sentence that the website can be included once
    audited, "Include in Real Estate Radar" for an *audited* website and
    "Reject".  Without a Phorge token (*phorge*) the sentence and "Include in Real
    Estate Radar" are left out.  *meanwhile* names the person who reviewed the
    website after the page showed it, above the rest; a website that is *gone*
    offers no action.  Below all this, in every state, the *earlier* reviews.

    Attributes:
        website_id: The id of the website.
        review_state: The review state that the card shows, which its actions send.
        audited: Whether the website is audited (``audit_status`` ``audited``).
        phorge: Whether a Phorge token is configured.
        task_id: The Phorge task of the website, if any.
        inclusion: The review that included the website (:func:`_review`), None
            when nobody recorded it.
        rejection: The present rejection (:func:`_review`).
        earlier: The reviews other than the present decision, the latest first
            (:func:`_review`).
    """

    website_id: int
    review_state: ReviewState = NO_REVIEW
    audited: bool = False
    phorge: bool = False
    task_id: int | None = None
    inclusion: dict[str, Any] | None = None
    rejection: dict[str, Any] | None = None
    earlier: tuple[dict[str, Any], ...] = ()
    matches: tuple[int, ...] = ()
    error: str | None = None
    meanwhile: str | None = None
    gone: bool = False


def _review(review: asyncpg.Record) -> dict[str, Any]:
    """A review as the card shows it: its ``outcome``, ``reviewer_name``,
    ``reviewed_at``, ``reasons`` (their labels, ``other`` by its text, none for an
    inclusion), ``note``, ``score`` (the score at the review, None without an audit
    then), ``withdrawn_by_name`` and ``withdrawn_at`` (None unless withdrawn)."""
    return {
        "outcome": review["outcome"],
        "reviewer_name": review["reviewer_name"],
        "reviewed_at": review["reviewed_at"],
        "reasons": reason_labels(review["reasons"] or (), review["other_reason"]),
        "note": review["note"],
        "score": review["score"] if review["audited_at"] is not None else None,
        "withdrawn_by_name": review["withdrawn_by_name"],
        "withdrawn_at": review["withdrawn_at"],
    }


def _radar_card(data: dict[str, Any], *, meanwhile: bool = False, **changes: Any) -> RadarCard:
    """The card "Real Estate Radar" of the website page *data* (:func:`_website_detail`),
    with the alert that somebody reviewed the website meanwhile when *meanwhile*, and
    the other *changes* of :class:`RadarCard`, such as an error.  The alert names
    who withdrew the latest review, else its reviewer
    (:attr:`agency_audit.reviews.LatestReview.reviewed_by`)."""
    website = data["website"]
    latest: LatestReview = data["latest"]
    decision = None if data["decision"] is None else _review(data["decision"])
    included = website["phorge_task_id"] is not None
    return RadarCard(
        website_id=website["id"],
        review_state=data["review_state"],
        audited=website["audit_status"] == "audited",
        phorge=bool(settings.phorge_api_token),
        task_id=website["phorge_task_id"],
        inclusion=decision if included else None,
        rejection=decision if not included else None,
        earlier=tuple(_review(r) for r in data["earlier"]),
        meanwhile=latest.reviewed_by if meanwhile else None,
        **changes,
    )


@dataclass(frozen=True)
class RejectionForm:
    """The values of the rejection form (``_rejection_form.html``) and its errors.

    Attributes:
        reasons: The codes of the checked reasons.
        other_reason: The text of the reason ``other``.
        note: The note.
        change: Whether the form changes the present rejection: its button is
            "Save" in place of "Reject".
        reason_error: The message that no reason is checked, above the buttons.
        other_error: The message that ``other`` has no text, below its field.
    """

    reasons: frozenset[str] = frozenset()
    other_reason: str = ""
    note: str = ""
    change: bool = False
    reason_error: str | None = None
    other_error: str | None = None


async def _recent_activity(pool: asyncpg.Pool, limit: int = 20) -> list[dict[str, Any]]:
    """The places found most recently, newest ``first_seen`` first.

    Each place comes with its source, name, city with the slugs of its page, and
    website: the website
    whose ``url_key`` it has, ``None`` for a place without a website.
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT p.id, p.source, p.name, p.first_seen, p.city_id,
                   ci.label AS city_label, ci.slug AS city_slug, co.slug AS country_slug,
                   w.id AS website_id,
                   coalesce(wp.name, w.label) AS website_label, w.url AS website_url
            FROM places p
            LEFT JOIN cities ci ON ci.id = p.city_id
            LEFT JOIN countries co ON co.iso = ci.country
            LEFT JOIN websites w ON w.url_key = p.url_key
            LEFT JOIN website_place wp ON wp.website_id = w.id
            ORDER BY p.first_seen DESC, p.id DESC
            LIMIT $1
            """,
            limit,
        )
    return [dict(r) for r in rows]


async def _recent_audits(pool: asyncpg.Pool, limit: int = 15) -> list[dict[str, Any]]:
    """The websites audited most recently, newest first, those whose last audit
    failed included.

    A website is ``audited`` or ``failed``. Its date (``audited_at``) is the time of
    its last failed audit (``audit_failed_at``) when the error of that audit
    (``audit_last_error``) is set, else the end of its last successful audit
    (``last_audited_at``): ``websites`` holds only the last audit. A website
    without that date is left out, such as a failure from before
    ``audit_failed_at`` existed. A claim that ended without a result
    (``claims.release_stale_claims``) changes neither, so the website keeps the
    date and result of the audit before it. Each website comes with its name,
    URL, score, error and the city of its display place (``_DISPLAY_PLACE``) with
    the slugs of its page. ``last_failed`` tells whether its last audit failed, by
    the same test as its date, so an empty error counts as a failure too.
    """
    rows = await pool.fetch(
        f"""
        WITH recent AS (
            SELECT w.*, CASE WHEN w.audit_last_error IS NOT NULL THEN w.audit_failed_at
                             ELSE w.last_audited_at END AS audited_at,
                   w.audit_last_error IS NOT NULL AS last_failed
            FROM websites w
            WHERE w.audit_status IN ('audited', 'failed')
        ), latest AS (
            SELECT * FROM recent
            WHERE audited_at IS NOT NULL
            ORDER BY audited_at DESC, id DESC
            LIMIT $1
        )
        SELECT w.id, w.url, coalesce(wp.name, w.label) AS label, w.score,
               w.last_audited_at, w.audit_last_error, w.last_failed, w.audited_at,
               ci.label AS city_label, ci.slug AS city_slug, co.slug AS country_slug
        FROM latest w{_DISPLAY_PLACE}
        ORDER BY w.audited_at DESC, w.id DESC
        """,
        limit,
    )
    return [dict(r) for r in rows]


#: The identity overrides as the dashboard shows them: title and meaning of each rule.
OVERRIDE_RULE_TEXT = {
    "excluded_domains": (
        "Excluded domains",
        "Portals and social networks, never an agency website: their places are not recorded.",
    ),
    "split_by_subdomain": (
        "Split by subdomain",
        "Hosting platforms missing from the Public Suffix List: each subdomain is a website.",
    ),
    "split_by_country": (
        "Split by country",
        "Groups whose country entities share one domain: one website per country"
        " of the places (key domain|CC).",
    ),
}


async def _identity_overrides(pool: asyncpg.Pool) -> dict[str, list[str]]:
    """The domains of each identity override, in the order of ``OVERRIDE_RULES``."""
    rows = await pool.fetch(
        "SELECT rule, domain FROM website_identity_overrides ORDER BY rule, domain"
    )
    overrides: dict[str, list[str]] = {rule: [] for rule in OVERRIDE_RULES}
    for row in rows:
        overrides[row["rule"]].append(row["domain"])
    return overrides


def _rebuild_summary(rebuilt: RebuildResult) -> str:
    return (
        f"Websites rebuilt: {rebuilt.places_rekeyed} places re-keyed, "
        f"{rebuilt.places_deleted} places on excluded domains deleted, "
        f"{rebuilt.websites_moved} reviewed websites moved, "
        f"{rebuilt.websites_deleted} websites deleted, {rebuilt.websites_created} created."
    )


# --- Routes --------------------------------------------------------------------


@app.get("/", response_class=HTMLResponse)
async def overview(request: Request):
    """The Overview: the failed refreshes of the active countries, the stats, the
    websites audited last and the places discovered last."""
    pool = await get_pool()
    context = await _overview_context(pool)
    async with pool.acquire() as conn:
        of_countries = await refreshes(conn)
    failures = [r for rs in of_countries.values() for r in rs if r["active"] and r["failed_at"]]
    activity = await _recent_activity(pool, 15)
    audits = await _recent_audits(pool)
    return templates.TemplateResponse(
        request,
        "overview.html",
        {
            **context,
            "failures": failures,
            "audits": audits,
            "activity": activity,
            "page": "overview",
        },
    )


@app.get("/countries", response_class=HTMLResponse)
async def countries(request: Request):
    pool = await get_pool()
    countries_data = await country_list(pool)
    return templates.TemplateResponse(
        request,
        "countries.html",
        {"countries": countries_data, "page": "countries", **_country_row_context()},
    )


@app.get("/countries/{country_slug}", response_class=HTMLResponse)
async def country_detail(request: Request, country_slug: str, page: int = 1):
    pool = await get_pool()
    data = await _country_detail(pool, country_slug)
    if data is None:
        return HTMLResponse("<h1>Country not found</h1>", status_code=404)
    iso = data["country"]["iso"]
    return templates.TemplateResponse(
        request,
        "country_detail.html",
        {
            "data": data,
            "page": "countries",
            "websites_page": await _country_websites(pool, iso, page=page),
            "pager_url": f"/countries/{country_slug}",
        },
    )


@app.get("/countries/{country_slug}/{city_slug}", response_class=HTMLResponse)
async def city_detail(request: Request, country_slug: str, city_slug: str, page: int = 1):
    pool = await get_pool()
    city = await _city(pool, country_slug, city_slug)
    if city is None:
        return HTMLResponse("<h1>City not found</h1>", status_code=404)
    iso = city["country_iso"]
    return templates.TemplateResponse(
        request,
        "city_detail.html",
        {
            "city": city,
            "page": "countries",
            "websites_page": await _country_websites(pool, iso, city_slug, page),
            "pager_url": f"/countries/{country_slug}/{city_slug}",
        },
    )


@app.get("/websites", response_class=HTMLResponse)
async def websites(request: Request, page: int = 1):
    """The websites of all countries, filtered by the ``WebsiteFilters`` of the query
    string and sorted by its ``WebsiteSort``; an unknown filter value is dropped, an
    unknown order gives the default."""
    pool = await get_pool()
    countries = await pool.fetch("SELECT iso, label FROM countries ORDER BY label")
    filters = WebsiteFilters.parse(request.query_params, (row["iso"] for row in countries))
    sort = WebsiteSort.parse(request.query_params.get("sort"))
    counts = await _filter_counts(pool, filters)
    return templates.TemplateResponse(
        request,
        "websites.html",
        {
            "page": "websites",
            "filters": filters,
            "sort": sort,
            "filter_menus": _filter_menus(filters, counts, countries, sort),
            "websites_page": await _filtered_websites(pool, filters, page, sort),
            "sort_headers": sort.headers(filters.query()),
            "pager_url": "/websites",
            "pager_query": filters.query() + sort.query(),
            "empty_message": "No website matches these filters" if filters else None,
        },
    )


@app.get("/website/{website_id}", response_class=HTMLResponse)
async def website_detail(request: Request, website_id: int):
    pool = await get_pool()
    data = await _website_detail(pool, website_id)
    if data is None:
        return HTMLResponse("<h1>Website not found</h1>", status_code=404)
    return templates.TemplateResponse(
        request,
        "website_detail.html",
        {"data": data, "page": "websites", "card": _radar_card(data)},
    )


@app.get("/identity", response_class=HTMLResponse)
async def identity_overrides(request: Request):
    """The website identity overrides, with forms to change them."""
    pool = await get_pool()
    return templates.TemplateResponse(
        request,
        "identity.html",
        {
            "overrides": await _identity_overrides(pool),
            "rule_text": OVERRIDE_RULE_TEXT,
            "page": "identity",
        },
    )


# --- HTMX partials -------------------------------------------------------------


@app.get("/htmx/stats", response_class=HTMLResponse)
async def htmx_stats(request: Request):
    """Partial: the stats of the Overview, which reloads them every minute."""
    pool = await get_pool()
    return templates.TemplateResponse(request, "_stats.html", await _overview_context(pool))


@app.post("/htmx/country/{iso}/active", response_class=HTMLResponse)
async def htmx_country_active(request: Request, iso: str, active: bool = Form(...)):
    """Activate (*active* true) or deactivate the country, and return its row.

    The tick refreshes and audits the active countries only.  The value
    is set, not flipped, so that a repeated request changes nothing.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        updated = await conn.fetchval(
            "UPDATE countries SET active = $2 WHERE iso = $1 RETURNING iso", iso.upper(), active
        )
    if updated is None:
        return HTMLResponse("Not found", status_code=404)
    logger.info("Country %s %s on the dashboard", updated, "activated" if active else "deactivated")
    (country,) = await country_list(pool, updated)
    return templates.TemplateResponse(
        request, "_country_row.html", {"c": country, **_country_row_context()}
    )


@app.post("/htmx/refresh-failure/{source}/{iso}/retry", response_class=HTMLResponse)
async def htmx_retry_refresh(request: Request, source: str, iso: str):
    """Ask the next tick to retry the failed refresh of *source* in *iso*; return its alert.

    The tick runs the refresh, never the web app: a failure with
    ``retry_requested_at`` set is due before every other refresh
    (:func:`agency_audit.sources.due_refresh`).  A repeated request keeps the
    time of the first.  An unknown failure is 404; a failure of an inactive
    country, which the tick does not refresh, is 409.
    """
    iso = iso.upper()
    pool = await get_pool()
    async with pool.acquire() as conn:
        requested = await conn.fetchval(
            """
            UPDATE place_refresh_failures f
            SET retry_requested_at = coalesce(f.retry_requested_at, now())
            FROM countries c
            WHERE c.iso = f.country AND c.active AND f.source = $1 AND f.country = $2
            RETURNING f.country
            """,
            source,
            iso,
        )
        if requested is None:
            known = await conn.fetchval(
                "SELECT 1 FROM place_refresh_failures WHERE source = $1 AND country = $2",
                source,
                iso,
            )
            if known is None:
                return HTMLResponse("Not found", status_code=404)
            return HTMLResponse(
                "The country is inactive: the tick does not refresh it", status_code=409
            )
        of_country = (await refreshes(conn, iso))[iso]
    logger.info("Retry of the %s refresh of %s requested on the dashboard", source, iso)
    (failure,) = [r for r in of_country if r["source"] == source]
    return templates.TemplateResponse(request, "_refresh_failure.html", {"r": failure})


@app.post("/htmx/website/{website_id}/audit", response_class=HTMLResponse)
async def htmx_audit_website(request: Request, website_id: int, background_tasks: BackgroundTasks):
    """Trigger an audit for a single website in the background and return its row."""
    pool = await get_pool()
    website = await _website_row_data(pool, website_id)
    if website is None:
        return HTMLResponse("Not found", status_code=404)

    # Atomic, idempotent transition: only the request that flips the row into
    # 'auditing' enqueues an audit, so double-clicks never start two audits.
    async with pool.acquire() as conn:
        transitioned = await conn.fetchval(
            "UPDATE websites SET audit_status = 'auditing', audit_claimed_at = now() "
            "WHERE id = $1 AND audit_status <> 'auditing' RETURNING id",
            website_id,
        )
    if transitioned is not None:
        background_tasks.add_task(_run_website_audit, website_id, website["url"])

    website["audit_status"] = "auditing"
    return templates.TemplateResponse(request, "_website_row.html", {"w": website})


@app.get("/htmx/website/{website_id}/row", response_class=HTMLResponse)
async def htmx_website_row(request: Request, website_id: int):
    """Re-render a single website row. Auditing rows poll this until the audit ends."""
    pool = await get_pool()
    website = await _website_row_data(pool, website_id)
    if website is None:
        return HTMLResponse("Not found", status_code=404)
    return templates.TemplateResponse(request, "_website_row.html", {"w": website})


def _shown_state(text: str) -> ReviewState | None:
    """The review state that a page sent (:meth:`agency_audit.reviews.ReviewState.parse`),
    ``None`` when *text* is not one."""
    try:
        return ReviewState.parse(text)
    except ValueError:
        return None


#: The answer to a request whose review state is not one.
_BAD_REVIEW_STATE = "Not a review state"


def _render_card(request: Request, card: RadarCard) -> HTMLResponse:
    """The card "Real Estate Radar" *card*, which htmx puts in place of ``#phorge-task``."""
    response: HTMLResponse = templates.TemplateResponse(
        request, "_phorge_task.html", {"card": card}
    )
    return response


def _render_rejection_form(
    request: Request, website_id: int, shown: ReviewState, form: RejectionForm
) -> HTMLResponse:
    """The rejection form of the website *website_id*, with the review state *shown*,
    which it sends back, and the values and errors of *form*."""
    response: HTMLResponse = templates.TemplateResponse(
        request,
        "_rejection_form.html",
        {
            "website_id": website_id,
            "review_state": shown,
            "reason_groups": REASON_GROUPS,
            "other": OTHER,
            "form": form,
        },
    )
    return response


@app.post("/htmx/website/{website_id}/phorge-task", response_class=HTMLResponse)
async def htmx_phorge_task(request: Request, website_id: int, review_state: str = Form("none")):
    """Link the website to its Phorge scraping task: find the existing one, else create it.

    The user of the session is stored as the reviewer who included the website
    (:func:`agency_audit.places.link_phorge_task`).  Several matching tasks are
    listed for the developer to pick in Phorge; nothing is stored then.  A Conduit
    error stores nothing either.  The answer is the card "Real Estate Radar"
    (:class:`RadarCard`).

    *review_state* is the review state that the page showed
    (:class:`agency_audit.reviews.ReviewState`); a request without one, such as
    from a page opened before review states were sent, counts as ``none``.  When
    the website is in another review state, the request makes no Conduit call:
    the card shows the present review, with the alert that somebody reviewed the
    website meanwhile.  A website included before reviews were recorded has the
    state ``none``, and gets its card without the alert.  The website is linked
    only when its state is still the same after the Conduit calls; a website that
    another reviewer included or rejected during them keeps that review, which
    the card shows with the alert, and a warning names the task found or created.
    Two requests at the same time can both create a task in Phorge: when the task
    stored is another one, a warning names both.
    """
    user = auth.signed_in_user(request)
    if user is None:  # auth.RequireSignIn refuses such a request before it gets here.
        return auth.refusal(request)
    shown = _shown_state(review_state)
    if shown is None:
        return HTMLResponse(_BAD_REVIEW_STATE, status_code=400)
    pool = await get_pool()
    data = await _website_detail(pool, website_id)
    if data is None:
        return HTMLResponse("Not found", status_code=404)
    if data["review_state"] != shown:
        return _render_card(request, _radar_card(data, meanwhile=True))
    website = data["website"]
    if website["phorge_task_id"] is not None or data["rejected"]:
        return _render_card(request, _radar_card(data))
    if not settings.phorge_api_token:
        return _render_card(request, _radar_card(data, error="No Phorge API token configured"))
    if website["audit_status"] != "audited":
        return _render_card(request, _radar_card(data, error="The website is not audited"))

    client = phorge.conduit_client()
    try:
        matches = await phorge.find_tasks(client, phorge.website_name(website))
        if len(matches) > 1:
            return _render_card(request, _radar_card(data, matches=tuple(m.id for m in matches)))
        if matches:
            task = matches[0]
        else:
            task = await phorge.create_task(
                client,
                phorge.task_title(website, data["cities"]),
                phorge.task_description(
                    website,
                    data["cities"],
                    f"{settings.base_url.rstrip('/')}/website/{website_id}",
                ),
            )
    except (phorge.ConduitError, httpx.HTTPError) as exc:
        logger.exception("Phorge task for website %d failed", website_id)
        return _render_card(request, _radar_card(data, error=f"Phorge: {exc}"))

    async with pool.acquire() as conn:
        linked = await link_phorge_task(
            conn, website_id, task.id, task.phid, user.phid, user.name, shown
        )
    data = await _website_detail(pool, website_id)
    if data is None:
        return _render_card(
            request,
            RadarCard(
                website_id,
                error=f"T{task.id} exists, but the website was rebuilt meanwhile:"
                " link the task from its new website.",
                gone=True,
            ),
        )
    if linked:
        return _render_card(request, _radar_card(data))
    stored = data["website"]["phorge_task_id"]
    if stored is None:
        logger.warning(
            "Website %d was reviewed meanwhile; T%d, found or created for it, is not linked",
            website_id,
            task.id,
        )
    elif stored != task.id:
        logger.warning(
            "Website %d was included meanwhile with Phorge task T%d; T%d, found or created"
            " for it as well, is a duplicate: close it in Phorge",
            website_id,
            stored,
            task.id,
        )
    return _render_card(request, _radar_card(data, meanwhile=data["review_state"] != shown))


@app.get("/htmx/website/{website_id}/radar-card", response_class=HTMLResponse)
async def htmx_radar_card(request: Request, website_id: int):
    """The card "Real Estate Radar" of the website as it is now: "Cancel" of the
    rejection form."""
    pool = await get_pool()
    data = await _website_detail(pool, website_id)
    if data is None:
        return HTMLResponse("Not found", status_code=404)
    return _render_card(request, _radar_card(data))


def _changes_rejection(shown: ReviewState) -> bool:
    """Whether the page in the review state *shown* showed a present rejection, so that
    its form changes that rejection: the latest review is one that is not withdrawn.
    A website whose latest review is its inclusion offers no form."""
    return shown.review_id is not None and not shown.withdrawn


@app.get("/htmx/website/{website_id}/rejection", response_class=HTMLResponse)
async def htmx_rejection_form(request: Request, website_id: int, review_state: str = "none"):
    """The rejection form of the website, in place of the content of its card.

    The form sends back *review_state*, the review state that the page showed.
    "Reject" opens an empty form, and does not check that state: the rejection
    compares it (:func:`htmx_reject_website`).  Nothing is filled in from the
    audit, whose findings can be wrong.  "Change", from a page that showed the
    present rejection (:func:`_changes_rejection`), opens the form with the
    reasons, the other reason and the note of that rejection, and "Save"; when
    the website is in another review state, the answer is the card with the alert
    that somebody reviewed the website meanwhile.
    """
    shown = _shown_state(review_state)
    if shown is None:
        return HTMLResponse(_BAD_REVIEW_STATE, status_code=400)
    pool = await get_pool()
    if not _changes_rejection(shown):
        exists = await pool.fetchval(
            "SELECT EXISTS (SELECT 1 FROM websites WHERE id = $1)", website_id
        )
        if not exists:
            return HTMLResponse("Not found", status_code=404)
        return _render_rejection_form(request, website_id, shown, RejectionForm())
    data = await _website_detail(pool, website_id)
    if data is None:
        return HTMLResponse("Not found", status_code=404)
    rejection = data["latest"].latest
    if data["review_state"] != shown or not data["rejected"] or rejection is None:
        return _render_card(request, _radar_card(data, meanwhile=data["review_state"] != shown))
    form = RejectionForm(
        frozenset(rejection["reasons"]),
        rejection["other_reason"] or "",
        rejection["note"] or "",
        change=True,
    )
    return _render_rejection_form(request, website_id, shown, form)


@app.post("/htmx/website/{website_id}/rejection", response_class=HTMLResponse)
async def htmx_reject_website(
    request: Request,
    website_id: int,
    reasons: Annotated[list[str] | None, Form()] = None,
    other_reason: str = Form(""),
    note: str = Form(""),
    review_state: str = Form("none"),
):
    """Reject the website as the user of the session, or change its rejection, and
    return its card.

    The rejection (:func:`agency_audit.reviews.reject_website`) is stored only in
    *review_state*, the review state that the page showed; in another one the
    card shows the present review with the alert that somebody reviewed the
    website meanwhile.  A website included before reviews were recorded has the
    state ``none`` and refuses the rejection: it gets its card without the alert,
    as in :func:`htmx_phorge_task`.  A form without a reason, or with "Other" without a text,
    comes back with its values and its message, with status 200 so that htmx
    swaps it; nothing is stored then.  The text of "Other" is ignored when
    "Other" is not checked.  A change that changes nothing stores nothing, and
    returns the card as it was; the form of a change keeps "Save" with its message.
    """
    user = auth.signed_in_user(request)
    if user is None:  # auth.RequireSignIn refuses such a request before it gets here.
        return auth.refusal(request)
    shown = _shown_state(review_state)
    if shown is None:
        return HTMLResponse(_BAD_REVIEW_STATE, status_code=400)
    reasons = reasons or []
    if not set(reasons) <= set(REASON_CODES):
        return HTMLResponse("Unknown reason", status_code=400)
    form = RejectionForm(frozenset(reasons), other_reason, note, _changes_rejection(shown))
    if not reasons:
        form = replace(form, reason_error="Choose at least one reason.")
    elif OTHER in reasons and not other_reason.strip():
        form = replace(form, other_error="Describe the other reason.")
    pool = await get_pool()
    if form.reason_error or form.other_error:
        exists = await pool.fetchval(
            "SELECT EXISTS (SELECT 1 FROM websites WHERE id = $1)", website_id
        )
        if not exists:
            return HTMLResponse("Not found", status_code=404)
        return _render_rejection_form(request, website_id, shown, form)
    async with pool.acquire() as conn:
        result = await reject_website(
            conn, website_id, reasons, other_reason, note, user.phid, user.name, shown
        )
    data = await _website_detail(pool, website_id)
    if result is ReviewResult.WEBSITE_GONE or data is None:
        return HTMLResponse("Not found", status_code=404)
    if result is ReviewResult.STORED:
        action = "rejection changed" if form.change else "rejected"
        logger.info("Website %d %s on the dashboard by %s", website_id, action, user.name)
    meanwhile = result is ReviewResult.REVIEWED_MEANWHILE and data["review_state"] != shown
    return _render_card(request, _radar_card(data, meanwhile=meanwhile))


@app.post("/htmx/website/{website_id}/rejection/withdraw", response_class=HTMLResponse)
async def htmx_withdraw_rejection(
    request: Request, website_id: int, review_state: str = Form("none")
):
    """Withdraw the rejection of the website as the user of the session, at once, and
    return its card: "to review", or not audited, with "Reject".

    The withdrawal (:func:`agency_audit.reviews.withdraw_rejection`) is stored only
    in *review_state*, the review state that the page showed; in another one the
    card shows the present review with the alert that somebody reviewed the
    website meanwhile.  A website that is not rejected gets its card as it is.
    """
    user = auth.signed_in_user(request)
    if user is None:  # auth.RequireSignIn refuses such a request before it gets here.
        return auth.refusal(request)
    shown = _shown_state(review_state)
    if shown is None:
        return HTMLResponse(_BAD_REVIEW_STATE, status_code=400)
    pool = await get_pool()
    async with pool.acquire() as conn:
        result = await withdraw_rejection(conn, website_id, user.phid, user.name, shown)
    data = await _website_detail(pool, website_id)
    if result is ReviewResult.WEBSITE_GONE or data is None:
        return HTMLResponse("Not found", status_code=404)
    if result is ReviewResult.STORED:
        logger.info("Website %d: rejection withdrawn on the dashboard by %s", website_id, user.name)
    meanwhile = result is ReviewResult.REVIEWED_MEANWHILE
    return _render_card(request, _radar_card(data, meanwhile=meanwhile))


async def _render_identity_overrides(
    request: Request,
    message: str | None = None,
    error: str | None = None,
    *,
    notice: str | None = None,
    blocked: ScraperPlannedError | None = None,
) -> HTMLResponse:
    """Re-render the overrides with a *message* of success, an *error*, a
    *notice* that nothing changed, or the website that *blocked* an exclusion."""
    pool = await get_pool()
    response: HTMLResponse = templates.TemplateResponse(
        request,
        "_identity_overrides.html",
        {
            "overrides": await _identity_overrides(pool),
            "rule_text": OVERRIDE_RULE_TEXT,
            "message": message,
            "error": error,
            "notice": notice,
            "blocked": blocked,
        },
    )
    return response


@app.post("/htmx/identity/add", response_class=HTMLResponse)
async def htmx_add_identity_override(
    request: Request, rule: str = Form(...), domain: str = Form(...)
):
    """Add a domain to an identity override, rebuild the websites, re-render the overrides."""
    pool = await get_pool()
    try:
        async with pool.acquire() as conn:
            stored, rebuilt = await add_identity_override(conn, rule, domain)
    except ScraperPlannedError as exc:
        return await _render_identity_overrides(request, blocked=exc)
    except ValueError as exc:
        return await _render_identity_overrides(request, error=str(exc))
    if rebuilt is None:
        return await _render_identity_overrides(
            request,
            notice=f"{display_domain(stored)} is already listed in {rule}: nothing changed.",
        )
    return await _render_identity_overrides(
        request,
        message=f"Added {display_domain(stored)} to {rule}. {_rebuild_summary(rebuilt)}",
    )


@app.post("/htmx/identity/remove", response_class=HTMLResponse)
async def htmx_remove_identity_override(
    request: Request, rule: str = Form(...), domain: str = Form(...)
):
    """Remove a domain from an identity override, rebuild the websites, re-render the overrides."""
    pool = await get_pool()
    try:
        async with pool.acquire() as conn:
            rebuilt = await remove_identity_override(conn, rule, domain)
    except ValueError as exc:
        return await _render_identity_overrides(request, error=str(exc))
    if rebuilt is None:
        return await _render_identity_overrides(
            request,
            notice=f"{display_domain(domain)} is not listed in {rule}: nothing changed.",
        )
    message = f"Removed {display_domain(domain)} from {rule}. {_rebuild_summary(rebuilt)}"
    if rule == "excluded_domains":
        message += " Its places return with the next discovery."
    return await _render_identity_overrides(request, message=message)


@app.get("/htmx/recent-audits", response_class=HTMLResponse)
async def htmx_recent_audits(request: Request):
    """Partial: the websites audited last, which the Overview reloads every minute."""
    pool = await get_pool()
    return templates.TemplateResponse(
        request, "_recent_audits.html", {"audits": await _recent_audits(pool)}
    )


@app.get("/htmx/recent-activity", response_class=HTMLResponse)
async def htmx_recent_activity(request: Request):
    """Partial: the places discovered last, which the Overview reloads every minute."""
    pool = await get_pool()
    activity = await _recent_activity(pool, 15)
    return templates.TemplateResponse(
        request,
        "_recent_activity.html",
        {"activity": activity},
    )


# --- API endpoints -------------------------------------------------------------


@app.get("/api/stats")
async def api_stats():
    """JSON API for stats."""
    pool = await get_pool()
    return JSONResponse(await _overview_stats(pool))


@app.get("/health")
async def health():
    """Health check endpoint.

    Returns 200 with ``{"status": "healthy", "db": "connected"}`` when the
    service is ready and the database is reachable.  Returns 503 if the
    database cannot be reached, so orchestrators (Docker, K8s, load-balancers)
    can take the instance out of rotation.

    The 503 response leaves out the database error: ``/health`` answers without a
    sign-in (``auth.PUBLIC_PATHS``), so the error would show host names, ports and
    user names to anyone on the network. The error goes to the log instead.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.fetchval("SELECT 1")
    except Exception:
        logger.exception("Health check failed: the database is unreachable")
        return JSONResponse(
            {"status": "unhealthy", "db": "disconnected"},
            status_code=503,
        )
    return JSONResponse({"status": "healthy", "db": "connected"})

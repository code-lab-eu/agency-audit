"""The tick: ``agency-audit tick``.

Each run does a bounded amount of work, so a timer keeps the index
current and grows the audits at a steady pace:

1. Release stale claims: a website whose last 3 audits failed returns to
   ``failed``, any other without a previous audit to ``pending``, and the rest
   to ``audited``.
2. Refresh the places of at most one country: read the latest release of each
   source of ``AGENCY_AUDIT_DISCOVERY_SOURCES`` (Overture: the STAC catalog;
   OpenStreetMap: the month) and, of the active countries whose stored release
   of a source is older, refresh the one that source refreshed the longest ago,
   a country never refreshed first and ``discovery_rank`` between equals
   (:mod:`agency_audit.sources`).  A failed refresh changes nothing; it is
   stored, and the country is tried again after ``RETRY_AFTER``, once the
   countries whose refresh did not fail are refreshed, or at the next run
   when a person asked on the dashboard to retry it, before every other.
3. Audit up to ``AGENCY_AUDIT_TICK_AUDIT_LIMIT`` pending websites of the
   active countries, in ``discovery_rank`` order.
4. Re-audit, with the part of that limit that the new audits did not use, the
   websites of the active countries audited more than
   ``AGENCY_AUDIT_REAUDIT_DAYS`` ago, the oldest audit first
   (:mod:`agency_audit.loop.reaudit`).
5. Log a one-line summary and write it to ``audit_log``.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

import asyncpg

from agency_audit.claims import claim_websites, release_stale_claims
from agency_audit.config import settings
from agency_audit.db import get_pool
from agency_audit.loop.audits import audit_claimed_websites
from agency_audit.loop.reaudit import reaudit_websites
from agency_audit.loop.tracking import log_tick_run
from agency_audit.sources import (
    PlaceSource,
    RefreshError,
    SourceRefresh,
    configured_sources,
    due_refresh,
    run_refresh,
)

logger = logging.getLogger(__name__)


@dataclass
class TickResult:
    """The outcome of one tick.

    ``source``, ``country`` and ``release`` name the refresh of the run, if
    any; ``refresh`` is its outcome, ``refresh_error`` the error of a refresh
    that failed or of a source whose latest release could not be read.
    """

    released_websites: int = 0
    audited: int = 0
    failed: int = 0
    reaudited: int = 0
    reaudits_failed: int = 0
    source: str | None = None
    country: str | None = None
    release: str | None = None
    refresh: SourceRefresh | None = None
    refresh_error: str | None = None
    duration_seconds: float = 0.0

    def summary(self) -> str:
        """Return the one-line summary of the tick."""
        target = f"{self.country} from {self.source} {self.release}"
        if self.refresh is not None:
            places = self.refresh.places
            refresh = (
                f"refreshed {target}: {self.refresh.found} places,"
                f" {places.created} new, {places.deleted} deleted;"
                f" websites {places.websites.websites_created} created,"
                f" {places.websites.websites_deleted} deleted"
            )
        elif self.country is not None:
            refresh = f"refresh of {target} failed: {self.refresh_error}"
        else:
            refresh = self.refresh_error or "no refresh due"
        return (
            f"Tick: {self.audited} audited, {self.failed} failed,"
            f" {self.reaudited} re-audited, {self.reaudits_failed} re-audits failed, {refresh}"
        )


async def run_tick(audit_limit: int | None = None) -> TickResult:
    """Run one tick.

    Args:
        audit_limit: Maximum number of websites to audit and re-audit; defaults
            to ``AGENCY_AUDIT_TICK_AUDIT_LIMIT``.

    Returns:
        The outcome, also written to ``audit_log``.
    """
    started_at = time.monotonic()
    if audit_limit is None:
        audit_limit = settings.tick_audit_limit
    result = TickResult()

    result.released_websites = await release_stale_claims()

    countries = await _active_countries()
    await _refresh_one_country(countries, result)

    result.audited, result.failed = await _audit_pending_websites(
        countries, audit_limit, settings.audit_concurrency
    )
    result.reaudited, result.reaudits_failed = await reaudit_websites(
        audit_limit - result.audited - result.failed,
        countries,
        settings.reaudit_days,
        settings.audit_concurrency,
    )

    result.duration_seconds = round(time.monotonic() - started_at, 2)
    logger.info(result.summary())
    await log_tick_run(result)
    return result


async def _refresh_one_country(countries: list[str], result: TickResult) -> None:
    """Refresh the country of *countries* whose refresh by a source has been due the longest.

    The outcome goes to *result*.
    """
    errors = []
    by_name: dict[str, PlaceSource] = {}
    releases: dict[str, str] = {}
    for source in configured_sources():
        try:
            releases[source.name] = await source.latest_release()
        except Exception as exc:
            logger.exception("The latest release of %s could not be read", source.name)
            errors.append(f"latest {source.name} release unknown: {exc}")
        else:
            by_name[source.name] = source
    pool = await get_pool()
    async with pool.acquire() as conn:
        due = await due_refresh(conn, releases, countries)
    if due is None:
        result.refresh_error = "; ".join(errors) or None
        return
    name, country = due
    release = releases[name]
    result.source, result.country, result.release = name, country, release
    logger.info("Refreshing the %s places of %s from release %s", name, country, release)
    try:
        result.refresh = await run_refresh(pool, by_name[name], country, release)
    except RefreshError as exc:
        # run_refresh stores the failure, or logs that it could not; the audits
        # run all the same.
        result.refresh_error = str(exc)


async def _active_countries() -> list[str]:
    """Return the ISO codes of the active countries, lowest discovery rank first."""
    pool = await get_pool()
    rows = await pool.fetch("SELECT iso FROM countries WHERE active ORDER BY discovery_rank")
    return [row["iso"] for row in rows]


async def _audit_pending_websites(
    countries: list[str], limit: int, concurrency: int
) -> tuple[int, int]:
    """Audit up to *limit* pending websites of *countries*, in their order.

    Each of *concurrency* workers claims one website at a time, from the first
    country in *countries* that has a pending website left.

    Returns:
        The number of audits that succeeded and the number that failed.
    """
    budget = limit
    country_index = 0

    async def _claim() -> asyncpg.Record | None:
        nonlocal budget, country_index
        if budget <= 0:
            return None
        budget -= 1
        while country_index < len(countries):
            index = country_index
            claimed = await claim_websites(1, country=countries[index])
            if claimed:
                return claimed[0]
            # Another worker may have moved past this country while we waited.
            country_index = max(country_index, index + 1)
        return None

    succeeded, failed = await audit_claimed_websites(_claim, concurrency)
    return succeeded, failed

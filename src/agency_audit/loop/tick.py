"""The daily run: ``agency-audit tick``.

Each run does a bounded amount of work, so a daily timer keeps the index
current and grows the audits at a steady pace:

1. Release stale claims.
2. Refresh the places of at most one country: read the latest release of each
   source of ``AGENCY_AUDIT_DISCOVERY_SOURCES`` (Overture: the STAC catalog;
   OpenStreetMap: the month) and, of the active countries whose stored release
   of a source is older, refresh the one that source refreshed the longest ago,
   a country never refreshed first and ``discovery_rank`` between equals
   (:mod:`agency_audit.sources`).  A failed refresh changes nothing; it is
   stored, and the country is tried again after ``RETRY_AFTER``, once the
   countries whose refresh did not fail are refreshed.
3. Audit up to ``AGENCY_AUDIT_DAILY_AUDIT_LIMIT`` pending websites of the
   active (unlocked) countries, in ``discovery_rank`` order.
4. Log a one-line summary and write it to ``audit_log``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass

import asyncpg

from agency_audit.claims import claim_websites, release_stale_claims
from agency_audit.config import settings
from agency_audit.db import get_pool
from agency_audit.loop.orchestrator import audit_and_store_website
from agency_audit.loop.tracking import log_tick_run
from agency_audit.sources import (
    PlaceSource,
    SourceRefresh,
    configured_sources,
    due_refresh,
    store_failure,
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
    released_cities: int = 0
    audited: int = 0
    failed: int = 0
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
        return f"Tick: {self.audited} audited, {self.failed} failed, {refresh}"


async def run_tick(audit_limit: int | None = None) -> TickResult:
    """Run one tick.

    Args:
        audit_limit: Maximum number of websites to audit; defaults to
            ``AGENCY_AUDIT_DAILY_AUDIT_LIMIT``.

    Returns:
        The outcome, also written to ``audit_log``.
    """
    started_at = time.monotonic()
    if audit_limit is None:
        audit_limit = settings.daily_audit_limit
    result = TickResult()

    released = await release_stale_claims()
    result.released_websites = released["websites"]
    result.released_cities = released["cities"]

    countries = await _active_countries()
    await _refresh_one_country(countries, result)

    result.audited, result.failed = await _audit_pending_websites(
        countries, audit_limit, settings.audit_concurrency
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
            result.refresh = await by_name[name].refresh(conn, country, release)
            return
        except Exception as exc:
            logger.exception("The %s refresh of %s failed", name, country)
            error = str(exc) or type(exc).__name__
    result.refresh_error = error
    # The refresh may have failed because its connection died: store the
    # failure on a fresh one, and let the audits run even if that fails too.
    try:
        async with pool.acquire() as conn:
            await store_failure(conn, name, country, release, error)
    except Exception:
        logger.exception("The failed %s refresh of %s could not be stored", name, country)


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
    pool = await get_pool()
    budget = limit
    country_index = 0
    succeeded = 0
    failed = 0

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

    async def _worker() -> None:
        nonlocal succeeded, failed
        while website := await _claim():
            error = await audit_and_store_website(pool, website["id"], website["url"])
            if error is None:
                succeeded += 1
            else:
                failed += 1

    await asyncio.gather(*(_worker() for _ in range(concurrency)))
    return succeeded, failed

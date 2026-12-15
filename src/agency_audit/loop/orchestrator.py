"""Country-by-country operational loop orchestrator.

Ties discovery and audit together for continuous processing:

  1. For each country: refresh its places by each discovery source whose latest
     release it does not have (agency_audit.sources.refresh_country)
  2. Trigger audits on all pending websites
  3. Run QC checks (suspicious scores, duplicates)
  4. Re-audit websites audited more than AGENCY_AUDIT_REAUDIT_DAYS ago
  5. Track progress via audit_log
  6. Retry failed operations up to 3 times with backoff

CLI entry points:
  - run_country(country_iso): execute full loop for one country
  - run_all_countries(): execute full loop for all active countries
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

import asyncpg

from agency_audit.audit.auditor import audit_website
from agency_audit.claims import claim_websites
from agency_audit.db import get_pool
from agency_audit.loop.qc import run_qc_checks
from agency_audit.loop.reaudit import run_reaudits
from agency_audit.loop.retry import retry
from agency_audit.loop.tracking import log_discovery_run, log_full_loop_run
from agency_audit.sources import refresh_country

logger = logging.getLogger(__name__)


# ──────────────────────────────────────────────────────────────────────
# Per-country full loop
# ──────────────────────────────────────────────────────────────────────


async def run_country(
    country_iso: str,
    audit_concurrency: int = 3,
    reaudit_interval_days: int | None = None,
    reaudit_limit: int = 100,
    skip_discovery: bool = False,
    skip_audit: bool = False,
    skip_qc: bool = False,
    skip_reaudit: bool = False,
) -> dict[str, Any]:
    """Execute the full operational loop for one country:

    discovery → audit → QC → re-audit → tracking.

    Args:
        country_iso: ISO 3166-1 alpha-2 country code (e.g., 'BG').
        audit_concurrency: Max concurrent audits.
        reaudit_interval_days: Days after which to re-audit; defaults to
            ``AGENCY_AUDIT_REAUDIT_DAYS``.
        reaudit_limit: Max websites to re-audit.
        skip_discovery: Skip the discovery phase.
        skip_audit: Skip the audit phase.
        skip_qc: Skip QC checks.
        skip_reaudit: Skip the re-audits.

    Returns:
        Summary dict with all phase results.
    """
    started_at = time.monotonic()
    country_iso = country_iso.upper()
    errors: list[str] = []

    result: dict[str, Any] = {
        "country": country_iso,
        "phases": {},
        "errors": errors,
    }

    # ── Phase 1: Discovery ──────────────────────────────────────────
    if not skip_discovery:
        logger.info("=== Phase 1: Discovery for %s ===", country_iso)
        phase_start = time.monotonic()

        try:
            refresh = await refresh_country(await get_pool(), country_iso)
            errors.extend(f"discovery: {error}" for error in refresh.errors)
            result["phases"]["discovery"] = {
                "sources_refreshed": len(refresh.refreshed),
                "places_found": refresh.found,
                "websites_created": refresh.websites_created,
                "sources_current": refresh.current,
                "errors": refresh.errors,
                "duration_seconds": round(time.monotonic() - phase_start, 2),
            }

            logger.info(
                "Discovery complete: %d sources refreshed, %d places, %d new websites",
                len(refresh.refreshed),
                refresh.found,
                refresh.websites_created,
            )

            # Log the discovery run
            await log_discovery_run(
                country=country_iso,
                sources_refreshed=len(refresh.refreshed),
                places_found=refresh.found,
                duration_seconds=time.monotonic() - phase_start,
                errors=refresh.errors,
            )
        except Exception as exc:
            logger.error("Discovery phase failed for %s: %s", country_iso, exc)
            errors.append(f"discovery: {exc}")
            result["phases"]["discovery"] = {"error": str(exc)}

    # ── Phase 2: Audit ──────────────────────────────────────────────
    if not skip_audit:
        logger.info("=== Phase 2: Audit for %s ===", country_iso)
        phase_start = time.monotonic()

        try:
            audit_result = await _audit_country_websites(
                country_iso=country_iso,
                concurrency=audit_concurrency,
            )
            result["phases"]["audit"] = {
                "websites_audited": audit_result["audited"],
                "audits_succeeded": audit_result["succeeded"],
                "audits_failed": audit_result["failed"],
                "duration_seconds": round(time.monotonic() - phase_start, 2),
            }

            logger.info(
                "Audit complete: %d succeeded, %d failed",
                audit_result["succeeded"],
                audit_result["failed"],
            )
        except Exception as exc:
            logger.error("Audit phase failed for %s: %s", country_iso, exc)
            errors.append(f"audit: {exc}")
            result["phases"]["audit"] = {"error": str(exc)}
            audit_result = {"audited": 0, "succeeded": 0, "failed": 0}

    # ── Phase 3: QC Checks ──────────────────────────────────────────
    if not skip_qc:
        logger.info("=== Phase 3: QC for %s ===", country_iso)
        phase_start = time.monotonic()

        try:
            qc_result = await run_qc_checks()
            result["phases"]["qc"] = {
                "findings": qc_result["total_findings"],
                "suspicious_scores": qc_result["suspicious_scores"],
                "duplicate_domains": qc_result["duplicate_domains"],
                "duration_seconds": round(time.monotonic() - phase_start, 2),
            }
            logger.info("QC complete: %d findings", qc_result["total_findings"])
        except Exception as exc:
            logger.error("QC phase failed for %s: %s", country_iso, exc)
            errors.append(f"qc: {exc}")
            result["phases"]["qc"] = {"error": str(exc)}
            qc_result = {"total_findings": 0, "suspicious_scores": 0, "duplicate_domains": 0}

    # ── Phase 4: Re-audit ───────────────────────────────────────────
    if not skip_reaudit:
        logger.info("=== Phase 4: Re-audit for %s ===", country_iso)
        phase_start = time.monotonic()

        try:
            reaudit_result = await run_reaudits(
                limit=reaudit_limit,
                country=country_iso,
                interval_days=reaudit_interval_days,
                concurrency=audit_concurrency,
            )
            result["phases"]["reaudit"] = {
                "succeeded": reaudit_result["succeeded"],
                "failed": reaudit_result["failed"],
                "duration_seconds": round(time.monotonic() - phase_start, 2),
            }
            logger.info(
                "Re-audit complete: %d succeeded, %d failed",
                reaudit_result["succeeded"],
                reaudit_result["failed"],
            )
        except Exception as exc:
            logger.error("Re-audit phase failed for %s: %s", country_iso, exc)
            errors.append(f"reaudit: {exc}")
            result["phases"]["reaudit"] = {"error": str(exc)}

    # ── Log full loop run ───────────────────────────────────────────
    total_duration = time.monotonic() - started_at
    result["duration_seconds"] = round(total_duration, 2)

    try:
        await log_full_loop_run(
            country=country_iso,
            sources_refreshed=result["phases"].get("discovery", {}).get("sources_refreshed", 0),
            places_found=result["phases"].get("discovery", {}).get("places_found", 0),
            websites_audited=result["phases"].get("audit", {}).get("websites_audited", 0),
            audits_succeeded=result["phases"].get("audit", {}).get("audits_succeeded", 0),
            audits_failed=result["phases"].get("audit", {}).get("audits_failed", 0),
            qc_findings=result["phases"].get("qc", {}).get("findings", 0),
            reaudits_succeeded=result["phases"].get("reaudit", {}).get("succeeded", 0),
            reaudits_failed=result["phases"].get("reaudit", {}).get("failed", 0),
            duration_seconds=total_duration,
            errors=errors,
            sources_failed=len(result["phases"].get("discovery", {}).get("errors", [])),
        )
    except Exception as exc:
        logger.warning("Failed to log full loop run: %s", exc)

    logger.info(
        "=== Loop complete for %s: %.1fs | %s ===",
        country_iso,
        total_duration,
        _format_summary(result),
    )
    return result


# ──────────────────────────────────────────────────────────────────────
# All-countries continuous loop
# ──────────────────────────────────────────────────────────────────────


async def run_all_countries(
    audit_concurrency: int = 3,
    reaudit_interval_days: int | None = None,
    reaudit_limit: int = 100,
    countries: list[str] | None = None,
) -> dict[str, Any]:
    """Execute the full loop for all active countries in sequence.

    Args:
        audit_concurrency: Max concurrent audits per country.
        reaudit_interval_days: Days until re-audit triggers; defaults to
            ``AGENCY_AUDIT_REAUDIT_DAYS``.
        reaudit_limit: Max websites to re-audit per country.
        countries: Specific country codes (None = all active).

    Returns:
        Aggregate summary across all countries.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        if countries:
            iso_list = countries
        else:
            rows = await conn.fetch("SELECT iso FROM countries WHERE active = true ORDER BY iso")
            iso_list = [r["iso"] for r in rows]

    logger.info("Running full loop for %d countries: %s", len(iso_list), ", ".join(iso_list))

    all_results: dict[str, Any] = {}
    totals: dict[str, Any] = {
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
    }

    for i, iso in enumerate(iso_list, 1):
        logger.info("--- Country %d/%d: %s ---", i, len(iso_list), iso)
        try:
            result = await run_country(
                country_iso=iso,
                audit_concurrency=audit_concurrency,
                reaudit_interval_days=reaudit_interval_days,
                reaudit_limit=reaudit_limit,
            )
            all_results[iso] = result

            # Aggregate totals
            totals["countries_processed"] += 1
            disc = result["phases"].get("discovery", {})
            audit = result["phases"].get("audit", {})
            qc = result["phases"].get("qc", {})
            reaudit = result["phases"].get("reaudit", {})

            totals["sources_refreshed"] += disc.get("sources_refreshed", 0)
            totals["places_found"] += disc.get("places_found", 0)
            totals["websites_audited"] += audit.get("websites_audited", 0)
            totals["audits_succeeded"] += audit.get("audits_succeeded", 0)
            totals["audits_failed"] += audit.get("audits_failed", 0)
            totals["qc_findings"] += qc.get("findings", 0)
            totals["reaudits_succeeded"] += reaudit.get("succeeded", 0)
            totals["reaudits_failed"] += reaudit.get("failed", 0)
            totals["errors"].extend(result.get("errors", []))

        except Exception as exc:
            logger.error("Fatal error processing %s: %s", iso, exc)
            all_results[iso] = {"error": str(exc)}
            totals["errors"].append(f"{iso}: {exc}")

    logger.info("=== All-countries complete ===")
    logger.info("Totals: %s", _format_totals(totals))

    return {"results": all_results, "totals": totals}


# ──────────────────────────────────────────────────────────────────────
# Internal helpers
# ──────────────────────────────────────────────────────────────────────


async def audit_and_store_website(pool: asyncpg.Pool, website_id: int, url: str) -> str | None:
    """Audit one website (retrying up to 3 times) and store the outcome.

    On success the score and audit data are saved and the row is marked
    ``audited``; on failure the error is recorded and the ``audit_attempts``
    counter is incremented, and the row is marked ``failed``, unless it has a
    previous result (``last_audited_at`` set): a failed re-audit keeps the
    previous score and stays ``audited``. Shared by the country loop, the daily
    run, the re-audits and the dashboard's per-website audit button so all
    behave identically.

    Returns:
        ``None`` on success, otherwise the error message.
    """
    try:
        audit_result = await retry(
            audit_website,
            url,
            max_attempts=3,
            base_delay=2.0,
        )

        async with pool.acquire() as c:
            await c.execute(
                """UPDATE websites
                   SET audit_data = $1::jsonb,
                       score = $2,
                       audit_status = 'audited',
                       last_audited_at = now(),
                       audit_attempts = 0,
                       audit_last_error = NULL
                   WHERE id = $3""",
                json.dumps(audit_result.to_dict()),
                audit_result.score,
                website_id,
            )
        logger.info("Audit succeeded: %s (score=%d)", url, audit_result.score)
        return None

    except Exception as exc:
        logger.error("Audit failed for %s: %s", url, exc)
        async with pool.acquire() as c:
            await c.execute(
                """UPDATE websites
                   SET audit_status = CASE WHEN last_audited_at IS NULL
                                           THEN 'failed' ELSE 'audited' END,
                       audit_last_error = $1,
                       audit_attempts = audit_attempts + 1
                   WHERE id = $2""",
                str(exc)[:500],
                website_id,
            )
        return str(exc)


async def audit_claimed_websites(
    claim: Callable[[], Awaitable[asyncpg.Record | None]], concurrency: int
) -> tuple[int, int]:
    """Audit websites with *concurrency* workers until *claim* returns None.

    Each worker claims one website at a time with *claim* and audits it with
    :func:`audit_and_store_website`, so each claim lasts as long as its audit.

    Returns:
        The number of audits that succeeded and the number that failed.
    """
    pool = await get_pool()
    succeeded = 0
    failed = 0

    async def _worker() -> None:
        nonlocal succeeded, failed
        while website := await claim():
            error = await audit_and_store_website(pool, website["id"], website["url"])
            if error is None:
                succeeded += 1
            else:
                failed += 1

    await asyncio.gather(*(_worker() for _ in range(concurrency)))
    return succeeded, failed


async def _audit_country_websites(
    country_iso: str,
    concurrency: int = 3,
) -> dict[str, int]:
    """Audit all pending websites for a country.

    Each of *concurrency* workers claims one website at a time and audits it
    (retrying 3 times) until no pending website is left, so the loop audits
    only websites it claimed and each claim lasts as long as its audit.

    Returns:
        Dict with 'audited', 'succeeded', 'failed' counts.
    """
    logger.info("Auditing pending websites for %s (concurrency=%d)", country_iso, concurrency)

    async def _claim() -> asyncpg.Record | None:
        claimed = await claim_websites(1, country=country_iso)
        return claimed[0] if claimed else None

    succeeded, failed = await audit_claimed_websites(_claim, concurrency)

    if succeeded + failed == 0:
        logger.info("No pending websites to audit for %s", country_iso)
    return {
        "audited": succeeded + failed,
        "succeeded": succeeded,
        "failed": failed,
    }


def _format_summary(result: dict[str, Any]) -> str:
    """Format a run_country result as a compact string."""
    parts = []
    disc = result["phases"].get("discovery", {})
    if disc:
        parts.append(
            f"discovery:{disc.get('sources_refreshed', 0)}s/{disc.get('places_found', 0)}p"
        )

    audit = result["phases"].get("audit", {})
    if audit:
        parts.append(f"audit:{audit.get('succeeded', 0)}✓/{audit.get('failed', 0)}✗")

    qc = result["phases"].get("qc", {})
    if qc:
        parts.append(f"qc:{qc.get('findings', 0)}")

    reaudit = result["phases"].get("reaudit", {})
    if reaudit:
        parts.append(f"reaudit:{reaudit.get('succeeded', 0)}✓/{reaudit.get('failed', 0)}✗")

    errors = result.get("errors", [])
    if errors:
        parts.append(f"errors:{len(errors)}")

    return " | ".join(parts)


def _format_totals(totals: dict[str, Any]) -> str:
    """Format totals as a compact string."""
    return (
        f"{totals['countries_processed']} countries | "
        f"{totals['sources_refreshed']} source refreshes | "
        f"{totals['places_found']} places | "
        f"{totals['audits_succeeded']}✓/{totals['audits_failed']}✗ audits | "
        f"{totals['qc_findings']} qc | "
        f"{totals['reaudits_succeeded']}✓/{totals['reaudits_failed']}✗ reaudits"
    )

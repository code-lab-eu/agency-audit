"""The audit of one claimed website and the workers that audit the claims.

:func:`audit_and_store_website` audits a website and stores the outcome;
:func:`audit_claimed_websites` runs workers that claim websites one at a time
and audit them. The country loop, the tick, the re-audits and the
dashboard's per-website audit button all audit through them, so all behave
identically. :func:`store_audit_result` stores a successful audit for them
and for ``agency-audit audit --output db``.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import asyncpg

from agency_audit.audit.auditor import audit_website
from agency_audit.config import settings
from agency_audit.db import get_pool
from agency_audit.loop.retry import retry

logger = logging.getLogger(__name__)


async def store_audit_result(
    conn: asyncpg.Connection,
    website_id: int,
    audit_data: dict[str, Any],
    score: int,
) -> None:
    """Store a successful audit of *website_id* and mark it ``audited``.

    Every path that stores an audit result calls it: the audit of a claimed
    website and ``agency-audit audit --output db``. A success ends the run of
    failures, so it resets ``audit_attempts`` and clears ``audit_last_error``,
    which the third failure in a row and the dashboard's ⚠ read, and its time
    ``audit_failed_at``.
    """
    await conn.execute(
        """UPDATE websites
           SET audit_data = $1::jsonb,
               score = $2,
               audit_status = 'audited',
               last_audited_at = now(),
               audit_attempts = 0,
               audit_last_error = NULL,
               audit_failed_at = NULL
           WHERE id = $3""",
        json.dumps(audit_data),
        score,
        website_id,
    )


async def audit_and_store_website(pool: asyncpg.Pool, website_id: int, url: str) -> str | None:
    """Audit one website (retrying up to 3 times) and store the outcome.

    On success the score and audit data are saved and the row is marked
    ``audited``; on failure the error and its time (``audit_failed_at``) are
    recorded and the ``audit_attempts`` counter is incremented. A website without a previous result
    (``last_audited_at`` NULL) is marked ``failed``. One with a previous result
    keeps it and stays ``audited`` for its first two failures in a row; the
    third marks it ``failed``, so a website that no longer answers leaves the
    audited set, its last score and audit data still readable.

    An audit that takes longer than ``AGENCY_AUDIT_AUDIT_MAX_SECONDS`` fails, so
    that one website cannot keep a tick from ending.

    Returns:
        ``None`` on success, otherwise the error message.
    """
    try:
        try:
            async with asyncio.timeout(settings.audit_max_seconds):
                audit_result = await retry(
                    audit_website,
                    url,
                    max_attempts=3,
                    base_delay=2.0,
                )
        except TimeoutError:
            raise TimeoutError(
                f"The audit did not end within {settings.audit_max_seconds} seconds"
            ) from None

        async with pool.acquire() as c:
            await store_audit_result(c, website_id, audit_result.to_dict(), audit_result.score)
        logger.info("Audit succeeded: %s (score=%d)", url, audit_result.score)
        return None

    except Exception as exc:
        logger.error("Audit failed for %s: %s", url, exc)
        async with pool.acquire() as c:
            await c.execute(
                """UPDATE websites
                   SET audit_status = CASE WHEN last_audited_at IS NULL
                                             OR audit_attempts + 1 >= 3
                                           THEN 'failed' ELSE 'audited' END,
                       audit_last_error = $1,
                       audit_failed_at = now(),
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

"""Rejections of a website and their withdrawal (``agency_audit.reviews``).

The tests store reviews through the functions of the module, as the dashboard
does, and read the rows of ``website_reviews`` back.  The tests of two
reviewers at the same time use two connections to a ``fresh_db``.
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime
from typing import Any

import asyncpg
import pytest

from agency_audit.config import settings
from agency_audit.loop.audits import store_audit_result
from agency_audit.places import Place, link_phorge_task, record_place
from agency_audit.reviews import (
    NO_REVIEW,
    OTHER,
    REASON_CODES,
    REASON_GROUPS,
    REASONS,
    ReviewResult,
    ReviewState,
    latest_review,
    reason_labels,
    reject_website,
    review_state,
    website_reviews,
    withdraw_rejection,
)

PIETER = ("PHID-USER-pieter", "Pieter Frenssen")
"""The Phorge phid and the name of one reviewer."""

ANA = ("PHID-USER-ana", "Ana Ivanova")
"""The Phorge phid and the name of another reviewer."""


async def _website(conn: asyncpg.Connection, score: int | None = 65) -> int:
    """A website with one place in Sofia, audited with *score*, or never audited."""
    sofia = await conn.fetchval("SELECT id FROM cities WHERE country = 'BG' AND slug = 'sofia'")
    recorded = await record_place(
        conn,
        Place(
            source="overture",
            source_id="a",
            url="https://agency-test.es/",
            name="Agency",
            city_id=sofia,
        ),
    )
    assert recorded is not None
    if score is not None:
        await store_audit_result(conn, recorded.website_id, {"platform": "wordpress"}, score)
    return recorded.website_id


async def _reviews(conn: asyncpg.Connection) -> list[dict[str, Any]]:
    """Every review, oldest first, with its audit data decoded."""
    rows = await conn.fetch(
        """
        SELECT id, website_id, outcome, reviewer_phid, reviewer_name, reviewed_at,
               reasons, other_reason, note, score, audited_at, audit_data,
               withdrawn_at, withdrawn_by_phid, withdrawn_by_name
        FROM website_reviews ORDER BY id
        """
    )
    reviews = [dict(r) for r in rows]
    for review in reviews:
        if review["audit_data"] is not None:
            review["audit_data"] = json.loads(review["audit_data"])
    return reviews


async def _last_audited(conn: asyncpg.Connection, website_id: int) -> datetime:
    audited: datetime = await conn.fetchval(
        "SELECT last_audited_at FROM websites WHERE id = $1", website_id
    )
    return audited


async def test_a_rejection_is_changed_and_withdrawn_and_both_rows_stay(
    db_conn: asyncpg.Connection,
) -> None:
    website_id = await _website(db_conn, score=65)
    first_audit = await _last_audited(db_conn, website_id)
    now = await db_conn.fetchval("SELECT now()")

    rejected = await reject_website(
        db_conn,
        website_id,
        ["few_properties", "not_an_agency"],
        None,
        "  Builds homes.  ",
        *PIETER,
        NO_REVIEW,
    )
    assert rejected is ReviewResult.STORED
    first = await review_state(db_conn, website_id)

    await store_audit_result(db_conn, website_id, {"platform": "wix"}, 30)
    second_audit = await _last_audited(db_conn, website_id)
    changed = await reject_website(
        db_conn, website_id, [OTHER, "not_an_agency"], " Insurance broker ", "  ", *ANA, first
    )
    assert changed is ReviewResult.STORED
    second = await review_state(db_conn, website_id)
    assert second != first

    assert await withdraw_rejection(db_conn, website_id, *PIETER, second) is ReviewResult.STORED

    old, new = await _reviews(db_conn)
    assert old == {
        "id": first.review_id,
        "website_id": website_id,
        "outcome": "rejected",
        "reviewer_phid": PIETER[0],
        "reviewer_name": PIETER[1],
        "reviewed_at": now,
        "reasons": ["not_an_agency", "few_properties"],
        "other_reason": None,
        "note": "Builds homes.",
        "score": 65,
        "audited_at": first_audit,
        "audit_data": {"platform": "wordpress"},
        "withdrawn_at": None,
        "withdrawn_by_phid": None,
        "withdrawn_by_name": None,
    }
    assert new == {
        "id": second.review_id,
        "website_id": website_id,
        "outcome": "rejected",
        "reviewer_phid": ANA[0],
        "reviewer_name": ANA[1],
        "reviewed_at": now,
        "reasons": ["not_an_agency", OTHER],
        "other_reason": "Insurance broker",
        "note": None,
        "score": 30,
        "audited_at": second_audit,
        "audit_data": {"platform": "wix"},
        "withdrawn_at": now,
        "withdrawn_by_phid": PIETER[0],
        "withdrawn_by_name": PIETER[1],
    }
    assert await review_state(db_conn, website_id) == ReviewState(second.review_id, withdrawn=True)


async def test_the_rejection_of_a_website_without_an_audit_result_has_none(
    db_conn: asyncpg.Connection,
) -> None:
    website_id = await _website(db_conn, score=None)

    result = await reject_website(
        db_conn, website_id, ["not_working"], None, None, *PIETER, NO_REVIEW
    )

    assert result is ReviewResult.STORED
    [review] = await _reviews(db_conn)
    assert (review["score"], review["audited_at"], review["audit_data"]) == (None, None, None)


async def test_rejecting_again_with_the_same_reasons_and_texts_stores_nothing(
    db_conn: asyncpg.Connection,
) -> None:
    website_id = await _website(db_conn)
    await reject_website(
        db_conn, website_id, ["fake", OTHER], "A builder", "Builds homes.", *PIETER, NO_REVIEW
    )
    state = await review_state(db_conn, website_id)
    before = await _reviews(db_conn)

    again = await reject_website(
        db_conn,
        website_id,
        [OTHER, "fake", "fake"],
        "  A builder\n",
        " Builds homes. ",
        *ANA,
        state,
    )

    assert again is ReviewResult.UNCHANGED
    assert await _reviews(db_conn) == before


async def test_rejecting_after_a_withdrawal_stores_a_new_review(
    db_conn: asyncpg.Connection,
) -> None:
    """The same reasons as the withdrawn rejection reject the website again."""
    website_id = await _website(db_conn)
    await reject_website(db_conn, website_id, ["fake"], None, None, *PIETER, NO_REVIEW)
    await withdraw_rejection(db_conn, website_id, *ANA, await review_state(db_conn, website_id))

    again = await reject_website(
        db_conn, website_id, ["fake"], None, None, *PIETER, await review_state(db_conn, website_id)
    )

    assert again is ReviewResult.STORED
    withdrawn, rejected = await _reviews(db_conn)
    assert withdrawn["withdrawn_by_name"] == ANA[1]
    assert (rejected["reasons"], rejected["withdrawn_at"]) == (["fake"], None)


async def test_an_other_reason_without_the_reason_other_is_not_stored(
    db_conn: asyncpg.Connection,
) -> None:
    """The form keeps the text of the reason "Other" when it is unticked."""
    website_id = await _website(db_conn)

    await reject_website(db_conn, website_id, ["fake"], "A builder", None, *PIETER, NO_REVIEW)

    [review] = await _reviews(db_conn)
    assert review["other_reason"] is None


async def _reject(conn: asyncpg.Connection, website_id: int, shown: ReviewState) -> object:
    return await reject_website(conn, website_id, ["low_quality"], None, None, *ANA, shown)


async def _withdraw(conn: asyncpg.Connection, website_id: int, shown: ReviewState) -> object:
    return await withdraw_rejection(conn, website_id, *ANA, shown)


async def _include(conn: asyncpg.Connection, website_id: int, shown: ReviewState) -> object:
    return await link_phorge_task(conn, website_id, 7, "PHID-TASK-7", *ANA, shown)


@pytest.mark.parametrize(
    ("action", "refused"),
    [
        (_reject, ReviewResult.REVIEWED_MEANWHILE),
        (_withdraw, ReviewResult.REVIEWED_MEANWHILE),
        (_include, False),
    ],
)
@pytest.mark.parametrize("withdrawn_meanwhile", [False, True])
async def test_an_action_with_an_outdated_review_state_stores_nothing(
    db_conn: asyncpg.Connection, action: Any, refused: object, withdrawn_meanwhile: bool
) -> None:
    """The page showed the first rejection; meanwhile a colleague changed it, or only
    withdrew it."""
    website_id = await _website(db_conn)
    await reject_website(db_conn, website_id, ["fake"], None, None, *PIETER, NO_REVIEW)
    shown = await review_state(db_conn, website_id)
    if withdrawn_meanwhile:
        await withdraw_rejection(db_conn, website_id, *PIETER, shown)
    else:
        await reject_website(db_conn, website_id, ["no_map"], None, None, *PIETER, shown)
    before = await _reviews(db_conn)

    assert await action(db_conn, website_id, shown) == refused

    assert await _reviews(db_conn) == before
    assert (
        await db_conn.fetchval("SELECT phorge_task_id FROM websites WHERE id = $1", website_id)
        is None
    )


async def test_an_action_of_a_page_that_showed_no_review_stores_nothing_after_one(
    db_conn: asyncpg.Connection,
) -> None:
    website_id = await _website(db_conn)
    await reject_website(db_conn, website_id, ["fake"], None, None, *PIETER, NO_REVIEW)
    before = await _reviews(db_conn)

    assert await _reject(db_conn, website_id, NO_REVIEW) is ReviewResult.REVIEWED_MEANWHILE
    assert await _withdraw(db_conn, website_id, NO_REVIEW) is ReviewResult.REVIEWED_MEANWHILE
    assert await _include(db_conn, website_id, NO_REVIEW) is False

    assert await _reviews(db_conn) == before


async def test_a_rejected_website_is_not_linked(db_conn: asyncpg.Connection) -> None:
    website_id = await _website(db_conn)
    await reject_website(db_conn, website_id, ["fake"], None, None, *PIETER, NO_REVIEW)
    rejected = await review_state(db_conn, website_id)

    assert await _include(db_conn, website_id, rejected) is False
    assert len(await _reviews(db_conn)) == 1

    await withdraw_rejection(db_conn, website_id, *PIETER, rejected)
    withdrawn = await review_state(db_conn, website_id)
    assert await _include(db_conn, website_id, withdrawn) is True
    assert [r["outcome"] for r in await _reviews(db_conn)] == ["rejected", "included"]


@pytest.mark.parametrize("reviewed_before", [False, True])
async def test_a_website_with_a_phorge_task_is_not_rejected(
    db_conn: asyncpg.Connection, reviewed_before: bool
) -> None:
    """Also a website linked before reviews were recorded, which has no review."""
    website_id = await _website(db_conn)
    if reviewed_before:
        assert await _include(db_conn, website_id, NO_REVIEW)
    else:
        await db_conn.execute(
            "UPDATE websites SET phorge_task_id = 7, phorge_task_phid = 'PHID-TASK-7'"
            " WHERE id = $1",
            website_id,
        )
    before = await _reviews(db_conn)

    result = await _reject(db_conn, website_id, await review_state(db_conn, website_id))

    assert result is ReviewResult.REVIEWED_MEANWHILE
    assert await _reviews(db_conn) == before


async def test_withdrawing_a_website_that_is_not_rejected_stores_nothing(
    db_conn: asyncpg.Connection,
) -> None:
    website_id = await _website(db_conn)
    assert await _withdraw(db_conn, website_id, NO_REVIEW) is ReviewResult.UNCHANGED

    await reject_website(db_conn, website_id, ["fake"], None, None, *PIETER, NO_REVIEW)
    await withdraw_rejection(db_conn, website_id, *PIETER, await review_state(db_conn, website_id))
    before = await _reviews(db_conn)

    withdrawn = await review_state(db_conn, website_id)
    assert await _withdraw(db_conn, website_id, withdrawn) is ReviewResult.UNCHANGED
    assert await _reviews(db_conn) == before


async def test_an_action_on_a_missing_website_stores_nothing(db_conn: asyncpg.Connection) -> None:
    assert await _reject(db_conn, 999999, NO_REVIEW) is ReviewResult.WEBSITE_GONE
    assert await _withdraw(db_conn, 999999, NO_REVIEW) is ReviewResult.WEBSITE_GONE
    assert await _reviews(db_conn) == []


@pytest.mark.parametrize(
    ("reasons", "other_reason"),
    [
        ([], None),
        (["fake", "spam"], None),
        ([OTHER], None),
        ([OTHER], " \n "),
    ],
)
async def test_an_invalid_rejection_raises_before_the_database_is_used(
    postgres_dsn: str, reasons: list[str], other_reason: str | None
) -> None:
    closed = await asyncpg.connect(dsn=postgres_dsn)
    await closed.close()

    with pytest.raises(ValueError):
        await reject_website(closed, 1, reasons, other_reason, None, *PIETER, NO_REVIEW)


async def _wait_until_blocked(conn: asyncpg.Connection, waiting: int, holder: int) -> None:
    """Wait until the backend *waiting* waits for a lock that the backend *holder* holds."""
    for _ in range(1000):
        if await conn.fetchval("SELECT $2::int = ANY(pg_blocking_pids($1))", waiting, holder):
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"backend {waiting} does not wait for backend {holder}")


async def test_a_rejection_wins_over_an_inclusion_that_waits_for_it(
    fresh_db: asyncpg.Connection,
) -> None:
    """Pieter rejects the website while Ana, who saw it without a review, includes it."""
    website_id = await _website(fresh_db)
    other = await asyncpg.connect(dsn=settings.dsn)
    try:
        rejecting = fresh_db.transaction()
        await rejecting.start()
        rejected = await reject_website(
            fresh_db, website_id, ["fake"], None, None, *PIETER, NO_REVIEW
        )
        assert rejected is ReviewResult.STORED
        including = asyncio.create_task(_include(other, website_id, NO_REVIEW))
        await _wait_until_blocked(fresh_db, other.get_server_pid(), fresh_db.get_server_pid())
        await rejecting.commit()
        linked = await including
    finally:
        await other.close()

    assert linked is False
    assert [(r["outcome"], r["reviewer_name"]) for r in await _reviews(fresh_db)] == [
        ("rejected", PIETER[1])
    ]
    assert (
        await fresh_db.fetchval("SELECT phorge_task_id FROM websites WHERE id = $1", website_id)
        is None
    )


async def test_an_inclusion_wins_over_a_rejection_that_waits_for_it(
    fresh_db: asyncpg.Connection,
) -> None:
    website_id = await _website(fresh_db)
    other = await asyncpg.connect(dsn=settings.dsn)
    try:
        including = fresh_db.transaction()
        await including.start()
        assert await link_phorge_task(fresh_db, website_id, 7, "PHID-TASK-7", *PIETER, NO_REVIEW)
        rejecting = asyncio.create_task(_reject(other, website_id, NO_REVIEW))
        await _wait_until_blocked(fresh_db, other.get_server_pid(), fresh_db.get_server_pid())
        await including.commit()
        rejected = await rejecting
    finally:
        await other.close()

    assert rejected is ReviewResult.REVIEWED_MEANWHILE
    assert [(r["outcome"], r["reviewer_name"]) for r in await _reviews(fresh_db)] == [
        ("included", PIETER[1])
    ]


@pytest.mark.parametrize(
    ("state", "text"),
    [
        (NO_REVIEW, "none"),
        (ReviewState(17), "17"),
        (ReviewState(17, withdrawn=True), "17-withdrawn"),
    ],
)
def test_a_review_state_has_a_text_form(state: ReviewState, text: str) -> None:
    assert str(state) == text
    assert ReviewState.parse(text) == state


@pytest.mark.parametrize("text", ["", "None", "17-", "-withdrawn", "17-gone", "x", "1.5", "١٧"])
def test_a_text_that_is_no_review_state_is_refused(text: str) -> None:
    with pytest.raises(ValueError):
        ReviewState.parse(text)


def test_no_review_is_not_withdrawn() -> None:
    with pytest.raises(ValueError):
        ReviewState(None, withdrawn=True)


def test_the_reasons_are_in_the_order_of_their_groups() -> None:
    assert REASON_CODES == (
        "not_an_agency",
        "commercial_only",
        "fake",
        "few_properties",
        "no_map",
        "no_structured_data",
        "low_quality",
        "blocks_visits",
        "not_working",
        OTHER,
    )
    assert [g.label for g in REASON_GROUPS] == [
        "The business",
        "Its properties",
        "The website",
        "",
    ]
    assert [r.label for r in REASONS][:3] == [
        "Not a real estate agency",
        "Commercial property only",
        "Fake",
    ]


def test_the_labels_of_the_reasons_show_other_by_its_text() -> None:
    assert reason_labels(["no_map", "low_quality"], None) == [
        "No map on the property pages",
        "Low quality",
    ]
    assert reason_labels(["fake", OTHER], "A parked domain") == ["Fake", "A parked domain"]


async def test_the_latest_review_names_who_withdrew_it_else_its_reviewer(
    db_conn: asyncpg.Connection,
) -> None:
    website_id = await _website(db_conn)
    assert (await latest_review(db_conn, website_id)).reviewed_by is None

    await reject_website(db_conn, website_id, ["fake"], None, None, *PIETER, NO_REVIEW)
    rejected = await latest_review(db_conn, website_id)
    assert rejected.reviewed_by == PIETER[1]
    assert rejected.latest is not None
    assert (rejected.latest["score"], rejected.latest["reasons"]) == (65, ["fake"])

    await withdraw_rejection(db_conn, website_id, *ANA, rejected.state)
    assert (await latest_review(db_conn, website_id)).reviewed_by == ANA[1]


async def test_the_reviews_of_a_website_are_listed_the_latest_first(
    db_conn: asyncpg.Connection,
) -> None:
    """Every review of the website, by ``id``, with the columns of the latest review;
    the reviews of another website are left out."""
    website_id = await _website(db_conn)
    assert await website_reviews(db_conn, website_id) == []
    await reject_website(db_conn, website_id, ["fake"], None, None, *PIETER, NO_REVIEW)
    first = await review_state(db_conn, website_id)
    await reject_website(db_conn, website_id, ["no_map"], None, "A note", *ANA, first)
    second = await review_state(db_conn, website_id)
    await withdraw_rejection(db_conn, website_id, *PIETER, second)
    other = await record_place(
        db_conn, Place(source="overture", source_id="b", url="https://other-agency.es/", name="B")
    )
    assert other is not None
    await reject_website(db_conn, other.website_id, ["fake"], None, None, *ANA, NO_REVIEW)

    reviews = await website_reviews(db_conn, website_id)

    assert [r["id"] for r in reviews] == [second.review_id, first.review_id]
    assert [(r["reviewer_name"], r["reasons"], r["note"]) for r in reviews] == [
        (ANA[1], ["no_map"], "A note"),
        (PIETER[1], ["fake"], None),
    ]
    assert [r["withdrawn_by_name"] for r in reviews] == [PIETER[1], None]
    latest = (await latest_review(db_conn, website_id)).latest
    assert latest is not None
    assert dict(reviews[0]) == dict(latest)


async def test_the_codes_are_those_that_the_constraint_accepts(
    db_conn: asyncpg.Connection,
) -> None:
    definition = await db_conn.fetchval(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint"
        " WHERE conname = 'website_reviews_reasons_check'"
    )
    _, _, accepted = definition.partition("ARRAY[")
    assert re.findall(r"'(\w+)'::text", accepted) == list(REASON_CODES)

    website_id = await _website(db_conn)
    await db_conn.execute(
        "INSERT INTO website_reviews"
        " (website_id, outcome, reviewer_phid, reviewer_name, reasons, other_reason)"
        " VALUES ($1, 'rejected', $2, $3, $4, 'A builder')",
        website_id,
        *PIETER,
        list(REASON_CODES),
    )

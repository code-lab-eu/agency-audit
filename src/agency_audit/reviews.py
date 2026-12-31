"""Reviews of a website: who included or rejected it, why, and when.

A review is a row of ``website_reviews`` (migrations 028, 030 and 031).  A
reviewer includes a website by linking it to its Phorge scraping task
(:func:`agency_audit.places.link_phorge_task`), or rejects it for one or more
of the reasons of :data:`REASON_GROUPS` (:func:`reject_website`).

* The **latest review** of a website is the one with the highest ``id``.  Two
  reviews of one website are stored under a lock on its row, so their ``id``
  gives their order; ``reviewed_at`` does not, because its default is the start
  of the transaction, and a transaction that waited for another one stores an
  earlier date with a higher ``id``.
* A website is **rejected** when its latest review is a rejection that is not
  withdrawn.  A changed rejection is a new row; the older row stays as it was.
  A withdrawn rejection keeps its row, with who withdrew it and when
  (:func:`withdraw_rejection`).
* The **review state** of a website (:class:`ReviewState`) is the ``id`` of its
  latest review and whether that review is withdrawn, or no review.  A page
  shows a website in one review state and sends it back with an action; the
  action writes only when the state is unchanged, so that two people who
  review the same website at the same time cannot overwrite each other.

Lock order: an action on the reviews of a website holds
``website_identity_overrides`` in SHARE mode, so that no rebuild deletes the
website meanwhile (see the module docstring of :mod:`agency_audit.places`),
then the row of the website ``FOR UPDATE`` (:func:`lock_website`).
"""

from __future__ import annotations

import enum
from collections.abc import Iterable
from dataclasses import dataclass

import asyncpg


@dataclass(frozen=True)
class Reason:
    """A reason of a rejection: its ``code`` in ``website_reviews.reasons`` and the
    ``label`` that the dashboard shows."""

    code: str
    label: str


@dataclass(frozen=True)
class ReasonGroup:
    """The reasons about one part of a website, under the ``label`` of the group."""

    label: str
    reasons: tuple[Reason, ...]


OTHER = "other"
"""The code of the reason whose text the reviewer writes (``other_reason``)."""

REASON_GROUPS: tuple[ReasonGroup, ...] = (
    ReasonGroup(
        "The business",
        (
            Reason("not_an_agency", "Not a real estate agency"),
            Reason("commercial_only", "Commercial property only"),
            Reason("fake", "Fake"),
        ),
    ),
    ReasonGroup(
        "Its properties",
        (
            Reason("few_properties", "No or too few properties"),
            Reason("no_map", "No map on the property pages"),
            Reason("no_structured_data", "No structured data"),
        ),
    ),
    ReasonGroup(
        "The website",
        (
            Reason("low_quality", "Low quality"),
            Reason("blocks_visits", "Blocks automated visits"),
            Reason("not_working", "Website does not work"),
        ),
    ),
    ReasonGroup("", (Reason(OTHER, "Other"),)),
)
"""The reasons of a rejection in their groups, in the order of the form: the one
place in Python that names them.  The reason ``other`` stands alone, in a group
without a label.  ``website_reviews_reasons_check`` (migration 031) accepts
these codes."""

REASONS: tuple[Reason, ...] = tuple(r for g in REASON_GROUPS for r in g.reasons)
"""Every reason, in the order of :data:`REASON_GROUPS`."""

REASON_CODES: tuple[str, ...] = tuple(r.code for r in REASONS)
"""The codes of :data:`REASONS`, in their order."""

_LABELS: dict[str, str] = {r.code: r.label for r in REASONS}


def reason_labels(reasons: Iterable[str], other_reason: str | None) -> list[str]:
    """The labels of the *reasons* of a rejection, in their order, as the dashboard
    shows them: the reason ``other`` by its text, *other_reason*."""
    return [
        (other_reason or _LABELS[OTHER]) if code == OTHER else _LABELS[code] for code in reasons
    ]


@dataclass(frozen=True)
class ReviewState:
    """The latest review of a website as a page showed it.

    ``review_id`` is the ``id`` of the latest review, ``None`` when the website
    has none; ``withdrawn`` tells whether that review is a withdrawn rejection.
    The text form, which a page sends back, is ``none``, ``17`` or
    ``17-withdrawn`` (:meth:`parse`).
    """

    review_id: int | None
    withdrawn: bool = False

    def __post_init__(self) -> None:
        if self.review_id is None and self.withdrawn:
            raise ValueError("Without a review, nothing is withdrawn")

    def __str__(self) -> str:
        if self.review_id is None:
            return "none"
        return f"{self.review_id}-withdrawn" if self.withdrawn else str(self.review_id)

    @classmethod
    def parse(cls, text: str) -> ReviewState:
        """The review state of the text form *text*, as :meth:`__str__` writes it.

        Raises:
            ValueError: *text* is not a text form of a review state.
        """
        if text == "none":
            return NO_REVIEW
        number, withdrawn, rest = text.partition("-")
        if not number.isascii() or not number.isdigit() or rest not in ("", "withdrawn"):
            raise ValueError(f"Not a review state: {text!r}")
        if withdrawn and not rest:
            raise ValueError(f"Not a review state: {text!r}")
        return cls(int(number), withdrawn=bool(rest))


NO_REVIEW = ReviewState(None)
"""The review state of a website without a review."""


class ReviewResult(enum.Enum):
    """What an action on the reviews of a website did."""

    STORED = "stored"
    """The action was stored."""
    UNCHANGED = "unchanged"
    """Nothing to change: the website was already in the state the action asks for."""
    REVIEWED_MEANWHILE = "reviewed_meanwhile"
    """The review state is not the one the page showed, or the website was included
    (it has a Phorge task): nothing was stored."""
    WEBSITE_GONE = "website_gone"
    """The website does not exist (any more): nothing was stored."""


def _state(latest: asyncpg.Record | None) -> ReviewState:
    """The review state of a website whose latest review is *latest*."""
    if latest is None:
        return NO_REVIEW
    return ReviewState(latest["id"], withdrawn=latest["withdrawn_at"] is not None)


_REVIEWS = """
    SELECT id, outcome, reviewer_name, reviewed_at, reasons, other_reason, note,
           score, audited_at, withdrawn_at, withdrawn_by_name
    FROM website_reviews WHERE website_id = $1
    ORDER BY id DESC
"""
"""The reviews of the website ``$1``, the latest first, with the columns that
:class:`LatestReview` names."""


async def _latest_review(conn: asyncpg.Connection, website_id: int) -> asyncpg.Record | None:
    row: asyncpg.Record | None = await conn.fetchrow(f"{_REVIEWS} LIMIT 1", website_id)
    return row


async def website_reviews(conn: asyncpg.Connection, website_id: int) -> list[asyncpg.Record]:
    """Every review of the website *website_id*, the latest first (highest ``id``),
    without a lock: what a page shows.  Each holds the columns of
    :attr:`LatestReview.latest`."""
    rows: list[asyncpg.Record] = await conn.fetch(_REVIEWS, website_id)
    return rows


@dataclass(frozen=True)
class LatestReview:
    """The latest review of a website (``latest``, ``None`` without a review).

    ``latest`` holds the ``id``, ``outcome``, ``reviewer_name``, ``reviewed_at``,
    ``reasons``, ``other_reason``, ``note``, ``score``, ``audited_at``,
    ``withdrawn_at`` and ``withdrawn_by_name`` of the review.
    """

    latest: asyncpg.Record | None

    @property
    def state(self) -> ReviewState:
        """The review state of the website."""
        return _state(self.latest)

    @property
    def rejected(self) -> bool:
        """Whether the latest review is a rejection that is not withdrawn."""
        return (
            self.latest is not None
            and self.latest["outcome"] == "rejected"
            and self.latest["withdrawn_at"] is None
        )

    @property
    def reviewed_by(self) -> str | None:
        """The name of the person who acted last on the reviews of the website: who
        withdrew the latest review, else its reviewer; ``None`` without a review."""
        if self.latest is None:
            return None
        name: str = self.latest["withdrawn_by_name"] or self.latest["reviewer_name"]
        return name


async def latest_review(conn: asyncpg.Connection, website_id: int) -> LatestReview:
    """The latest review of the website *website_id*, without a lock: what a page shows."""
    return LatestReview(await _latest_review(conn, website_id))


async def review_state(conn: asyncpg.Connection, website_id: int) -> ReviewState:
    """The review state of the website *website_id*, without a lock: what a page shows."""
    return (await latest_review(conn, website_id)).state


@dataclass(frozen=True)
class LockedWebsite(LatestReview):
    """A website locked by :func:`lock_website`: its latest review and its Phorge task."""

    phorge_task_id: int | None


async def lock_website(conn: asyncpg.Connection, website_id: int) -> LockedWebsite | None:
    """Lock the website *website_id* against other reviews until the transaction ends.

    Holds ``website_identity_overrides`` in SHARE mode, then the row of the
    website ``FOR UPDATE``, and reads its latest review.  Call it in a
    transaction, before an action on the reviews of the website.

    Returns:
        The website, ``None`` when it does not exist.
    """
    await conn.execute("LOCK TABLE website_identity_overrides IN SHARE MODE")
    website = await conn.fetchrow(
        "SELECT phorge_task_id FROM websites WHERE id = $1 FOR UPDATE", website_id
    )
    if website is None:
        return None
    return LockedWebsite(
        latest=await _latest_review(conn, website_id),
        phorge_task_id=website["phorge_task_id"],
    )


def _text(value: str | None) -> str | None:
    """*value* stripped, ``None`` when nothing is left."""
    if value is None:
        return None
    return value.strip() or None


def _rejection(
    reasons: Iterable[str], other_reason: str | None, note: str | None
) -> tuple[list[str], str | None, str | None]:
    """The reasons, other reason and note of a rejection as they are stored.

    The reasons in the order of :data:`REASON_CODES`, each once; the texts
    stripped, ``None`` when empty; the other reason only with the reason
    ``other``.

    Raises:
        ValueError: no reason, an unknown code, or ``other`` without a text.
    """
    given = set(reasons)
    if not given:
        raise ValueError("A rejection needs at least one reason")
    unknown = given.difference(REASON_CODES)
    if unknown:
        raise ValueError(f"Unknown reasons: {', '.join(sorted(unknown))}")
    other = _text(other_reason) if OTHER in given else None
    if OTHER in given and other is None:
        raise ValueError("The reason 'other' needs a text")
    return [c for c in REASON_CODES if c in given], other, _text(note)


async def reject_website(
    conn: asyncpg.Connection,
    website_id: int,
    reasons: Iterable[str],
    other_reason: str | None,
    note: str | None,
    reviewer_phid: str,
    reviewer_name: str,
    shown: ReviewState,
) -> ReviewResult:
    """Reject the website *website_id*, or change its rejection, in one transaction.

    The rejection of the reviewer, with the Phorge *reviewer_phid* and the
    *reviewer_name* shown on the dashboard, is a new review, stored only when
    the review state of the website is still *shown*, the state that the page
    showed, and the website has no Phorge task.  It keeps the score, the date
    and the data of the last audit of the website, as
    :func:`agency_audit.places.link_phorge_task` does: all three NULL when the
    website has no audit result.

    The reasons are stored in the order of :data:`REASON_CODES`, each once; the
    texts are stripped, an empty note is stored as NULL, and *other_reason* is
    stored only with the reason ``other``.  Rejecting a rejected website with
    the same reasons, other reason and note stores nothing.

    Raises:
        ValueError: no reason, an unknown code, or ``other`` without a text;
            raised before the database is used.
    """
    codes, other, note = _rejection(reasons, other_reason, note)
    async with conn.transaction():
        website = await lock_website(conn, website_id)
        if website is None:
            return ReviewResult.WEBSITE_GONE
        if website.state != shown or website.phorge_task_id is not None:
            return ReviewResult.REVIEWED_MEANWHILE
        latest = website.latest
        if website.rejected and latest is not None:
            stored = (list(latest["reasons"]), latest["other_reason"], latest["note"])
            if stored == (codes, other, note):
                return ReviewResult.UNCHANGED
        await conn.execute(
            """
            INSERT INTO website_reviews
                (website_id, outcome, reviewer_phid, reviewer_name,
                 reasons, other_reason, note, score, audited_at, audit_data)
            SELECT id, 'rejected', $2, $3, $4, $5, $6,
                   CASE WHEN last_audited_at IS NOT NULL THEN score END,
                   last_audited_at,
                   CASE WHEN last_audited_at IS NOT NULL THEN audit_data END
            FROM websites WHERE id = $1
            """,
            website_id,
            reviewer_phid,
            reviewer_name,
            codes,
            other,
            note,
        )
    return ReviewResult.STORED


async def withdraw_rejection(
    conn: asyncpg.Connection,
    website_id: int,
    phid: str,
    name: str,
    shown: ReviewState,
) -> ReviewResult:
    """Withdraw the rejection of the website *website_id*, in one transaction.

    The latest review keeps its row and gets the date, the Phorge *phid* and the
    *name* of the person who withdrew it, only when the review state of the
    website is still *shown*, the state that the page showed.  A website that is
    not rejected has nothing to withdraw.
    """
    async with conn.transaction():
        website = await lock_website(conn, website_id)
        if website is None:
            return ReviewResult.WEBSITE_GONE
        if website.state != shown:
            return ReviewResult.REVIEWED_MEANWHILE
        if not website.rejected:
            return ReviewResult.UNCHANGED
        await conn.execute(
            """
            UPDATE website_reviews
            SET withdrawn_at = now(), withdrawn_by_phid = $2, withdrawn_by_name = $3
            WHERE id = $1
            """,
            website.state.review_id,
            phid,
            name,
        )
    return ReviewResult.STORED

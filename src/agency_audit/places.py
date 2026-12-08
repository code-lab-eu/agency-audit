"""Place records: one ``places`` row per (source, source id).

A discovery source (Overture Maps Places, OpenStreetMap, and the Google Places
pipeline until it is removed) delivers place records with its own ids.  A place
belongs to the website whose ``url_key`` it carries (:func:`agency_audit.urls.website_key`
of the place URL and the country of its city); the ``websites`` row holds the
identity and the audit.  A place keeps its own URL, e.g. a branch page, while
its website is the registrable domain, with the home page of a place host as
its URL (:func:`agency_audit.urls.website_url`).  A place whose URL is on an excluded
domain (a portal or a social network) is not recorded.

The cities of a website are the cities of its active places (the
``website_cities`` view); its display name, phone and address come from its
active place with the highest confidence, OpenStreetMap records last (the
``website_place`` view).

Websites are derived from places: :func:`rebuild_websites` recomputes the keys
when the identity rules change and rebuilds the websites from the places,
keeping each website's link to its Phorge scraping task.  The rules are the
rows of ``website_identity_overrides``; :func:`add_identity_override` and
:func:`remove_identity_override` change them and rebuild the websites.

Lock order: a transaction that changes the overrides or rebuilds the websites
holds ``website_identity_overrides`` in SHARE ROW EXCLUSIVE mode, and
:func:`record_place` and :func:`link_phorge_task` hold it in SHARE mode.
Recording places goes on in parallel, a rebuild waits for the places being
recorded, and a place is recorded before a rule change and its rebuild or after
them, by the new rules.  A Phorge task is linked before a rebuild, which then
keeps the website, or after it, to a website that still exists.
"""

from __future__ import annotations

import json
import logging
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import asyncpg

from agency_audit.urls import (
    OVERRIDE_RULES,
    IdentityRules,
    is_excluded,
    is_home_host,
    load_identity_rules,
    override_domain,
    website_key,
    website_url,
)

logger = logging.getLogger(__name__)

PLACE_SOURCES = ("overture", "osm", "google")
"""The values of ``places.source``, as its CHECK constraint allows them."""


@dataclass(frozen=True)
class Place:
    """A place record as a source delivers it.

    ``url`` is the URL as the source gives it, e.g. the branch URL
    ``https://www.redpiso.es/oficina/madrid-retiro``; ``raw`` is the source record.
    """

    source: str
    source_id: str
    url: str
    name: str | None = None
    address: str | None = None
    phone: str | None = None
    lat: float | None = None
    lng: float | None = None
    confidence: float | None = None
    city_id: int | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RecordedPlace:
    """The rows :func:`record_place` wrote."""

    place_id: int
    website_id: int
    website_created: bool


async def record_place(conn: asyncpg.Connection, place: Place) -> RecordedPlace | None:
    """Store a place and make sure its website exists.

    A place seen before is updated with the new record, marked seen now and
    active again; it keeps the city it was first recorded with, so a place
    found by the searches of two cities stays in the first one.  A website is
    created, with the place name as its label and the home page of the place
    host as its URL, when no website has the ``url_key`` of the place: the key
    of its URL for the country of its city.  A website whose URL is on a branch
    subdomain takes the home page of a place on the registrable domain itself.

    The key, the URL and the exclusion follow the identity overrides stored now.

    Returns:
        The rows written, or ``None`` when the place URL is on an excluded
        domain (:func:`agency_audit.urls.is_excluded`): such a place and its
        website are left out.

    Raises:
        ValueError: The source is not one of :data:`PLACE_SOURCES`, or the
            source id is empty.
    """
    if place.source not in PLACE_SOURCES:
        raise ValueError(f"unknown place source: {place.source!r}")
    if not place.source_id:
        raise ValueError("empty place source id")

    async with conn.transaction():
        await conn.execute("LOCK TABLE website_identity_overrides IN SHARE MODE")
        rules = await load_identity_rules(conn)
        if is_excluded(place.url, rules=rules):
            return None
        # The city of a place seen before stays the one it was first recorded with.
        country: str | None = await conn.fetchval(
            """
            SELECT country FROM cities
            WHERE id = coalesce(
                (SELECT city_id FROM places WHERE source = $1 AND source_id = $2), $3
            )
            """,
            place.source,
            place.source_id,
            place.city_id,
        )
        url_key = website_key(place.url, country, rules=rules)
        place_id: int = await conn.fetchval(
            """
            INSERT INTO places (source, source_id, url, url_key, name, address, phone,
                                lat, lng, confidence, city_id, raw)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12::jsonb)
            ON CONFLICT (source, source_id) DO UPDATE SET
                url        = EXCLUDED.url,
                url_key    = EXCLUDED.url_key,
                name       = EXCLUDED.name,
                address    = EXCLUDED.address,
                phone      = EXCLUDED.phone,
                lat        = EXCLUDED.lat,
                lng        = EXCLUDED.lng,
                confidence = EXCLUDED.confidence,
                city_id    = coalesce(places.city_id, EXCLUDED.city_id),
                raw        = EXCLUDED.raw,
                last_seen  = now(),
                retired_at = NULL
            RETURNING id
            """,
            place.source,
            place.source_id,
            place.url,
            url_key,
            place.name,
            place.address,
            place.phone,
            place.lat,
            place.lng,
            place.confidence,
            place.city_id,
            json.dumps(dict(place.raw), default=str),
        )
        website_id: int | None = await conn.fetchval(
            """
            INSERT INTO websites (url, url_key, label)
            VALUES ($1, $2, $3)
            ON CONFLICT (url_key) DO NOTHING
            RETURNING id
            """,
            website_url(place.url, rules=rules),
            url_key,
            place.name,
        )
        created = website_id is not None
        if website_id is None:
            website = await conn.fetchrow(
                "SELECT id, url FROM websites WHERE url_key = $1", url_key
            )
            assert website is not None
            website_id = website["id"]
            if is_home_host(place.url) and not is_home_host(website["url"]):
                await conn.execute(
                    "UPDATE websites SET url = $2 WHERE id = $1",
                    website_id,
                    website_url(place.url, rules=rules),
                )
    assert website_id is not None
    return RecordedPlace(place_id=place_id, website_id=website_id, website_created=created)


@dataclass(frozen=True)
class RebuildResult:
    """The rows :func:`rebuild_websites` changed.

    *phorge_tasks_lost* holds the ids of the Phorge tasks whose website was
    deleted, counted in *websites_deleted*: the task links to a website that is
    gone, so a person has to close or relink it.
    """

    places_rekeyed: int
    places_deleted: int
    websites_moved: int
    websites_deleted: int
    websites_created: int
    phorge_tasks_lost: tuple[int, ...] = ()


def _home_page(urls: Sequence[str], rules: IdentityRules) -> str:
    """The URL of a website with place URLs *urls*, as :func:`record_place` sets it.

    The home page of the first URL on the registrable domain itself, else of the first URL.
    """
    home: str = website_url(next((u for u in urls if is_home_host(u)), urls[0]), rules=rules)
    return home


async def _lock_identity_overrides(conn: asyncpg.Connection) -> None:
    """Hold the overrides against other changes, rebuilds and place records until commit."""
    await conn.execute("LOCK TABLE website_identity_overrides IN SHARE ROW EXCLUSIVE MODE")


async def rebuild_websites(conn: asyncpg.Connection) -> RebuildResult:
    """Make places and websites follow the website identity rules in force now.

    The key of a place depends on the overrides in ``website_identity_overrides``
    and on the Public Suffix List snapshot of ``tldextract``.  This recomputes the key of every
    place, deletes the places on an excluded domain, deletes the websites whose
    key no place has, with their audits, and creates the websites of the keys
    without one, as :func:`record_place` creates them.  A website whose key
    is unchanged stays as it is.  Nothing of a deleted website is carried over:
    discovery and audits regenerate all of it.

    The exception is the link to a Phorge scraping task, a person's decision
    that nothing regenerates.  A website with a task keeps its row, and so its
    id, which the task description links to: it takes the new key most of its
    places have, the home page of that key as its URL, and waits for a new
    audit.  A website without a task that holds that key gives way.  When the
    key is taken by another website with a task, one whose key is unchanged or
    one with a lower task id, or when no place of the website is left, the
    website is deleted, a warning names its task and the result lists it
    (:attr:`RebuildResult.phorge_tasks_lost`).
    """
    async with conn.transaction():
        await _lock_identity_overrides(conn)
        rules = await load_identity_rules(conn)
        places = await conn.fetch(
            """
            SELECT p.id, p.url, p.url_key, p.name, c.country
            FROM places p
            LEFT JOIN cities c ON c.id = p.city_id
            WHERE p.url IS NOT NULL
            ORDER BY p.id
            """
        )
        excluded: list[int] = []
        rekeyed: dict[int, str] = {}
        by_key: dict[str, list[asyncpg.Record]] = defaultdict(list)
        new_keys: dict[str | None, Counter[str]] = defaultdict(Counter)
        for place in places:
            if is_excluded(place["url"], rules=rules):
                excluded.append(place["id"])
                continue
            key = website_key(place["url"], place["country"], rules=rules)
            if key != place["url_key"]:
                rekeyed[place["id"]] = key
            by_key[key].append(place)
            new_keys[place["url_key"]][key] += 1

        moves, tasks_lost = await _move_linked_websites(conn, by_key, new_keys, rules)

        await conn.execute("DELETE FROM places WHERE id = ANY($1::int[])", excluded)
        await conn.execute(
            """
            UPDATE places p SET url_key = k.url_key
            FROM unnest($1::int[], $2::text[]) AS k(id, url_key)
            WHERE p.id = k.id
            """,
            list(rekeyed),
            list(rekeyed.values()),
        )
        websites_deleted: int = await conn.fetchval(
            """
            WITH deleted AS (
                DELETE FROM websites w
                WHERE NOT EXISTS (SELECT 1 FROM places p WHERE p.url_key = w.url_key)
                RETURNING 1
            )
            SELECT count(*) FROM deleted
            """
        )
        existing = {r["url_key"] for r in await conn.fetch("SELECT url_key FROM websites")}
        created = [
            (_home_page([p["url"] for p in group], rules), key, group[0]["name"])
            for key, group in by_key.items()
            if key not in existing
        ]
        await conn.executemany(
            "INSERT INTO websites (url, url_key, label) VALUES ($1, $2, $3)", created
        )
    return RebuildResult(
        places_rekeyed=len(rekeyed),
        places_deleted=len(excluded),
        websites_moved=moves,
        websites_deleted=websites_deleted,
        websites_created=len(created),
        phorge_tasks_lost=tasks_lost,
    )


async def _move_linked_websites(
    conn: asyncpg.Connection,
    by_key: Mapping[str, Sequence[asyncpg.Record]],
    new_keys: Mapping[str | None, Counter[str]],
    rules: IdentityRules,
) -> tuple[int, tuple[int, ...]]:
    """Give each website with a Phorge task whose key changed the new key of its places.

    *by_key* holds the places of each new key, *new_keys* the new keys of the
    places of each old key.  Returns the number of websites moved and the ids
    of the tasks whose website is left to be deleted.
    """
    linked = await conn.fetch(
        "SELECT id, url, url_key, phorge_task_id FROM websites"
        " WHERE phorge_task_id IS NOT NULL ORDER BY phorge_task_id, id"
    )
    held = {w["url_key"] for w in linked if w["url_key"] in by_key}
    moves: dict[int, str] = {}
    lost: list[int] = []
    for website in linked:
        if website["url_key"] in by_key:
            continue
        counts = new_keys.get(website["url_key"])
        if not counts:
            logger.warning(
                "Website %d (%s) of Phorge task T%d has no place left and is deleted",
                website["id"],
                website["url"],
                website["phorge_task_id"],
            )
            lost.append(website["phorge_task_id"])
            continue
        key = min(counts, key=lambda k: (-counts[k], k))
        if key in held:
            logger.warning(
                "Website %d (%s) of Phorge task T%d becomes %s, which has another Phorge task;"
                " it is deleted: close the duplicate task in Phorge",
                website["id"],
                website["url"],
                website["phorge_task_id"],
                key,
            )
            lost.append(website["phorge_task_id"])
            continue
        held.add(key)
        moves[website["id"]] = key

    await conn.execute(
        "DELETE FROM websites WHERE url_key = ANY($1::text[]) AND phorge_task_id IS NULL",
        list(moves.values()),
    )
    await conn.execute(
        """
        UPDATE websites w
        SET url_key = m.url_key, url = m.url, audit_status = 'pending'
        FROM unnest($1::int[], $2::text[], $3::text[]) AS m(id, url_key, url)
        WHERE w.id = m.id
        """,
        list(moves),
        list(moves.values()),
        [_home_page([p["url"] for p in by_key[key]], rules) for key in moves.values()],
    )
    return len(moves), tuple(lost)


def _check_rule(rule: str) -> None:
    if rule not in OVERRIDE_RULES:
        raise ValueError(f"unknown identity override: {rule!r}")


async def add_identity_override(
    conn: asyncpg.Connection, rule: str, domain: str
) -> tuple[str, RebuildResult | None]:
    """Add *domain* to the identity override *rule* and rebuild the websites.

    *domain* may be a host or a URL: its registrable domain is stored, the one
    the rules match, e.g. ``https://www.sothebysrealty.com/es`` gives
    ``sothebysrealty.com`` (:func:`agency_audit.urls.override_domain`).

    Returns:
        The domain stored and what :func:`rebuild_websites` changed, or
        ``None`` when the domain was already listed in *rule*: nothing changed
        and the websites were not rebuilt.

    Raises:
        ValueError: *rule* is not one of :data:`agency_audit.urls.OVERRIDE_RULES`,
            *domain* has no registrable domain, or it is listed in another rule.
    """
    _check_rule(rule)
    stored = override_domain(domain)
    async with conn.transaction():
        await _lock_identity_overrides(conn)
        listed = await conn.fetchval(
            "SELECT rule FROM website_identity_overrides WHERE domain = $1", stored
        )
        if listed == rule:
            return stored, None
        if listed is not None:
            raise ValueError(f"{stored} is already listed in {listed}: remove it there first")
        await conn.execute(
            "INSERT INTO website_identity_overrides (rule, domain) VALUES ($1, $2)", rule, stored
        )
        rebuilt = await rebuild_websites(conn)
    logger.info("Identity override added: %s %s; %s", rule, stored, rebuilt)
    return stored, rebuilt


async def remove_identity_override(
    conn: asyncpg.Connection, rule: str, domain: str
) -> RebuildResult | None:
    """Remove *domain* from the identity override *rule* and rebuild the websites.

    *domain* is the domain as stored, in any case.

    Returns:
        What :func:`rebuild_websites` changed, or ``None`` when the domain was
        not listed: nothing changed and the websites were not rebuilt.

    Raises:
        ValueError: *rule* is not one of :data:`agency_audit.urls.OVERRIDE_RULES`.
    """
    _check_rule(rule)
    domain = domain.strip().lower()
    async with conn.transaction():
        await _lock_identity_overrides(conn)
        status = await conn.execute(
            "DELETE FROM website_identity_overrides WHERE rule = $1 AND domain = $2",
            rule,
            domain,
        )
        if status == "DELETE 0":
            return None
        rebuilt = await rebuild_websites(conn)
    logger.info("Identity override removed: %s %s; %s", rule, domain, rebuilt)
    return rebuilt


async def link_phorge_task(
    conn: asyncpg.Connection, website_id: int, task_id: int, task_phid: str
) -> bool:
    """Link the website *website_id* to its Phorge scraping task.

    A rebuild that runs at the same time either sees the link and keeps the
    website, or runs first and may delete it (see the lock order above).

    Returns:
        Whether the website still exists and was linked.
    """
    async with conn.transaction():
        await conn.execute("LOCK TABLE website_identity_overrides IN SHARE MODE")
        status = await conn.execute(
            "UPDATE websites SET phorge_task_id = $2, phorge_task_phid = $3 WHERE id = $1",
            website_id,
            task_id,
            task_phid,
        )
    return bool(status == "UPDATE 1")


async def log_found(
    conn: asyncpg.Connection, place: Place, recorded: RecordedPlace, search_query: str
) -> None:
    """Add the ``found`` row of a recorded place to ``discovery_log``; its agent is the source."""
    await conn.execute(
        """
        INSERT INTO discovery_log (city_id, website_id, place_id, agent, search_query, status)
        VALUES ($1, $2, $3, $4, $5, 'found')
        """,
        place.city_id,
        recorded.website_id,
        recorded.place_id,
        place.source,
        search_query,
    )

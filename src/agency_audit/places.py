"""Place records: one ``places`` row per (source, source id).

A discovery source (Overture Maps Places, OpenStreetMap) delivers place records
with its own ids.  A place belongs to the website whose ``url_key`` it carries
(:func:`agency_audit.urls.website_key` of the place URL and the country of its
city); the ``websites`` row holds the identity and the audit.  A place keeps
its own URL, e.g. a branch page, while its website is the registrable domain,
with the home page of a place host as its URL
(:func:`agency_audit.urls.website_url`).  A place whose URL is on an excluded
domain (a portal or a social network) is not recorded.

The cities of a website are the cities of its places (the ``website_cities``
view); its display name, phone and address come from its place with the
highest confidence, OpenStreetMap records last (the ``website_place`` view).

A source refreshes the places of a country at once (:func:`refresh_places`):
the places it found are upserted, those of the source and country it did not
find are deleted.  A place without a website is stored without one.

Websites are derived from places: :func:`rebuild_websites` recomputes the keys
when the identity rules change and rebuilds the websites from the places,
keeping each reviewed website: one with a Phorge scraping task or a review
(``website_reviews``).  The rules are the
rows of ``website_identity_overrides``; :func:`add_identity_override` and
:func:`remove_identity_override` change them and rebuild the websites.

Lock order: a transaction that changes the overrides, refreshes the places of
a country or rebuilds the websites holds ``website_identity_overrides`` in
SHARE ROW EXCLUSIVE mode, before it writes a place, and :func:`record_place`
and :func:`link_phorge_task` hold it in SHARE mode; :func:`link_phorge_task` and
the actions of :mod:`agency_audit.reviews` then lock the row of the website
``FOR UPDATE`` (:func:`agency_audit.reviews.lock_website`).
Recording places goes on in parallel, a rebuild waits for the places being
recorded, and a place is recorded before a rule change and its rebuild or after
them, by the new rules.  A Phorge task is linked, or a rejection stored, before
a rebuild, which then keeps the website, or after it, to a website that still
exists.  Of two
reviews of one website, the second waits for the first and sees it.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import asyncpg

from agency_audit.cities import locate, within
from agency_audit.config import settings
from agency_audit.reviews import ReviewState, lock_website
from agency_audit.urls import (
    OVERRIDE_RULES,
    IdentityRules,
    display_domain,
    is_excluded,
    is_home_host,
    load_identity_rules,
    override_domain,
    website_key,
    website_url,
)

logger = logging.getLogger(__name__)

PLACE_SOURCES = ("overture", "osm")
"""The values of ``places.source``, as its CHECK constraint allows them."""


@dataclass(frozen=True)
class Place:
    """A place record as a source delivers it.

    ``url`` is the URL as the source gives it, e.g. the branch URL
    ``https://www.redpiso.es/oficina/madrid-retiro``, ``None`` for a place
    without a website; ``country`` is the country the source found the place
    in, the country of its city when not given; ``raw`` is the source record.
    """

    source: str
    source_id: str
    url: str | None
    name: str | None = None
    address: str | None = None
    phone: str | None = None
    lat: float | None = None
    lng: float | None = None
    confidence: float | None = None
    city_id: int | None = None
    country: str | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)


def _check_source(source: str) -> None:
    """Raise ``ValueError`` when *source* is not one of :data:`PLACE_SOURCES`."""
    if source not in PLACE_SOURCES:
        raise ValueError(f"unknown place source: {source!r}")


@dataclass(frozen=True)
class RecordedPlace:
    """The rows :func:`record_place` wrote."""

    place_id: int
    website_id: int
    website_created: bool


async def record_place(conn: asyncpg.Connection, place: Place) -> RecordedPlace | None:
    """Store a place and make sure its website exists.

    A place seen before is updated with the new record and marked seen now;
    it keeps the city it was first recorded with, so a place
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
        ValueError: The source is not one of :data:`PLACE_SOURCES`, the source
            id is empty, or the place has no URL (:func:`refresh_places`
            stores such places).
    """
    _check_source(place.source)
    if not place.source_id:
        raise ValueError("empty place source id")
    if place.url is None:
        raise ValueError("place without a URL")

    async with conn.transaction():
        await conn.execute("LOCK TABLE website_identity_overrides IN SHARE MODE")
        rules = await load_identity_rules(conn)
        if is_excluded(place.url, rules=rules):
            return None
        # The city of a place seen before stays the one it was first recorded with.
        country: str | None = place.country or await conn.fetchval(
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
                                lat, lng, confidence, city_id, raw, country)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12::jsonb, $13)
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
                country    = EXCLUDED.country,
                last_seen  = now()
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
            country,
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
class PlaceRefresh:
    """What :func:`refresh_places` changed.

    ``outside`` counts the places left out as outside the area of the country
    (its ``area`` argument) or without coordinates.
    """

    created: int
    updated: int
    deleted: int
    websites: RebuildResult
    outside: int = 0


async def refresh_places(
    conn: asyncpg.Connection,
    source: str,
    country: str,
    places: Sequence[Place],
    *,
    area: bytes | None = None,
) -> PlaceRefresh:
    """Make the places of *source* in *country* the places of a complete refresh.

    Each place is upserted on ``(source, source_id)``: a new one gets
    ``first_seen``, every one ``last_seen`` now.  A place gets the city of the
    country whose area contains it, or the nearest one within 20 km
    (:func:`agency_audit.cities.locate`), none when no city is that near or
    it has no coordinates; its key is that of its URL for
    *country*.  When *area*, the area of *country* as WKB
    (``countries.geometry``), is given, *places* reach past its border, as an
    OpenStreetMap extract does: a place outside the area, or without
    coordinates, is left out.  A place without a URL is stored without a
    website; a place whose URL is on an excluded domain is left out.  The key
    and the exclusion follow the identity overrides stored now.

    The places of *source* in *country* that *places* does not hold are then
    deleted (AGENTS.md, "Data is disposable"), and the websites follow the
    places (:func:`rebuild_websites`): those left without places are deleted
    with their audits, unless they were reviewed, and those of new keys are
    created.  A reviewed website without a Phorge task, such as a rejected
    one, may lose its places and with them its cities.  A website with a
    Phorge task stays where it is listed: its last place in a city, or in the
    country when the place has no city, is not deleted.  Such a place keeps
    its ``last_seen``, so it is older than the refresh of its source and
    country (``place_refreshes.refreshed_at``), and goes once the website has
    another place there.  It all happens in one transaction, so a refresh that
    fails changes nothing.

    Raises:
        ValueError: *source* is not one of :data:`PLACE_SOURCES`; *places* is
            empty, or none is inside *area*: a read that found nothing is
            taken for a failed one; or the places to store are fewer than
            ``AGENCY_AUDIT_REFRESH_MIN_FOUND_RATIO`` of those *source* has in
            *country*: a faulty read would delete the rest, with their websites
            and audits.
    """
    _check_source(source)
    country = country.upper()
    if not places:
        raise ValueError(f"no {source} places found in {country}; nothing changed")

    by_id = {p.source_id: p for p in places}
    outside = 0
    if area is not None:
        inside = await asyncio.to_thread(
            within,
            [
                (n, p.lng, p.lat)
                for n, p in enumerate(by_id.values())
                if p.lng is not None and p.lat is not None
            ],
            area,
        )
        outside = len(by_id) - len(inside)
        by_id = {p.source_id: p for n, p in enumerate(by_id.values()) if n in inside}
        if outside:
            logger.info(
                "%d of the %d %s places of %s are outside it or have no coordinates; left out",
                outside,
                outside + len(by_id),
                source,
                country,
            )
        if not by_id:
            raise ValueError(f"no {source} places found inside {country}; nothing changed")
    areas = await conn.fetch(
        "SELECT id, geometry, division_class IS NOT NULL AS preferred FROM cities"
        " WHERE country = $1",
        country,
    )
    cities = await asyncio.to_thread(
        locate,
        [
            (n, p.lng, p.lat)
            for n, p in enumerate(by_id.values())
            if p.lng is not None and p.lat is not None
        ],
        [(a["id"], a["geometry"], a["preferred"]) for a in areas],
    )

    async with conn.transaction():
        await _lock_identity_overrides(conn)
        rules = await load_identity_rules(conn)
        records = [
            (
                p.source_id,
                p.url,
                website_key(p.url, country, rules=rules) if p.url is not None else None,
                p.name,
                p.address,
                p.phone,
                p.lat,
                p.lng,
                p.confidence,
                cities.get(n),
                json.dumps(dict(p.raw), default=str),
            )
            for n, p in enumerate(by_id.values())
            if p.url is None or not is_excluded(p.url, rules=rules)
        ]
        stored: int = await conn.fetchval(
            "SELECT count(*) FROM places WHERE source = $1 AND country = $2", source, country
        )
        if len(records) < settings.refresh_min_found_ratio * stored:
            raise ValueError(
                f"{source} found {len(records)} places in {country}, fewer than"
                f" {settings.refresh_min_found_ratio:.0%} of the {stored} stored; nothing changed"
            )
        await conn.execute(
            """
            CREATE TEMPORARY TABLE refreshed_places (
                source_id TEXT, url TEXT, url_key TEXT, name TEXT, address TEXT, phone TEXT,
                lat DOUBLE PRECISION, lng DOUBLE PRECISION, confidence DOUBLE PRECISION,
                city_id INTEGER, raw TEXT
            ) ON COMMIT DROP
            """
        )
        await conn.copy_records_to_table("refreshed_places", records=records)
        upserted = await conn.fetch(
            """
            INSERT INTO places (source, source_id, url, url_key, name, address, phone,
                                lat, lng, confidence, city_id, country, raw)
            SELECT $1, source_id, url, url_key, name, address, phone,
                   lat, lng, confidence, city_id, $2, raw::jsonb
            FROM refreshed_places
            ON CONFLICT (source, source_id) DO UPDATE SET
                url        = EXCLUDED.url,
                url_key    = EXCLUDED.url_key,
                name       = EXCLUDED.name,
                address    = EXCLUDED.address,
                phone      = EXCLUDED.phone,
                lat        = EXCLUDED.lat,
                lng        = EXCLUDED.lng,
                confidence = EXCLUDED.confidence,
                city_id    = EXCLUDED.city_id,
                country    = EXCLUDED.country,
                raw        = EXCLUDED.raw,
                last_seen  = now()
            RETURNING (xmax = 0) AS created
            """,
            source,
            country,
        )
        deleted = await conn.fetchval(
            """
            WITH deleted AS (
                DELETE FROM places p
                WHERE p.source = $1 AND p.country = $2
                  AND NOT EXISTS (SELECT 1 FROM refreshed_places r
                                  WHERE r.source_id = p.source_id)
                  -- The last place of a website with a Phorge task in its city,
                  -- or in the country when it has no city, stays: o is another
                  -- place of the website there that this refresh does not delete.
                  AND NOT (
                      EXISTS (SELECT 1 FROM websites w
                              WHERE w.url_key = p.url_key AND w.phorge_task_id IS NOT NULL)
                      AND NOT EXISTS (
                          SELECT 1 FROM places o
                          WHERE o.url_key = p.url_key AND o.id <> p.id
                            AND CASE WHEN p.city_id IS NULL THEN o.country = p.country
                                     ELSE o.city_id = p.city_id END
                            AND (o.source <> $1 OR o.country IS DISTINCT FROM $2
                                 OR EXISTS (SELECT 1 FROM refreshed_places r
                                            WHERE r.source_id = o.source_id))
                      )
                  )
                RETURNING 1
            )
            SELECT count(*) FROM deleted
            """,
            source,
            country,
        )
        # ON COMMIT DROP does not fire when the caller's transaction goes on.
        await conn.execute("DROP TABLE refreshed_places")
        websites = await rebuild_websites(conn)
    created = sum(1 for row in upserted if row["created"])
    return PlaceRefresh(
        created=created,
        updated=len(upserted) - created,
        deleted=int(deleted),
        websites=websites,
        outside=outside,
    )


@dataclass(frozen=True)
class RebuildResult:
    """The rows :func:`rebuild_websites` changed."""

    places_rekeyed: int
    places_deleted: int
    websites_moved: int
    websites_deleted: int
    websites_created: int


REVIEWED = """(w.phorge_task_id IS NOT NULL
    OR EXISTS (SELECT 1 FROM website_reviews r WHERE r.website_id = w.id))"""
"""The condition on ``websites w`` of a reviewed website: one with a Phorge task
or with a row in ``website_reviews``, a withdrawn rejection included.  Such a
website records a person's decision (AGENTS.md, "Data is disposable"), so a
rebuild never deletes it (:func:`rebuild_websites`)."""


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

    The exception is a reviewed website (:data:`REVIEWED`): its link to a
    Phorge scraping task or its reviews record a person's decision that nothing
    regenerates (AGENTS.md, "Data is disposable").  A reviewed website is never
    deleted, and keeps its row, and so its id, which a task description links
    to and its reviews (``website_reviews``) refer to.  When the key of its
    places changed, or it has no places left and the key of its URL changed,
    it takes a new key as far as no other reviewed website takes it first
    (:func:`_move_reviewed_websites`); a website without a review that holds
    that key gives way.  A reviewed website whose places are all gone keeps
    its row and stays queued for audits; it is in no list of a city or
    country.  For a website with a task, a refresh therefore keeps its last
    place (:func:`refresh_places`) and an exclusion of its domain is refused
    (:func:`add_identity_override`); a rejected website may lose its places
    and get them back when they return.
    """
    async with conn.transaction():
        await _lock_identity_overrides(conn)
        rules = await load_identity_rules(conn)
        places = await conn.fetch(
            """
            SELECT p.id, p.url, p.url_key, p.name, coalesce(p.country, c.country) AS country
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

        moves = await _move_reviewed_websites(conn, by_key, new_keys, rules)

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
            f"""
            WITH deleted AS (
                DELETE FROM websites w
                WHERE NOT EXISTS (SELECT 1 FROM places p WHERE p.url_key = w.url_key)
                  AND NOT {REVIEWED}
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
    )


def _key_of_url(url: str, url_key: str, rules: IdentityRules) -> str:
    """The key of the website URL *url* by *rules*, in the country of its present key *url_key*.

    The country is the part of *url_key* after ``|``, without a ``#<id>`` suffix
    (:func:`_move_reviewed_websites`); none when *url_key* has no ``|``.
    """
    country = url_key.partition("#")[0].partition("|")[2] or None
    key: str = website_key(url, country, rules=rules)
    return key


def _priority(website: asyncpg.Record, wanted: str) -> tuple[int, int, int, float, int]:
    """The order in which reviewed websites that want the key *wanted* take it, first first.

    A website with a Phorge task before one without; of two with a task, the one
    whose key is unchanged, then the lower task number; of two without a task,
    the one with the latest decision (``decided_at``); then the lower ``id``.
    """
    if website["phorge_task_id"] is not None:
        changed = int(wanted != website["url_key"])
        return (0, changed, website["phorge_task_id"], 0.0, website["id"])
    return (1, 0, 0, -website["decided_at"].timestamp(), website["id"])


async def _move_reviewed_websites(
    conn: asyncpg.Connection,
    by_key: Mapping[str, Sequence[asyncpg.Record]],
    new_keys: Mapping[str | None, Counter[str]],
    rules: IdentityRules,
) -> int:
    """Give each reviewed website (:data:`REVIEWED`) the key it wants, as far as it is free.

    *by_key* holds the places of each new key, *new_keys* the new keys of the
    places of each old key: the places of a website are those that had its key
    before the rebuild.  The first rule that applies gives the key that a
    reviewed website wants:

    1. a place has its present key by the rules now: the present key;
    2. it has places, one of them has the key of its own URL now
       (:func:`_key_of_url`), and no other reviewed website wants that key by
       rule 1: that key;
    3. it has places: the key that most of them have and that no other
       reviewed website wants by rule 1, 2 or 4; when there is none, the key
       that most of them have;
    4. it has no places: the key of its own URL (:func:`_key_of_url`), or its
       present key when its URL is on an excluded domain.

    Of several reviewed websites that want one key, the first by
    :func:`_priority` takes it; of two with a Phorge task, the other one keeps
    its key with a warning that names its task.  A website that does not get
    the key it wants keeps its present key, unless another reviewed website
    takes that key: it then gets ``<wanted key>#<its id>``, a key that no place
    has, because no host holds ``#`` and :func:`agency_audit.urls.clean_website_url`
    drops the fragment.  It keeps its row and reviews, without places, until
    rule 4 gives it a free key.  A website without places whose domain is
    added to ``split_by_country`` keeps its key without a country: the country
    of its places is not known, so its places get a new website when they
    return.

    A website that moves by rule 2 or 3 takes the home page of its new key as
    its URL and waits for a new audit, without the date, failed attempts and
    error of its old URL.  By rule 4, or to a ``#<id>`` key, only its key
    changes: its URL is the same, and so is its audit.  A website without a
    review on a key that a reviewed website takes gives way.

    Returns:
        The number of reviewed websites whose key changed.
    """
    reviewed = await conn.fetch(
        f"""
        SELECT w.id, w.url, w.url_key, w.phorge_task_id,
               (SELECT max(greatest(r.reviewed_at, r.withdrawn_at))
                FROM website_reviews r WHERE r.website_id = w.id) AS decided_at
        FROM websites w
        WHERE {REVIEWED}
        ORDER BY w.id
        """
    )
    wanted: dict[int, str] = {}
    moving: set[int] = set()
    for website in reviewed:
        if website["url_key"] in by_key:
            wanted[website["id"]] = website["url_key"]
    by_rule_1 = set(wanted.values())
    for website in reviewed:
        if website["id"] in wanted or new_keys.get(website["url_key"]):
            continue
        if website["phorge_task_id"] is not None:
            logger.info(
                "Website %d (%s) of Phorge task T%d is found by no source; it stays",
                website["id"],
                website["url"],
                website["phorge_task_id"],
            )
        if is_excluded(website["url"], rules=rules):
            wanted[website["id"]] = website["url_key"]
        else:
            wanted[website["id"]] = _key_of_url(website["url"], website["url_key"], rules)
    for website in reviewed:
        if website["id"] in wanted:
            continue
        own = _key_of_url(website["url"], website["url_key"], rules)
        if own in new_keys[website["url_key"]] and own not in by_rule_1:
            wanted[website["id"]] = own
            moving.add(website["id"])
    taken = set(wanted.values())
    for website in reviewed:
        if website["id"] in wanted:
            continue
        counts = new_keys[website["url_key"]]
        free = [k for k in counts if k not in taken] or list(counts)
        wanted[website["id"]] = min(free, key=lambda k: (-counts[k], k))
        moving.add(website["id"])

    holders: dict[str, asyncpg.Record] = {}
    for website in sorted(reviewed, key=lambda w: _priority(w, wanted[w["id"]])):
        holders.setdefault(wanted[website["id"]], website)

    final: dict[int, str] = {}
    for website in reviewed:
        key = wanted[website["id"]]
        holder = holders[key]
        if holder["id"] == website["id"]:
            final[website["id"]] = key
            continue
        if website["url_key"] in holders:
            final[website["id"]] = f"{key}#{website['id']}"
        else:
            final[website["id"]] = website["url_key"]
        if website["phorge_task_id"] is not None and final[website["id"]] == website["url_key"]:
            logger.warning(
                "Website %d (%s) of Phorge task T%d becomes %s, which has another Phorge task;"
                " it keeps its key %s: close the duplicate task in Phorge",
                website["id"],
                website["url"],
                website["phorge_task_id"],
                key,
                website["url_key"],
            )
        elif website["phorge_task_id"] is not None:
            logger.warning(
                "Website %d (%s) of Phorge task T%d becomes %s, which has another Phorge task;"
                " website %d takes its key %s, so its key becomes %s:"
                " close the duplicate task in Phorge",
                website["id"],
                website["url"],
                website["phorge_task_id"],
                key,
                holders[website["url_key"]]["id"],
                website["url_key"],
                final[website["id"]],
            )
        elif final[website["id"]] != website["url_key"]:
            logger.info(
                "Reviewed website %d (%s) becomes %s, which website %d takes; its key is %s",
                website["id"],
                website["url"],
                key,
                holder["id"],
                final[website["id"]],
            )

    changed = {w["id"]: final[w["id"]] for w in reviewed if final[w["id"]] != w["url_key"]}
    moved = {i: k for i, k in changed.items() if i in moving and k == wanted[i]}
    rekeyed = {i: k for i, k in changed.items() if i not in moved}
    # UPDATE checks the unique key row by row, and a website may take the key
    # that another one leaves: every website that changes its key leaves it first.
    await conn.execute(
        "UPDATE websites SET url_key = '#' || id WHERE id = ANY($1::int[])", list(changed)
    )
    await conn.execute(
        f"DELETE FROM websites w WHERE w.url_key = ANY($1::text[]) AND NOT {REVIEWED}",
        list(changed.values()),
    )
    await conn.execute(
        """
        UPDATE websites w
        SET url_key = m.url_key, url = m.url, audit_status = 'pending',
            last_audited_at = NULL, audit_attempts = 0, audit_last_error = NULL,
            audit_failed_at = NULL
        FROM unnest($1::int[], $2::text[], $3::text[]) AS m(id, url_key, url)
        WHERE w.id = m.id
        """,
        list(moved),
        list(moved.values()),
        [_home_page([p["url"] for p in by_key[key]], rules) for key in moved.values()],
    )
    await conn.execute(
        """
        UPDATE websites w SET url_key = m.url_key
        FROM unnest($1::int[], $2::text[]) AS m(id, url_key)
        WHERE w.id = m.id
        """,
        list(rekeyed),
        list(rekeyed.values()),
    )
    return len(changed)


def _check_rule(rule: str) -> None:
    if rule not in OVERRIDE_RULES:
        raise ValueError(f"unknown identity override: {rule!r}")


class ScraperPlannedError(ValueError):
    """The exclusion of a domain would take a website with a Phorge task off its lists."""

    def __init__(self, domain: str, website_id: int, label: str) -> None:
        super().__init__(
            f"{domain} cannot be excluded: the agency of its website {label} is in Real Estate"
            " Radar. Excluding the domain would remove that website from the lists of"
            " its cities."
        )
        self.domain = domain
        self.website_id = website_id
        self.label = label


async def _website_with_task_on(conn: asyncpg.Connection, domain: str) -> asyncpg.Record | None:
    """A website with a Phorge task that is on *domain*, or has a place on it; ``None`` if none.

    The row has the ``id`` of the website and the ``label`` the dashboard shows for it.
    """
    rules = IdentityRules(excluded_domains=frozenset({domain}))
    rows = await conn.fetch(
        """
        SELECT w.id, coalesce(wp.name, w.label, w.url) AS label, w.url, p.url AS place_url
        FROM websites w
        LEFT JOIN website_place wp ON wp.website_id = w.id
        LEFT JOIN places p ON p.url_key = w.url_key
        WHERE w.phorge_task_id IS NOT NULL
        ORDER BY w.phorge_task_id, w.id, p.id
        """
    )
    for row in rows:
        urls = (row["url"], row["place_url"])
        if any(url is not None and is_excluded(url, rules=rules) for url in urls):
            return row
    return None


async def add_identity_override(
    conn: asyncpg.Connection, rule: str, domain: str
) -> tuple[str, RebuildResult | None]:
    """Add *domain* to the identity override *rule* and rebuild the websites.

    *domain* may be a host or a URL: its registrable domain is stored, in ASCII
    form, the one the rules match, e.g. ``https://www.sothebysrealty.com/es``
    gives ``sothebysrealty.com`` and ``bücher.de`` gives ``xn--bcher-kva.de``
    (:func:`agency_audit.urls.override_domain`).

    Returns:
        The domain stored and what :func:`rebuild_websites` changed, or
        ``None`` when the domain was already listed in *rule*: nothing changed
        and the websites were not rebuilt.

    Raises:
        ValueError: *rule* is not one of :data:`agency_audit.urls.OVERRIDE_RULES`,
            *domain* has no registrable domain, or it is listed in another rule.
        ScraperPlannedError: *rule* is ``excluded_domains`` and a website with a
            Phorge task is on *domain*: the exclusion would delete its places,
            and with them the website from the lists of its cities.  A rejected
            website does not block the exclusion: it stays, with its reviews,
            without places (:func:`rebuild_websites`).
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
            raise ValueError(
                f"{display_domain(stored)} is already listed in {listed}: remove it there first"
            )
        if rule == "excluded_domains":
            website = await _website_with_task_on(conn, stored)
            if website is not None:
                raise ScraperPlannedError(stored, website["id"], website["label"])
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
    conn: asyncpg.Connection,
    website_id: int,
    task_id: int,
    task_phid: str,
    reviewer_phid: str,
    reviewer_name: str,
    shown: ReviewState,
) -> bool:
    """Link the website *website_id* to its Phorge scraping task and record who included it.

    The website is linked only when it has no task yet, its review state is
    still *shown*, the state that the page showed, and it is not rejected
    (:mod:`agency_audit.reviews`).  The review ``included`` of the reviewer
    (``website_reviews``), with the Phorge *reviewer_phid* and the
    *reviewer_name* shown on the dashboard, is inserted only when the website
    was linked, in the same transaction: of two reviewers who include or reject
    a website at the same time, the first one stays.

    The review keeps the score, the date and the data of the last audit of the
    website at that moment (``websites.score``, ``last_audited_at`` and
    ``audit_data``), which the next audit overwrites on the website; all three
    stay NULL when the website has no audit result (``last_audited_at`` NULL).

    The website is locked as :func:`agency_audit.reviews.lock_website` locks it:
    a rebuild that runs at the same time either sees the link and keeps the
    website, or runs first and may delete it (see the lock order above).

    Returns:
        Whether the website still exists, had no task, was in the review state
        *shown*, was not rejected, and was linked.
    """
    async with conn.transaction():
        website = await lock_website(conn, website_id)
        if (
            website is None
            or website.phorge_task_id is not None
            or website.state != shown
            or website.rejected
        ):
            return False
        await conn.execute(
            """
            WITH linked AS (
                UPDATE websites SET phorge_task_id = $2, phorge_task_phid = $3
                WHERE id = $1
                RETURNING id, score, last_audited_at, audit_data
            )
            INSERT INTO website_reviews
                (website_id, outcome, reviewer_phid, reviewer_name,
                 score, audited_at, audit_data)
            SELECT id, 'included', $4, $5,
                   CASE WHEN last_audited_at IS NOT NULL THEN score END,
                   last_audited_at,
                   CASE WHEN last_audited_at IS NOT NULL THEN audit_data END
            FROM linked
            """,
            website_id,
            task_id,
            task_phid,
            reviewer_phid,
            reviewer_name,
        )
    return True

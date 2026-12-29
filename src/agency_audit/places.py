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
keeping each website with a Phorge scraping task.  The rules are the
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
them, by the new rules.  A Phorge task is linked before a rebuild, which then
keeps the website, or after it, to a website that still exists; a rejection is
stored before a rebuild or after it, to a website that still exists.  Of two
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
    with their audits, and those of new keys are created.  A website with a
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
    that nothing regenerates (AGENTS.md, "Data is disposable"): a website with
    a task is never deleted, and keeps its row, and so its id, which the task
    description links to and its reviews (``website_reviews``) refer to.
    When the key of its places changed, it takes the
    new key most of its places have, the home page of that key as its URL, and
    waits for a new audit, without the date, failed attempts and error of its
    old URL; a website without a task that holds that key gives way.  When
    that key is taken by another website with a task, one whose key is
    unchanged or one with a lower task id, the website keeps its old key and a
    warning names its task.  A website with a task whose places are all
    gone keeps its row and key too and stays queued for audits; it is in no
    list of a city or country, which is why a refresh keeps its last place
    (:func:`refresh_places`) and an exclusion of its domain is refused
    (:func:`add_identity_override`).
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

        moves = await _move_linked_websites(conn, by_key, new_keys, rules)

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
                  AND w.phorge_task_id IS NULL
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


async def _move_linked_websites(
    conn: asyncpg.Connection,
    by_key: Mapping[str, Sequence[asyncpg.Record]],
    new_keys: Mapping[str | None, Counter[str]],
    rules: IdentityRules,
) -> int:
    """Give each website with a Phorge task whose key changed the new key of its places.

    *by_key* holds the places of each new key, *new_keys* the new keys of the
    places of each old key.  A website that has no place left, or whose new
    key another website with a task holds, keeps its key.  Returns the number
    of websites moved.
    """
    linked = await conn.fetch(
        "SELECT id, url, url_key, phorge_task_id FROM websites"
        " WHERE phorge_task_id IS NOT NULL ORDER BY phorge_task_id, id"
    )
    held = {w["url_key"] for w in linked if w["url_key"] in by_key}
    moves: dict[int, str] = {}
    for website in linked:
        if website["url_key"] in by_key:
            continue
        counts = new_keys.get(website["url_key"])
        if not counts:
            logger.info(
                "Website %d (%s) of Phorge task T%d is found by no source; it stays",
                website["id"],
                website["url"],
                website["phorge_task_id"],
            )
            continue
        key = min(counts, key=lambda k: (-counts[k], k))
        if key in held:
            logger.warning(
                "Website %d (%s) of Phorge task T%d becomes %s, which has another Phorge task;"
                " it keeps its key %s: close the duplicate task in Phorge",
                website["id"],
                website["url"],
                website["phorge_task_id"],
                key,
                website["url_key"],
            )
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
        SET url_key = m.url_key, url = m.url, audit_status = 'pending',
            last_audited_at = NULL, audit_attempts = 0, audit_last_error = NULL,
            audit_failed_at = NULL
        FROM unnest($1::int[], $2::text[], $3::text[]) AS m(id, url_key, url)
        WHERE w.id = m.id
        """,
        list(moves),
        list(moves.values()),
        [_home_page([p["url"] for p in by_key[key]], rules) for key in moves.values()],
    )
    return len(moves)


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
        ScraperPlannedError: *rule* is ``excluded_domains`` and a website with a
            Phorge task is on *domain*: the exclusion would delete its places,
            and with them the website from the lists of its cities.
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

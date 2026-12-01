"""Re-key websites and places by the current website identity rules.

``websites.url_key`` and ``places.url_key`` hold :func:`agency_audit.urls.website_key`
of their URL, which depends on ``website_identity.yaml`` and on the Public Suffix
List snapshot bundled with ``tldextract``.  :func:`rekey_websites` recomputes
the keys of every row with the rules installed now.  Migration 014 runs it once,
when the key became the registrable domain; ``agency-audit rekey-websites`` runs
it after a change to ``website_identity.yaml`` or a ``tldextract`` upgrade, so
that the existing rows follow the new rules.

* A website takes the key of its URL for the country most of its places are in
  (the country counts only for a ``split_by_country`` domain); a place takes
  the key of its URL for the country of its city.
* Websites that get the same key merge into one: the most recently audited,
  else the oldest.  It keeps its label and audit, gets the Phorge task of the
  group, and takes over the discovery log of the others, whose rows are
  deleted.
* The URL of a website becomes the home page of its host
  (:func:`agency_audit.urls.website_url`); of its own URL, those of the merged
  websites and those of its places, the first on the registrable domain
  itself gives it, rather than a branch subdomain.
* Websites and places on an excluded domain (portals, social networks) are
  deleted: they are not agency websites.
* Each deleted website is archived first in ``removed_websites`` with its URL,
  key, label and audit, and, for a merge, the id of the website it merged
  into (``merged_into``), so no audit is lost.
* A place whose new key has no website gets one, as
  :func:`agency_audit.places.record_place` would create it, e.g. the
  ``engelvoelkers.com|DE`` branch of a website keyed ``engelvoelkers.com|ES``.

Two different Phorge tasks on websites that merge, or a Phorge task on a
website of an excluded domain, stop the re-keying with the list of those
websites, for a manual decision; nothing is changed then.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

import asyncpg

from agency_audit.urls import is_excluded, is_home_host, website_key, website_url


class WebsiteMergeConflictError(RuntimeError):
    """Websites to merge or delete carry Phorge tasks; a person has to decide."""


@dataclass(frozen=True)
class RekeyResult:
    """The rows :func:`rekey_websites` changed."""

    websites_rekeyed: int
    websites_merged: int
    websites_excluded: int
    websites_created: int
    websites_readdressed: int
    places_rekeyed: int
    places_excluded: int


def _keep_order(website: asyncpg.Record) -> tuple[bool, float, int]:
    audited_at: datetime | None = website["last_audited_at"]
    return (
        website["audit_status"] != "audited",
        -audited_at.timestamp() if audited_at else float("inf"),
        website["id"],
    )


def _address(urls: Sequence[str]) -> str:
    """The URL of a website whose own and place URLs are *urls*, its own first.

    The home page of the first URL on the registrable domain itself, else of the
    first URL (:func:`agency_audit.urls.website_url`).
    """
    address: str = website_url(next((u for u in urls if is_home_host(u)), urls[0]))
    return address


def _describe(website: asyncpg.Record) -> str:
    task = f"T{website['phorge_task_id']}" if website["phorge_task_id"] is not None else "no task"
    return f"website {website['id']} ({website['url']}): {task}"


async def rekey_websites(conn: asyncpg.Connection) -> RekeyResult:
    """Recompute the keys of all websites and places, merging websites that share one.

    Runs in one transaction (a savepoint inside the caller's transaction).

    Raises:
        WebsiteMergeConflictError: Websites with two different Phorge tasks
            would merge, or a website with a Phorge task is on an excluded
            domain.  Nothing is changed.
    """
    async with conn.transaction():
        return await _rekey(conn)


async def _rekey(conn: asyncpg.Connection) -> RekeyResult:
    websites = await conn.fetch(
        """
        SELECT w.id, w.url, w.url_key, w.phorge_task_id, w.phorge_task_phid,
               w.audit_status, w.last_audited_at,
               (SELECT c.country
                FROM places p
                JOIN cities c ON c.id = p.city_id
                WHERE p.url_key = w.url_key
                GROUP BY c.country
                ORDER BY count(*) DESC, c.country
                LIMIT 1) AS country
        FROM websites w
        ORDER BY w.id
        """
    )
    places = await conn.fetch(
        """
        SELECT p.id, p.url, p.url_key, p.name, c.country
        FROM places p
        LEFT JOIN cities c ON c.id = p.city_id
        ORDER BY p.id
        """
    )

    groups: dict[str, list[asyncpg.Record]] = defaultdict(list)
    excluded: list[asyncpg.Record] = []
    for website in websites:
        if is_excluded(website["url"]):
            excluded.append(website)
        else:
            groups[website_key(website["url"], website["country"])].append(website)

    conflicts = [
        f"{key}: " + "; ".join(_describe(w) for w in group)
        for key, group in groups.items()
        if len({w["phorge_task_id"] for w in group} - {None}) > 1
    ]
    conflicts += [
        f"excluded domain: {_describe(w)}" for w in excluded if w["phorge_task_id"] is not None
    ]
    if conflicts:
        raise WebsiteMergeConflictError(
            "Websites with Phorge tasks would merge or be deleted; decide each case by hand "
            "(e.g. close one task and clear websites.phorge_task_id) and run again:\n  "
            + "\n  ".join(conflicts)
        )

    place_keys: list[tuple[int, str]] = []
    excluded_places: list[int] = []
    place_urls: dict[str, list[str]] = defaultdict(list)
    place_names: dict[str, str | None] = {}
    for place in places:
        if place["url"] is None:
            continue
        if is_excluded(place["url"]):
            excluded_places.append(place["id"])
            continue
        key = website_key(place["url"], place["country"])
        if key != place["url_key"]:
            place_keys.append((place["id"], key))
        place_urls[key].append(place["url"])
        place_names.setdefault(key, place["name"])

    rekeyed: list[tuple[int, str]] = []
    merged: list[tuple[int, int]] = []
    tasks: list[tuple[int, int, str | None]] = []
    addresses: list[tuple[int, str]] = []
    for key, group in groups.items():
        keep, *others = sorted(group, key=_keep_order)
        if keep["url_key"] != key:
            rekeyed.append((keep["id"], key))
        merged += [(other["id"], keep["id"]) for other in others]
        tasks += [
            (keep["id"], other["phorge_task_id"], other["phorge_task_phid"])
            for other in others
            if other["phorge_task_id"] is not None
        ]
        url = _address([w["url"] for w in (keep, *others)] + place_urls[key])
        if url != keep["url"]:
            addresses.append((keep["id"], url))
    new_websites = [
        (_address(urls), key, place_names[key])
        for key, urls in place_urls.items()
        if key not in groups
    ]

    if merged:
        await conn.execute(
            """
            UPDATE discovery_log d
            SET website_id = m.keep_id
            FROM unnest($1::int[], $2::int[]) AS m(id, keep_id)
            WHERE d.website_id = m.id
            """,
            [m[0] for m in merged],
            [m[1] for m in merged],
        )
    await conn.executemany(
        "UPDATE websites SET phorge_task_id = $2, phorge_task_phid = $3 WHERE id = $1", tasks
    )
    deleted = [m[0] for m in merged] + [w["id"] for w in excluded]
    await _archive(conn, merged, [w["id"] for w in excluded])
    await conn.execute("DELETE FROM websites WHERE id = ANY($1::int[])", deleted)
    await _set_keys(conn, "websites", rekeyed)
    await conn.executemany("UPDATE websites SET url = $2 WHERE id = $1", addresses)

    await conn.execute("DELETE FROM places WHERE id = ANY($1::int[])", excluded_places)
    await _set_keys(conn, "places", place_keys)
    await conn.executemany(
        "INSERT INTO websites (url, url_key, label) VALUES ($1, $2, $3) "
        "ON CONFLICT (url_key) DO NOTHING",
        new_websites,
    )
    return RekeyResult(
        websites_rekeyed=len(rekeyed),
        websites_merged=len(merged),
        websites_excluded=len(excluded),
        websites_created=len(new_websites),
        websites_readdressed=len(addresses),
        places_rekeyed=len(place_keys),
        places_excluded=len(excluded_places),
    )


async def _archive(
    conn: asyncpg.Connection, merged: Sequence[tuple[int, int]], excluded: Sequence[int]
) -> None:
    """Copy the websites about to be deleted into ``removed_websites``.

    *merged* holds (id, id of the website it merges into) pairs.  Rows archived
    by an earlier run that point at a merged website follow it to its new one.
    """
    if merged:
        await conn.execute(
            """
            UPDATE removed_websites r
            SET merged_into = m.keep_id
            FROM unnest($1::int[], $2::int[]) AS m(id, keep_id)
            WHERE r.merged_into = m.id
            """,
            [m[0] for m in merged],
            [m[1] for m in merged],
        )
    await conn.execute(
        """
        INSERT INTO removed_websites (id, merged_into, reason, url, url_key, label, score,
                                      audit_status, audit_data, last_audited_at, created_at)
        SELECT w.id, r.merged_into, r.reason, w.url, w.url_key, w.label, w.score,
               w.audit_status, w.audit_data, w.last_audited_at, w.created_at
        FROM unnest($1::int[], $2::int[], $3::text[]) AS r(id, merged_into, reason)
        JOIN websites w ON w.id = r.id
        """,
        [m[0] for m in merged] + list(excluded),
        [m[1] for m in merged] + [None] * len(excluded),
        ["merged"] * len(merged) + ["excluded"] * len(excluded),
    )


async def _set_keys(conn: asyncpg.Connection, table: str, keys: Sequence[tuple[int, str]]) -> None:
    """Set ``url_key`` of the rows of *table* by id.

    The keys go through a placeholder first, so the unique key of ``websites``
    holds after every statement whatever the order of the rows.
    """
    if not keys:
        return
    ids = [k[0] for k in keys]
    await conn.execute(
        f"UPDATE {table} SET url_key = '#rekey-' || id WHERE id = ANY($1::int[])", ids
    )
    await conn.execute(
        f"""
        UPDATE {table} t
        SET url_key = k.url_key
        FROM unnest($1::int[], $2::text[]) AS k(id, url_key)
        WHERE t.id = k.id
        """,
        ids,
        [k[1] for k in keys],
    )

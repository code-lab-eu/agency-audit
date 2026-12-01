"""
Discovery pipeline helper — inserts agencies into DB and manages city states.
Run: source .venv/bin/activate && python /path/to/this_script.py [command] [args]

Commands:
  insert <city_id> <name> <url> <phone> <address>  — insert a single agency
  batch <city_id> <search_query> --json '<json_array>'  — batch insert agencies
  mark-done <city_id>  — mark city as done
  mark-failed <city_id> <reason>  — mark city as failed
  pending <country_iso> <limit>  — list pending cities for a country
"""

import asyncio
import json
import os
import sys

_here = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(_here, "src"))
from agency_audit.db import get_pool  # noqa: E402  (import after sys.path setup)
from agency_audit.places import Place, log_found, record_place  # noqa: E402


def _google_place(
    city_id: int,
    name: str,
    url: str,
    phone: str | None,
    address: str | None,
    place_id: str | None,
) -> Place:
    """The place of an agency found on Google Maps.

    Without a place ID, the id is the URL and the city: a URL identifies a website, and
    one website found in two cities is two places, so that the website keeps both cities.
    """
    return Place(
        source="google",
        source_id=place_id or f"{url}#city-{city_id}",
        url=url,
        name=name,
        address=address,
        phone=phone,
        city_id=city_id,
        raw={
            "place_id": place_id,
            "name": name,
            "website": url,
            "phone": phone,
            "address": address,
        },
    )


async def insert_agency(
    city_id: int,
    name: str,
    url: str,
    phone: str | None = None,
    address: str | None = None,
    place_id: str | None = None,
    search_query: str | None = None,
):
    """Insert a single agency into the database."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        place = _google_place(city_id, name, url, phone, address, place_id)
        recorded = await record_place(conn, place)
        if recorded is None:  # a portal or social network, not an agency website
            return None, False
        await log_found(conn, place, recorded, search_query or f"{name} @ {url}")
        return recorded.website_id, recorded.website_created


async def batch_insert(city_id: int, search_query: str, agencies: list[dict]):
    """Batch insert agencies from a list."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        count = 0
        for a in agencies:
            name = a.get("name", "").strip()
            url = a.get("website", "")
            phone = a.get("phone", "")
            address = a.get("address", "")
            place_id = a.get("place_id", "")

            if not name or not url:
                # Skip entries without website URL, use maps URL as fallback
                if not url and place_id:
                    url = f"https://www.google.com/maps/place/?q=place_id:{place_id}"
                if not url and name:
                    query = f"{name.replace(' ', '+')}+{address.replace(' ', '+')}"
                    url = f"https://www.google.com/search?q={query}".strip()
                if not url:
                    continue

            place = _google_place(
                city_id, name, url, phone or None, address or None, place_id or None
            )
            recorded = await record_place(conn, place)
            if recorded is None:  # a portal or social network, not an agency website
                continue
            await log_found(conn, place, recorded, f"{name} @ {url}")
            count += 1

        return count


async def mark_city(city_id: int, status: str, note: str | None = None):
    """Mark a city's discovery status."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE cities SET discovery_status = $1 WHERE id = $2",
            status,
            city_id,
        )
        if note:
            log_status = "searched"  # valid enum values: searched, found, skipped, failed
            await conn.execute(
                """INSERT INTO discovery_log (city_id, agent, search_query, status)
                   VALUES ($1, $2, $3, $4)""",
                city_id,
                "google",
                note,
                log_status,
            )


async def list_pending(country_iso: str | None = None, limit: int = 5):
    """List pending cities for a country, or the top pending cities across all countries."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        if country_iso:
            rows = await conn.fetch(
                """SELECT id, label, country, population
                   FROM cities
                   WHERE discovery_status = 'pending' AND country = $1
                   ORDER BY population DESC LIMIT $2""",
                country_iso,
                limit,
            )
        else:
            rows = await conn.fetch(
                """SELECT id, label, country, population
                   FROM cities
                   WHERE discovery_status = 'pending'
                   ORDER BY population DESC LIMIT $1""",
                limit,
            )
        return [dict(r) for r in rows]


async def main():
    if len(sys.argv) < 2:
        print("Usage: python discovery_helper.py [command] [args...]")
        print("Commands:")
        print("  list-pending [country_iso] [limit=5]")
        print("  batch <city_id> <search_query> --json '<json>'")
        print("  mark-done <city_id>")
        print("  mark-failed <city_id> <reason>")
        return

    cmd = sys.argv[1]

    if cmd == "list-pending":
        country = sys.argv[2] if len(sys.argv) > 2 else None
        limit = int(sys.argv[3]) if len(sys.argv) > 3 else 5
        pending = await list_pending(country, limit)
        print(json.dumps(pending, default=str))

    elif cmd == "batch":
        city_id = int(sys.argv[2])
        search_query = sys.argv[3]
        json_str = sys.argv[4] if len(sys.argv) > 4 else "[]"
        agencies = json.loads(json_str)
        count = await batch_insert(city_id, search_query, agencies)
        print(f"Inserted {count} agencies for city {city_id}")
        # Mark as done
        await mark_city(city_id, "done", search_query)
        print(f"City {city_id} marked as done")

    elif cmd == "mark-done":
        city_id = int(sys.argv[2])
        await mark_city(city_id, "done", "manually completed")
        print(f"City {city_id} marked done")

    elif cmd == "mark-failed":
        city_id = int(sys.argv[2])
        reason = sys.argv[3] if len(sys.argv) > 3 else "unknown"
        await mark_city(city_id, "failed", reason)
        print(f"City {city_id} marked failed: {reason}")

    else:
        print(f"Unknown command: {cmd}")


if __name__ == "__main__":
    if os.path.isdir(_here):
        os.chdir(_here)
    asyncio.run(main())

"""Insert test data into the database for dashboard testing."""

import asyncio
import json

import asyncpg

from agency_audit.config import settings
from agency_audit.places import Place, record_place
from agency_audit.urls import load_identity_rules, website_key


async def main():
    conn = await asyncpg.connect(dsn=settings.dsn)
    rules = await load_identity_rules(conn)

    websites = [
        (
            "https://example-agency1.bg",
            "Sofia Properties Ltd",
            75,
            "audited",
            {
                "robots_txt_allows": True,
                "has_anti_scraping": False,
                "has_api": True,
                "property_count": 1250,
                "has_property_map": True,
                "listings_have_prices": True,
                "listings_have_locations": True,
                "listings_have_images": True,
                "technology_stack": ["WordPress", "PHP"],
                "response_time_ms": 340,
                "ssl_valid": True,
                "language": "bg",
                "listing_quality_score": 0.85,
                "notes": "Standard WordPress real estate plugin",
            },
        ),
        (
            "https://example-agency2.bg",
            "Plovdiv Estates",
            55,
            "audited",
            {
                "robots_txt_allows": True,
                "has_anti_scraping": False,
                "has_api": False,
                "property_count": 530,
                "has_property_map": True,
                "listings_have_prices": True,
                "listings_have_locations": True,
                "listings_have_images": True,
                "technology_stack": ["Drupal"],
                "response_time_ms": 450,
                "ssl_valid": True,
                "language": "bg",
                "listing_quality_score": 0.7,
                "notes": "Drupal-based site",
            },
        ),
        (
            "https://example-agency3.bg",
            "Varna Real Estate",
            30,
            "audited",
            {
                "robots_txt_allows": True,
                "has_anti_scraping": False,
                "has_api": False,
                "property_count": 120,
                "has_property_map": False,
                "listings_have_prices": True,
                "listings_have_locations": True,
                "listings_have_images": False,
                "technology_stack": ["Joomla"],
                "response_time_ms": 800,
                "ssl_valid": True,
                "language": "bg",
                "listing_quality_score": 0.5,
                "notes": "Joomla site",
            },
        ),
        (
            "https://bad-agency.bg",
            "Blocked Site",
            -20,
            "audited",
            {
                "robots_txt_allows": False,
                "has_anti_scraping": True,
                "has_api": False,
                "property_count": 0,
                "has_property_map": False,
                "listings_have_prices": False,
                "listings_have_locations": False,
                "listings_have_images": False,
                "technology_stack": [],
                "response_time_ms": 2000,
                "ssl_valid": False,
                "language": "bg",
                "listing_quality_score": 0.0,
                "notes": "Cloudflare blocked, robots.txt disallows",
            },
        ),
        ("https://pending-agency.bg", "Pending Agency", 0, "pending", {}),
    ]

    for url, label, score, status, audit_data in websites:
        existing = await conn.fetchval(
            "SELECT id FROM websites WHERE url_key = $1", website_key(url, rules=rules)
        )
        if existing:
            await conn.execute(
                "UPDATE websites SET score=$1, audit_status=$2, audit_data=$3::jsonb, "
                "last_audited_at=now() WHERE id=$4",
                score,
                status,
                json.dumps(audit_data),
                existing,
            )
        else:
            await conn.execute(
                "INSERT INTO websites (url, url_key, label, score, audit_status, audit_data, "
                "last_audited_at) VALUES ($1, $2, $3, $4, $5, $6::jsonb, now())",
                url,
                website_key(url, rules=rules),
                label,
                score,
                status,
                json.dumps(audit_data),
            )

        # Link to Sofia (id=6) and Plovdiv (id=10) or Varna (id=3) for some
        city_ids = [6]
        if "Plovdiv" in label or "Varna" in label:
            city_ids.append(10 if "Plovdiv" in label else 3)
        for city_id in city_ids:
            await record_place(
                conn,
                Place(
                    source="overture",
                    source_id=f"seed-{website_key(url, rules=rules)}-{city_id}",
                    url=url,
                    name=label,
                    city_id=city_id,
                ),
            )

    # Mark some cities as done/in_progress
    await conn.execute("UPDATE cities SET discovery_status = 'done' WHERE id IN (6, 10, 3)")
    await conn.execute("UPDATE cities SET discovery_status = 'in_progress' WHERE id IN (15, 5)")

    count = await conn.fetchval("SELECT COUNT(*) FROM websites")
    print(f"Total websites: {count}")

    rows = await conn.fetch(
        "SELECT id, url, label, score, audit_status FROM websites ORDER BY score DESC"
    )
    for r in rows:
        print(f"  {r['id']}: {r['label']} score={r['score']} status={r['audit_status']}")

    await conn.close()


if __name__ == "__main__":
    asyncio.run(main())

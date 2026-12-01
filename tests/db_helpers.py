"""Database helpers shared by tests."""

from __future__ import annotations

import asyncpg


async def link_city(conn: asyncpg.Connection, website_id: int, city_id: int) -> None:
    """Link a website to a city as discovery does: with an active place of the website there.

    The cities of a website are the cities of its active places (the
    ``website_cities`` view).  Linking the same website and city twice is a no-op.
    """
    await conn.execute(
        """
        INSERT INTO places (source, source_id, url, url_key, name, city_id)
        SELECT 'google', 'test-' || w.id || '-' || $2::int, w.url, w.url_key, w.label, $2
        FROM websites w
        WHERE w.id = $1
        ON CONFLICT (source, source_id) DO NOTHING
        """,
        website_id,
        city_id,
    )

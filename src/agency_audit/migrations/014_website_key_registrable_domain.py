"""014 — Website identity by registrable domain.

``websites.url_key`` and ``places.url_key`` become the registrable domain of the
URL by the Public Suffix List, with the overrides of ``website_identity.yaml``
(:func:`agency_audit.urls.website_key`), instead of host + path + kept query.
SQL cannot read the Public Suffix List, hence a Python migration.

The work is :func:`agency_audit.identity.rekey_websites`, the same function as
``agency-audit rekey-websites``: it applies the identity rules installed when
the migration runs, merges websites that get the same key and deletes those
on excluded domains.  Two different Phorge tasks on websites that merge, or a
Phorge task on a website of an excluded domain, stop the migration with the
list of those websites, for a manual decision.
"""

from __future__ import annotations

import asyncpg

from agency_audit.identity import rekey_websites


async def migrate(conn: asyncpg.Connection) -> None:
    await rekey_websites(conn)

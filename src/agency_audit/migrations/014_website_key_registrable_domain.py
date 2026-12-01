"""014 — Website identity by registrable domain.

``websites.url_key`` and ``places.url_key`` become the registrable domain of the
URL by the Public Suffix List, with the overrides of ``website_identity.yaml``
(:func:`agency_audit.urls.website_key`), instead of host + path + kept query.
SQL cannot read the Public Suffix List, hence a Python migration.

The work is :func:`agency_audit.identity.rekey_websites`, the same function as
``agency-audit rekey-websites``: it applies the identity rules installed when
the migration runs, merges websites that get the same key and deletes those
on excluded domains.  The migration first creates ``removed_websites``, where
``rekey_websites`` archives each website it deletes with its audit, so the
audits of merged websites are kept.  Two different Phorge tasks on websites
that merge, or a Phorge task on a website of an excluded domain, stop the
migration with the list of those websites, for a manual decision.
"""

from __future__ import annotations

import asyncpg

from agency_audit.identity import rekey_websites


async def migrate(conn: asyncpg.Connection) -> None:
    await conn.execute(
        """
        CREATE TABLE removed_websites (
            id              INTEGER PRIMARY KEY,
            merged_into     INTEGER REFERENCES websites(id) ON DELETE SET NULL,
            reason          TEXT NOT NULL CHECK (reason IN ('merged', 'excluded')),
            url             TEXT NOT NULL,
            url_key         TEXT NOT NULL,
            label           TEXT,
            score           INTEGER,
            audit_status    TEXT,
            audit_data      JSONB,
            last_audited_at TIMESTAMPTZ,
            created_at      TIMESTAMPTZ,
            removed_at      TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        CREATE INDEX idx_removed_websites_merged_into ON removed_websites (merged_into);
        COMMENT ON TABLE removed_websites IS
            'Websites deleted by agency_audit.identity.rekey_websites, with their audit: '
            'merged into the website merged_into, or on an excluded domain.';
        """
    )
    await rekey_websites(conn)

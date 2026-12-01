"""Simple migration runner — applies migration files in order, skipping already-applied ones.

A migration is a ``.sql`` file, or a ``.py`` file whose name starts with a digit
and that defines ``async def migrate(conn: asyncpg.Connection) -> None``, for a
change that SQL cannot compute, such as a website key by the Public Suffix List.
"""

import importlib.util
from pathlib import Path

import asyncpg
from asyncpg.exceptions import UndefinedTableError


def _is_migration(path: Path) -> bool:
    return path.suffix == ".sql" or (path.suffix == ".py" and path.name[:1].isdigit())


async def _apply_python(conn: asyncpg.Connection, path: Path) -> None:
    spec = importlib.util.spec_from_file_location(f"agency_audit_migration_{path.stem}", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load migration {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    await module.migrate(conn)


async def run_migrations(conn: asyncpg.Connection, migrations_dir: Path | None = None) -> list[str]:
    """Apply all unapplied migration files in order.

    Skips files already recorded in the ``schema_migrations`` ledger.
    Each migration executes inside a transaction so partial application
    never leaves the schema in a broken state.
    """
    if migrations_dir is None:
        migrations_dir = Path(__file__).parent

    migration_files = sorted(p for p in migrations_dir.iterdir() if _is_migration(p))
    applied: list[str] = []

    for migration_file in migration_files:
        version = migration_file.name

        # Skip already-applied migrations.  On the very first run the
        # schema_migrations table does not exist yet — that is fine,
        # 000_schema_migrations.sql creates it.
        try:
            already_applied = await conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE version = $1)",
                version,
            )
            if already_applied:
                continue
        except UndefinedTableError:
            pass  # First-ever run — table not created yet

        async with conn.transaction():
            if migration_file.suffix == ".py":
                await _apply_python(conn, migration_file)
            else:
                await conn.execute(migration_file.read_text(encoding="utf-8"))
            # After 000_schema_migrations.sql runs the table exists;
            # the INSERT succeeds for every migration from that point on.
            await conn.execute(
                "INSERT INTO schema_migrations (version) VALUES ($1)",
                version,
            )

        applied.append(version)

    return applied

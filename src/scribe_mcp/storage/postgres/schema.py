"""Schema bootstrap helpers for Postgres storage."""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path
from typing import Awaitable, Callable

import asyncpg

from scribe_mcp.config.paths import db_init_sql, postgres_migrations_dir

SCHEMA_PATH = db_init_sql()
MIGRATIONS_PATH = postgres_migrations_dir()
PG_TRGM_EXTENSION_SQL = "CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA public;"
# public when the role may use it, else the Scribe schema being started. The role
# is $2, or the connected one when $2 is NULL.
_PG_TRGM_TARGET_SQL = (
    "SELECT nspname FROM pg_namespace WHERE nspname IN ('public', $1) "
    "AND has_schema_privilege(COALESCE($2::name, current_user), oid, 'USAGE') "
    "ORDER BY nspname <> 'public' LIMIT 1;"
)
# An extension is one per database, so its lock cannot be keyed on a schema.
_PG_TRGM_LOCK_KEY = "scribe_mcp:extension:pg_trgm"

LOGGER = logging.getLogger(__name__)

_SCHEMA_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_MIGRATION_FILE_RE = re.compile(r"^\d{3}_[A-Za-z0-9_]+\.sql$")


def _validate_schema_name(schema_name: str) -> str:
    candidate = (schema_name or "scribe").strip()
    if not candidate:
        return "scribe"
    if not _SCHEMA_NAME_RE.match(candidate):
        raise ValueError(f"Invalid Postgres schema name: {schema_name!r}")
    return candidate


def _quote_ident(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


_CREATE_INDEX_RE = re.compile(r"^\s*CREATE\s+(?:UNIQUE\s+)?INDEX\b", re.IGNORECASE)
_STATEMENT_BOUNDARY = "-- scribe:statement-boundary"


def _leading_sql_command(statement: str) -> str:
    """Return the first executable text after leading SQL comments."""
    remaining = statement.lstrip()
    while remaining:
        if remaining.startswith("--"):
            _, newline, remaining = remaining.partition("\n")
            if not newline:
                return ""
            remaining = remaining.lstrip()
            continue
        if remaining.startswith("/*"):
            comment_end = remaining.find("*/", 2)
            if comment_end < 0:
                return ""
            remaining = remaining[comment_end + 2 :].lstrip()
            continue
        return remaining
    return ""


def _split_schema_statements(sql_text: str) -> list[str]:
    """Split the packaged init script only at its authored boundary comments."""
    statements: list[str] = []
    current: list[str] = []
    found_boundary = False

    for line in sql_text.splitlines(keepends=True):
        if line.rstrip("\r\n") == _STATEMENT_BOUNDARY:
            found_boundary = True
            statement = "".join(current).strip()
            if statement:
                statements.append(statement)
            current.clear()
        else:
            current.append(line)

    if not found_boundary:
        intact = sql_text.strip()
        return [intact] if intact else []

    final_statement = "".join(current).strip()
    if final_statement:
        statements.append(final_statement)
    return statements


def _is_duplicate_index_race(statement: str, exc: asyncpg.PostgresError) -> bool:
    """Allow idempotent index create races during startup schema bootstrap.

    Matches ``CREATE [UNIQUE] INDEX``: the unique spelling used to fall through
    and exit the server (BUG-2026-09-13-0002).
    """
    if not _CREATE_INDEX_RE.match(_leading_sql_command(statement)):
        return False
    return "pg_class_relname_nsp_index" in str(exc)


def _bootstrap_lock_key(schema_name: str) -> str:
    return f"scribe_mcp:schema_bootstrap:{schema_name}"


def _is_additive_index_before_migration(statement: str, exc: asyncpg.PostgresError) -> bool:
    """Allow additive indexes to be created by their migration after legacy tables upgrade."""
    command = _leading_sql_command(statement)
    normalized = " ".join(command.upper().split())
    if not re.match(r"^CREATE\s+INDEX\b", normalized):
        return False
    if "IDX_TOOL_CALLS_CORRELATION" not in normalized:
        return False
    return "correlation_id" in str(exc)


async def ensure_pg_trgm(
    conn: asyncpg.Connection, schema_name: str, role: str | None = None
) -> None:
    """Install pg_trgm where the role that will use it can; never move it.

    ``role`` defaults to the connected role. The extension goes into ``public``
    when that schema exists and the role has USAGE on it, so every Scribe schema
    can resolve ``gin_trgm_ops``. Otherwise it goes into ``schema_name``, which
    must exist. With neither usable nothing is installed here and the schema DDL
    that follows reports the error. ``IF NOT EXISTS`` alone does not survive two
    concurrent installs.

    Limit: where ``public`` is not usable, a second Scribe schema cannot use the
    pg_trgm installed in the first one, and its start fails. No grants are added.
    """
    await conn.execute("SELECT pg_advisory_lock(hashtext($1));", _PG_TRGM_LOCK_KEY)
    try:
        target = await conn.fetchval(_PG_TRGM_TARGET_SQL, schema_name, role)
        if target == "public":
            await conn.execute(PG_TRGM_EXTENSION_SQL)
        elif target is not None:
            await conn.execute(
                f"CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA {_quote_ident(target)};"
            )
    finally:
        await conn.execute("SELECT pg_advisory_unlock(hashtext($1));", _PG_TRGM_LOCK_KEY)


async def _ensure_migration_table(conn: asyncpg.Connection) -> None:
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS scribe_migrations (
            name TEXT PRIMARY KEY,
            completed_at TIMESTAMPTZ DEFAULT NOW()
        );
        """
    )


async def _apply_numbered_migrations(
    *,
    conn: asyncpg.Connection,
    migrations_path: Path,
) -> None:
    if not migrations_path.exists():
        return

    migration_files = sorted(
        path for path in migrations_path.iterdir()
        if path.is_file() and _MIGRATION_FILE_RE.match(path.name)
    )

    for migration_file in migration_files:
        migration_name = f"sql:{migration_file.name}"
        already_applied = await conn.fetchval(
            "SELECT 1 FROM scribe_migrations WHERE name = $1 LIMIT 1;",
            migration_name,
        )
        if already_applied:
            continue

        sql_text = await asyncio.to_thread(migration_file.read_text, encoding="utf-8")
        if sql_text.strip():
            await conn.execute(sql_text)
        await conn.execute(
            """
            INSERT INTO scribe_migrations (name, completed_at)
            VALUES ($1, NOW())
            ON CONFLICT (name) DO UPDATE SET completed_at = NOW();
            """,
            migration_name,
        )
        LOGGER.info("Applied Postgres schema migration: %s", migration_file.name)


async def ensure_schema_on_connection(
    *,
    conn: asyncpg.Connection,
    schema_name: str,
    schema_path: Path = SCHEMA_PATH,
    migrations_path: Path = MIGRATIONS_PATH,
) -> None:
    """Apply idempotent schema DDL using an already-open connection."""
    schema_name = _validate_schema_name(schema_name)
    # Every scribe-server process bootstraps the same schema on start, and Codex
    # starts one per subagent thread. Concurrent DDL raced and killed the loser
    # before MCP initialize (BUG-2026-09-13-0002), so bootstrap is serialized
    # across processes with a session advisory lock keyed on the schema. The
    # schema_lock in ensure_schema only ever covered one process.
    lock_key = _bootstrap_lock_key(schema_name)
    await conn.execute("SELECT pg_advisory_lock(hashtext($1));", lock_key)
    try:
        await _ensure_schema_locked(
            conn=conn,
            schema_name=schema_name,
            schema_path=schema_path,
            migrations_path=migrations_path,
        )
    finally:
        await conn.execute("SELECT pg_advisory_unlock(hashtext($1));", lock_key)


async def _ensure_schema_locked(
    *,
    conn: asyncpg.Connection,
    schema_name: str,
    schema_path: Path,
    migrations_path: Path,
) -> None:
    quoted_schema = _quote_ident(schema_name)

    await conn.execute(f"CREATE SCHEMA IF NOT EXISTS {quoted_schema};")
    await ensure_pg_trgm(conn, schema_name)
    await conn.execute(f"SET search_path TO {quoted_schema}, public;")

    if schema_path.exists():
        sql_text = await asyncio.to_thread(schema_path.read_text, encoding="utf-8")
        statements = _split_schema_statements(sql_text)
        for statement in statements:
            try:
                await conn.execute(statement)
            except asyncpg.UniqueViolationError as exc:
                if _is_duplicate_index_race(statement, exc):
                    LOGGER.warning(
                        "Ignoring duplicate index race during schema bootstrap: %s",
                        statement[:160],
                    )
                    continue
                raise
            except asyncpg.UndefinedColumnError as exc:
                if _is_additive_index_before_migration(statement, exc):
                    LOGGER.warning(
                        "Deferring additive index until Postgres migration runs: %s",
                        statement[:160],
                    )
                    continue
                raise

    await _ensure_migration_table(conn)
    await _apply_numbered_migrations(
        conn=conn,
        migrations_path=migrations_path,
    )


async def ensure_schema(
    *,
    pool_provider: Callable[[], Awaitable[asyncpg.Pool]],
    schema_lock: asyncio.Lock,
    schema_ready: bool,
    schema_name: str,
    schema_path: Path = SCHEMA_PATH,
    migrations_path: Path = MIGRATIONS_PATH,
) -> bool:
    """Ensure DDL from init.sql and numbered migrations are applied exactly once."""
    if schema_ready:
        return True

    schema_name = _validate_schema_name(schema_name)

    async with schema_lock:
        if schema_ready:
            return True

        pool = await pool_provider()
        async with pool.acquire() as conn:
            await ensure_schema_on_connection(
                conn=conn,
                schema_name=schema_name,
                schema_path=schema_path,
                migrations_path=migrations_path,
            )

    return True

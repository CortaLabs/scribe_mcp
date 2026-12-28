#!/usr/bin/env python3
"""
Test suite for database migration: docs_json column addition.

Tests Phase 1 implementation of BUG-MANAGE-DOCS-001 fix.
Validates idempotent migration, backfill functionality, and error handling.
"""

import asyncio
import json
import pytest
import sqlite3
import tempfile
from pathlib import Path

from scribe_mcp.storage.sqlite import SQLiteStorage


def run(coro):
    """Helper to run async code in sync tests."""
    return asyncio.run(coro)


@pytest.fixture
def temp_storage(tmp_path):
    """Create a temporary SQLite storage for testing."""
    db_path = tmp_path / "test.db"
    storage = SQLiteStorage(db_path)
    run(storage._initialise())
    yield storage


@pytest.fixture
def temp_storage_no_init(tmp_path):
    """Create a temporary SQLite storage WITHOUT initialization (for testing migration)."""
    db_path = tmp_path / "test.db"
    storage = SQLiteStorage(db_path)
    yield storage


@pytest.fixture
def temp_state_file():
    """Create a temporary state.json file with test data."""
    with tempfile.TemporaryDirectory() as tmpdir:
        state_path = Path(tmpdir) / "state.json"
        state_data = {
            "projects": {
                "test_project_1": {
                    "name": "test_project_1",
                    "root": "/tmp/test1",
                    "progress_log": "/tmp/test1/PROGRESS_LOG.md",
                    "docs": {
                        "architecture": "/tmp/test1/ARCHITECTURE.md",
                        "checklist": "/tmp/test1/CHECKLIST.md"
                    }
                },
                "test_project_2": {
                    "name": "test_project_2",
                    "root": "/tmp/test2",
                    "progress_log": "/tmp/test2/PROGRESS_LOG.md",
                    "docs": {
                        "phase_plan": "/tmp/test2/PHASE_PLAN.md"
                    }
                },
                "test_project_no_docs": {
                    "name": "test_project_no_docs",
                    "root": "/tmp/test3",
                    "progress_log": "/tmp/test3/PROGRESS_LOG.md"
                }
            }
        }

        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump(state_data, f)

        yield state_path


class TestMigrationIdempotency:
    """Test that migration can run multiple times safely."""

    def test_migrate_adds_column_when_missing(self, temp_storage_no_init):
        """Test migration adds column when it doesn't exist."""
        storage = temp_storage_no_init

        # Create table WITHOUT docs_json column (simulate old schema)
        conn = storage._connect()
        try:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS scribe_projects (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE,
                    repo_root TEXT NOT NULL,
                    progress_log_path TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
            """)
            conn.commit()
        finally:
            conn.close()

        # Verify column doesn't exist
        conn = storage._connect()
        try:
            cursor = conn.execute("PRAGMA table_info(scribe_projects);")
            columns = cursor.fetchall()
            column_names = [col[1] for col in columns]
            assert 'docs_json' not in column_names, "Column should not exist before migration"
        finally:
            conn.close()

        # Run migration
        result = run(storage.migrate_add_docs_json_column())
        assert result is True, "Migration should return True when adding column"

        # Verify column was added
        conn = storage._connect()
        try:
            cursor = conn.execute("PRAGMA table_info(scribe_projects);")
            columns = cursor.fetchall()
            column_names = [col[1] for col in columns]
            assert 'docs_json' in column_names, "Column should exist after migration"
        finally:
            conn.close()

    def test_migrate_idempotent(self, temp_storage):
        """Test migration can run multiple times without errors."""
        storage = temp_storage

        # Run migration first time
        result1 = run(storage.migrate_add_docs_json_column())
        assert result1 is True, "First migration should succeed"

        # Run migration second time (idempotent)
        result2 = run(storage.migrate_add_docs_json_column())
        assert result2 is True, "Second migration should succeed (idempotent)"

        # Run migration third time (idempotent)
        result3 = run(storage.migrate_add_docs_json_column())
        assert result3 is True, "Third migration should succeed (idempotent)"

        # Verify column still exists and only one column was created
        conn = storage._connect()
        try:
            cursor = conn.execute("PRAGMA table_info(scribe_projects);")
            columns = cursor.fetchall()
            column_names = [col[1] for col in columns]
            docs_json_count = column_names.count('docs_json')
            assert docs_json_count == 1, "Should have exactly one docs_json column"
        finally:
            conn.close()


class TestBackfillFunctionality:
    """Test backfill from state.json functionality."""

    def test_backfill_populates_docs_json(self, temp_storage, temp_state_file):
        """Test backfill successfully populates docs_json from state.json."""
        storage = temp_storage
        state_path = temp_state_file

        # Insert test projects without docs_json
        conn = storage._connect()
        try:
            conn.execute(
                "INSERT INTO scribe_projects (name, repo_root, progress_log_path) VALUES (?, ?, ?)",
                ("test_project_1", "/tmp/test1", "/tmp/test1/PROGRESS_LOG.md")
            )
            conn.execute(
                "INSERT INTO scribe_projects (name, repo_root, progress_log_path) VALUES (?, ?, ?)",
                ("test_project_2", "/tmp/test2", "/tmp/test2/PROGRESS_LOG.md")
            )
            conn.execute(
                "INSERT INTO scribe_projects (name, repo_root, progress_log_path) VALUES (?, ?, ?)",
                ("test_project_no_docs", "/tmp/test3", "/tmp/test3/PROGRESS_LOG.md")
            )
            conn.commit()
        finally:
            conn.close()

        # Run backfill
        backfilled_count = run(storage.backfill_docs_json_from_state(state_path))
        assert backfilled_count == 2, "Should backfill 2 projects (only those with docs)"

        # Verify docs_json was populated correctly
        conn = storage._connect()
        try:
            # Check test_project_1
            cursor = conn.execute(
                "SELECT docs_json FROM scribe_projects WHERE name = ?",
                ("test_project_1",)
            )
            row = cursor.fetchone()
            assert row is not None, "Project should exist"
            assert row[0] is not None, "docs_json should be populated"

            docs = json.loads(row[0])
            assert docs["architecture"] == "/tmp/test1/ARCHITECTURE.md"
            assert docs["checklist"] == "/tmp/test1/CHECKLIST.md"

            # Check test_project_2
            cursor = conn.execute(
                "SELECT docs_json FROM scribe_projects WHERE name = ?",
                ("test_project_2",)
            )
            row = cursor.fetchone()
            assert row is not None
            assert row[0] is not None

            docs = json.loads(row[0])
            assert docs["phase_plan"] == "/tmp/test2/PHASE_PLAN.md"

            # Check test_project_no_docs (should remain NULL)
            cursor = conn.execute(
                "SELECT docs_json FROM scribe_projects WHERE name = ?",
                ("test_project_no_docs",)
            )
            row = cursor.fetchone()
            assert row is not None
            assert row[0] is None, "Project without docs should have NULL docs_json"
        finally:
            conn.close()

    def test_backfill_missing_state_file(self, temp_storage):
        """Test backfill handles missing state.json gracefully."""
        storage = temp_storage
        nonexistent_path = Path("/nonexistent/state.json")

        # Should not raise exception, just return 0
        backfilled_count = run(storage.backfill_docs_json_from_state(nonexistent_path))
        assert backfilled_count == 0, "Should return 0 for missing state file"

    def test_backfill_skips_nonexistent_projects(self, temp_storage, temp_state_file):
        """Test backfill only updates projects that exist in database."""
        storage = temp_storage
        state_path = temp_state_file

        # Insert only one project (test_project_1)
        conn = storage._connect()
        try:
            conn.execute(
                "INSERT INTO scribe_projects (name, repo_root, progress_log_path) VALUES (?, ?, ?)",
                ("test_project_1", "/tmp/test1", "/tmp/test1/PROGRESS_LOG.md")
            )
            conn.commit()
        finally:
            conn.close()

        # Run backfill (state.json has 3 projects, only 1 in DB)
        backfilled_count = run(storage.backfill_docs_json_from_state(state_path))
        assert backfilled_count == 1, "Should only backfill projects that exist in DB"


class TestErrorHandling:
    """Test error handling and edge cases."""

    def test_backfill_malformed_json(self, temp_storage):
        """Test backfill handles malformed state.json."""
        storage = temp_storage

        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "bad_state.json"
            with open(state_path, 'w') as f:
                f.write("{ invalid json }")

            # Should raise JSONDecodeError
            with pytest.raises(json.JSONDecodeError):
                run(storage.backfill_docs_json_from_state(state_path))

    def test_migration_on_new_database(self, temp_storage):
        """Test migration works correctly on brand new database."""
        storage = temp_storage

        # Verify docs_json column exists (should be created during _initialise)
        conn = storage._connect()
        try:
            cursor = conn.execute("PRAGMA table_info(scribe_projects);")
            columns = cursor.fetchall()
            column_names = [col[1] for col in columns]
            assert 'docs_json' in column_names, "New database should have docs_json column"
        finally:
            conn.close()


class TestIntegration:
    """Integration tests for complete migration workflow."""

    def test_full_migration_workflow(self):
        """Test complete migration: CREATE TABLE -> migrate -> backfill."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "test.db"
            state_path = Path(tmpdir) / "state.json"

            # Create state.json
            state_data = {
                "projects": {
                    "integration_test": {
                        "name": "integration_test",
                        "root": "/tmp/integration",
                        "progress_log": "/tmp/integration/PROGRESS_LOG.md",
                        "docs": {
                            "architecture": "/tmp/integration/ARCH.md"
                        }
                    }
                }
            }
            with open(state_path, 'w') as f:
                json.dump(state_data, f)

            # Create old-schema database
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS scribe_projects (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        name TEXT NOT NULL UNIQUE,
                        repo_root TEXT NOT NULL,
                        progress_log_path TEXT NOT NULL,
                        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    );
                """)
                conn.execute(
                    "INSERT INTO scribe_projects (name, repo_root, progress_log_path) VALUES (?, ?, ?)",
                    ("integration_test", "/tmp/integration", "/tmp/integration/PROGRESS_LOG.md")
                )
                conn.commit()
            finally:
                conn.close()

            # Now run migration workflow
            storage = SQLiteStorage(db_path)

            # Step 1: Add column
            run(storage.migrate_add_docs_json_column())

            # Step 2: Backfill
            backfilled = run(storage.backfill_docs_json_from_state(state_path))
            assert backfilled == 1

            # Verify final state
            conn = storage._connect()
            try:
                cursor = conn.execute(
                    "SELECT docs_json FROM scribe_projects WHERE name = ?",
                    ("integration_test",)
                )
                row = cursor.fetchone()
                assert row is not None
                assert row[0] is not None

                docs = json.loads(row[0])
                assert docs["architecture"] == "/tmp/integration/ARCH.md"
            finally:
                conn.close()


# --- Postgres migration 007: legacy session bindings -------------------------
#
# Migration 007 (c9a988b) raised inside a DO guard whenever a legacy
# session_projects row matched zero or several scribe_projects rows. Numbered
# migrations run at scribe-server startup, so one stale binding killed every
# fresh server before MCP initialize. These tests run the real 007 file against
# a disposable database seeded with the legacy shapes seen live.

_M007_NAME = "sql:007_reliability_receipts.sql"
_M007_ROOT = "/fixture/repo"


def _replace_pg_db_name(dsn: str, db_name: str) -> str:
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(dsn)
    return urlunsplit((parts.scheme, parts.netloc, f"/{db_name}", parts.query, parts.fragment))


@pytest.fixture
def m007_database():
    """A freshly created, dropped-after Postgres database. Never a shared DB."""
    import os
    import uuid

    asyncpg = pytest.importorskip("asyncpg")
    base_dsn = os.getenv("SCRIBE_TEST_POSTGRES_URL")
    if not base_dsn:
        pytest.skip("Set SCRIBE_TEST_POSTGRES_URL to run the Postgres migration 007 regression")
    admin_dsn = os.getenv(
        "SCRIBE_TEST_POSTGRES_ADMIN_URL", _replace_pg_db_name(base_dsn, "postgres")
    )
    db_name = f"scribe_m007_{uuid.uuid4().hex[:10]}"

    async def _admin(sql: str) -> None:
        admin = await asyncpg.connect(admin_dsn)
        try:
            await admin.execute(sql)
        finally:
            await admin.close()

    try:
        run(_admin(f'CREATE DATABASE "{db_name}";'))
    except asyncpg.InsufficientPrivilegeError:
        pytest.skip("Migration 007 regression needs CREATEDB; it never runs against a shared DB")
    try:
        yield _replace_pg_db_name(base_dsn, db_name)
    finally:
        run(_admin(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE);'))


async def _bootstrap_pre_007(conn, tmp_path: Path) -> None:
    import shutil

    from scribe_mcp.storage.postgres import schema as schema_mod

    pre_dir = tmp_path / "pre_007_migrations"
    pre_dir.mkdir()
    for path in sorted(schema_mod.MIGRATIONS_PATH.iterdir()):
        if path.suffix == ".sql" and path.name < "007_":
            shutil.copy(path, pre_dir / path.name)
    await schema_mod.ensure_schema_on_connection(
        conn=conn, schema_name="scribe", migrations_path=pre_dir
    )


async def _seed_legacy_bindings(conn) -> None:
    await conn.executemany(
        """
        INSERT INTO scribe_projects (name, repo_root, project_key, progress_log_path)
        VALUES ($1, $2, $3, $4);
        """,
        [
            ("normal", _M007_ROOT, "key-normal", "/fixture/normal.md"),
            ("dup", _M007_ROOT, "key-dup-a", "/fixture/dup-a.md"),
            ("dup", _M007_ROOT, "key-dup-b", "/fixture/dup-b.md"),
            ("nokey", _M007_ROOT, None, "/fixture/nokey.md"),
            ("foreign", "/fixture/other", "key-foreign", "/fixture/foreign.md"),
        ],
    )
    await conn.executemany(
        "INSERT INTO scribe_sessions (session_id, repo_root) VALUES ($1, $2);",
        [
            (sid, _M007_ROOT)
            for sid in ("s-normal", "s-zero", "s-many", "s-unnamed", "s-nokey", "s-new")
        ],
    )
    await conn.executemany(
        "INSERT INTO session_projects (session_id, project_name) VALUES ($1, $2);",
        [
            ("s-normal", "normal"),
            ("s-zero", "ghost"),
            ("s-many", "dup"),
            ("s-unnamed", None),
            ("s-nokey", "nokey"),
        ],
    )
    await conn.execute(
        "ALTER TABLE session_projects DROP CONSTRAINT session_projects_session_id_fkey;"
    )
    await conn.execute(
        "INSERT INTO session_projects (session_id, project_name) VALUES ('s-missing', 'normal');"
    )


async def _bindings(conn) -> dict:
    rows = await conn.fetch(
        """
        SELECT session_id, project_name, project_key, binding_generation,
               binding_state, binding_state_reason
        FROM session_projects;
        """
    )
    return {row["session_id"]: dict(row) for row in rows}


@pytest.mark.postgres
@pytest.mark.regression
def test_migration_007_classifies_unresolved_legacy_bindings_instead_of_refusing_startup(
    m007_database, tmp_path
):
    import asyncpg

    from scribe_mcp.storage.postgres import schema as schema_mod

    async def body() -> None:
        conn = await asyncpg.connect(m007_database)
        try:
            await _bootstrap_pre_007(conn, tmp_path)
            await _seed_legacy_bindings(conn)

            # The startup path: pending numbered migrations, 007 included.
            await schema_mod.ensure_schema_on_connection(conn=conn, schema_name="scribe")
            ledger_before = dict(
                await conn.fetchrow(
                    "SELECT name, completed_at FROM scribe_migrations WHERE name = $1;",
                    _M007_NAME,
                )
            )

            bindings = await _bindings(conn)
            assert set(bindings) == {
                "s-normal",
                "s-zero",
                "s-many",
                "s-unnamed",
                "s-nokey",
                "s-missing",
            }
            assert bindings["s-normal"] == {
                "session_id": "s-normal",
                "project_name": "normal",
                "project_key": "key-normal",
                "binding_generation": 1,
                "binding_state": "resolved",
                "binding_state_reason": None,
            }
            # Unresolved bindings keep their legacy project_name and get no guessed key.
            for session_id, name, reason in (
                ("s-zero", "ghost", "project_identity_zero_matches"),
                ("s-many", "dup", "project_identity_ambiguous"),
                ("s-unnamed", None, "project_name_absent"),
                ("s-nokey", "nokey", "project_key_missing"),
                ("s-missing", "normal", "session_missing"),
            ):
                row = bindings[session_id]
                assert row["project_name"] == name
                assert row["project_key"] is None
                assert row["binding_state"] == "unresolved"
                assert row["binding_state_reason"] == reason
                assert row["binding_generation"] == 1

            # Unusable for writes: a forced promotion without a key is re-classified
            # unresolved, the table refuses a keyed row marked unresolved, and a
            # durable write keyed by the binding's project key cannot land.
            await conn.execute(
                "UPDATE session_projects SET binding_state = 'resolved', "
                "binding_state_reason = NULL WHERE session_id = 's-zero';"
            )
            forced = (await _bindings(conn))["s-zero"]
            assert forced["binding_state"] == "unresolved"
            assert forced["project_key"] is None
            await conn.execute(
                "ALTER TABLE session_projects DISABLE TRIGGER session_projects_classify_binding;"
            )
            try:
                with pytest.raises(asyncpg.CheckViolationError):
                    await conn.execute(
                        "UPDATE session_projects SET project_key = 'key-dup-a' "
                        "WHERE session_id = 's-many';"
                    )
            finally:
                await conn.execute(
                    "ALTER TABLE session_projects ENABLE TRIGGER session_projects_classify_binding;"
                )
            with pytest.raises(asyncpg.NotNullViolationError):
                await conn.execute(
                    """
                    INSERT INTO background_receipts (
                        operation_id, canonical_project_key, lane, idempotency_key,
                        payload_digest, payload_bytes, durability_class, state
                    )
                    SELECT 'op-1', project_key, 'durable', 'idem-1',
                           repeat('0', 64), 0, 'durable', 'accepted'
                    FROM session_projects WHERE session_id = 's-many';
                    """
                )

            # Re-applying 007 (a crash between the SQL and its ledger row) is a no-op.
            migration_sql = (schema_mod.MIGRATIONS_PATH / "007_reliability_receipts.sql").read_text(
                encoding="utf-8"
            )
            assert "COALESCE(NEW.binding_generation" not in migration_sql
            assert "NEW.binding_generation := 1;" in migration_sql
            assert "NEW.binding_generation := OLD.binding_generation;" in migration_sql
            assert "project_key_mismatch" in migration_sql
            await conn.execute(migration_sql)
            assert await _bindings(conn) == bindings
            await schema_mod.ensure_schema_on_connection(conn=conn, schema_name="scribe")
            ledger_after = dict(
                await conn.fetchrow(
                    "SELECT name, completed_at FROM scribe_migrations WHERE name = $1;",
                    _M007_NAME,
                )
            )
            assert ledger_after == ledger_before
            assert await conn.fetchval(
                "SELECT COUNT(*) FROM scribe_migrations WHERE name = $1;", _M007_NAME
            ) == 1

            # Caller identity fields are assertions, never authority. Generation is
            # owned by the trigger. A supplied key must agree with the name of the
            # project it selects; only a name without a key is looked up in the
            # session repository.
            await conn.execute(
                "UPDATE session_projects SET binding_generation = 999 "
                "WHERE session_id = 's-normal';"
            )
            assert (await _bindings(conn))["s-normal"]["binding_generation"] == 1

            await conn.execute(
                """
                UPDATE session_projects
                SET project_name = 'normal', project_key = 'key-dup-a',
                    binding_generation = 999, binding_state = 'resolved',
                    binding_state_reason = NULL
                WHERE session_id = 's-zero';
                """
            )
            forged = (await _bindings(conn))["s-zero"]
            assert forged["project_key"] is None
            assert forged["binding_state"] == "unresolved"
            assert forged["binding_state_reason"] == "project_key_mismatch"
            assert forged["binding_generation"] == 2

            await conn.execute(
                """
                UPDATE session_projects
                SET project_name = 'foreign', project_key = 'key-foreign',
                    binding_generation = 1000, binding_state = 'resolved',
                    binding_state_reason = NULL
                WHERE session_id = 's-many';
                """
            )
            foreign = (await _bindings(conn))["s-many"]
            # From 008 on an exact key and name select that project in any root.
            assert foreign["project_key"] == "key-foreign"
            assert foreign["binding_state"] == "resolved"
            assert foreign["binding_state_reason"] is None
            assert foreign["binding_generation"] == 2

            # The name alone still never leaves the session root.
            await conn.execute(
                "INSERT INTO scribe_sessions (session_id, repo_root) VALUES ('s-name', $1);",
                _M007_ROOT,
            )
            await conn.execute(
                "INSERT INTO session_projects (session_id, project_name) "
                "VALUES ('s-name', 'foreign');"
            )
            named = (await _bindings(conn))["s-name"]
            assert named["project_key"] is None
            assert named["binding_state_reason"] == "project_identity_zero_matches"

            await conn.execute(
                """
                UPDATE session_projects
                SET project_key = NULL, binding_generation = 1000
                WHERE session_id = 's-zero';
                """
            )
            rebound = (await _bindings(conn))["s-zero"]
            assert rebound["project_key"] == "key-normal"
            assert rebound["binding_state"] == "resolved"
            assert rebound["binding_state_reason"] is None
            assert rebound["binding_generation"] == 3

            await conn.execute(
                """
                INSERT INTO session_projects (
                    session_id, project_name, project_key, binding_generation,
                    binding_state, binding_state_reason
                ) VALUES ('s-new', 'normal', 'key-normal', 777, 'resolved', NULL);
                """
            )
            inserted = (await _bindings(conn))["s-new"]
            assert inserted["project_key"] == "key-normal"
            assert inserted["binding_state"] == "resolved"
            assert inserted["binding_generation"] == 1

            expected_columns = [
                "operation_id",
                "canonical_project_key",
                "lane",
                "idempotency_key",
                "payload_digest",
                "payload_bytes",
                "durability_class",
                "state",
                "state_version",
                "attempt_count",
                "next_attempt_at",
                "lease_owner",
                "lease_expires_at",
                "fencing_token",
                "cancel_requested",
                "result_ref",
                "error_code",
                "created_at",
                "updated_at",
            ]
            columns = await conn.fetch(
                """
                SELECT column_name, is_nullable
                FROM information_schema.columns
                WHERE table_schema = 'scribe' AND table_name = 'background_receipts'
                ORDER BY ordinal_position;
                """
            )
            assert [row["column_name"] for row in columns] == expected_columns
            nullable = {row["column_name"] for row in columns if row["is_nullable"] == "YES"}
            assert nullable == {
                "next_attempt_at",
                "lease_owner",
                "lease_expires_at",
                "result_ref",
                "error_code",
            }

            constraints = await conn.fetch(
                """
                SELECT c.contype, array_agg(a.attname ORDER BY u.ordinality) AS columns
                FROM pg_constraint AS c
                JOIN unnest(c.conkey) WITH ORDINALITY AS u(attnum, ordinality) ON TRUE
                JOIN pg_attribute AS a
                  ON a.attrelid = c.conrelid AND a.attnum = u.attnum
                WHERE c.conrelid = 'background_receipts'::regclass
                  AND c.contype IN ('p', 'u')
                GROUP BY c.oid, c.contype;
                """
            )
            keyed_constraints = {
                (
                    row["contype"].decode()
                    if isinstance(row["contype"], bytes)
                    else row["contype"],
                    tuple(row["columns"]),
                )
                for row in constraints
            }
            assert ("p", ("operation_id",)) in keyed_constraints
            assert ("u", ("canonical_project_key", "idempotency_key")) in keyed_constraints

            index_defs = {
                row["indexname"]: row["indexdef"]
                for row in await conn.fetch(
                    """
                    SELECT indexname, indexdef
                    FROM pg_indexes
                    WHERE schemaname = 'scribe' AND tablename = 'background_receipts';
                    """
                )
            }
            for name, tokens in {
                "idx_background_receipts_claim": (
                    "canonical_project_key", "lane", "state", "next_attempt_at", "created_at"
                ),
                "idx_background_receipts_state_lease": ("state", "lease_expires_at"),
                "idx_background_receipts_project_state": (
                    "canonical_project_key", "state", "payload_bytes"
                ),
            }.items():
                assert name in index_defs
                assert all(token in index_defs[name] for token in tokens)

            invalid_rows = [
                ("accepted-next", "accepted", 1, 0, "NOW()", None, None, None),
                ("leased-owner", "leased", 3, 1, None, None, None, None),
                ("retry-next", "retry_wait", 4, 1, None, None, None, None),
                ("success-result", "succeeded", 4, 1, None, None, None, None),
                ("failed-error", "failed_terminal", 4, 1, None, None, None, None),
            ]
            for operation_id, state, version, attempts, next_sql, owner, result, error in invalid_rows:
                with pytest.raises(asyncpg.CheckViolationError):
                    await conn.execute(
                        f"""
                        INSERT INTO background_receipts (
                            operation_id, canonical_project_key, lane, idempotency_key,
                            payload_digest, payload_bytes, durability_class, state,
                            state_version, attempt_count, next_attempt_at, lease_owner,
                            lease_expires_at, fencing_token, result_ref, error_code
                        ) VALUES (
                            $1, 'key-normal', 'durable', $1, repeat('0', 64), 0,
                            'durable', $2, $3, $4, {next_sql or 'NULL'}, $5::TEXT,
                            CASE WHEN $5::TEXT IS NULL THEN NULL ELSE NOW() END,
                            $4, $6::TEXT, $7::TEXT
                        );
                        """,
                        operation_id,
                        state,
                        version,
                        attempts,
                        owner,
                        result,
                        error,
                    )
        finally:
            await conn.close()

    run(body())


@pytest.mark.postgres
@pytest.mark.regression
def test_migration_007_keeps_the_legacy_postgres_binding_writer_working(
    m007_database, tmp_path
):
    """Older servers still write project_name only; 007 must not reject them."""
    import asyncpg

    from scribe_mcp.storage.postgres import PostgresStorage

    async def body() -> None:
        conn = await asyncpg.connect(m007_database)
        try:
            await _bootstrap_pre_007(conn, tmp_path)
            await _seed_legacy_bindings(conn)
        finally:
            await conn.close()

        storage = PostgresStorage(m007_database, schema_name="scribe", pool_min_size=1, pool_max_size=2)
        await storage.setup()
        try:
            # The statement older servers run, kept verbatim: this server binds by key.
            for session_id, name in (("s-new", "normal"), ("s-normal", "ghost"), ("s-zero", "normal")):
                await storage._execute(
                    """
                    INSERT INTO session_projects (session_id, project_name, updated_at)
                    VALUES ($1, $2, NOW())
                    ON CONFLICT(session_id) DO UPDATE SET
                        project_name = EXCLUDED.project_name,
                        updated_at = NOW();
                    """,
                    session_id,
                    name,
                )
            assert await storage.get_session_project("s-normal") is None
        finally:
            await storage.close()

        conn = await asyncpg.connect(m007_database)
        try:
            await conn.execute("SET search_path TO scribe, public;")
            bindings = await _bindings(conn)
            # setup() canonicalizes project keys after migrations run.
            normal_key = await conn.fetchval(
                "SELECT project_key FROM scribe_projects WHERE name = 'normal';"
            )
        finally:
            await conn.close()

        assert normal_key
        assert bindings["s-new"]["binding_state"] == "resolved"
        assert bindings["s-new"]["project_key"] == normal_key
        assert bindings["s-new"]["binding_generation"] == 1
        # A rebind to a name with no project demotes the binding instead of keeping a stale key.
        assert bindings["s-normal"]["project_key"] is None
        assert bindings["s-normal"]["binding_state"] == "unresolved"
        assert bindings["s-normal"]["binding_state_reason"] == "project_identity_zero_matches"
        assert bindings["s-normal"]["binding_generation"] == 2
        # Rebinding an unresolved binding to a real project resolves it.
        assert bindings["s-zero"]["project_key"] == normal_key
        assert bindings["s-zero"]["binding_state"] == "resolved"
        assert bindings["s-zero"]["binding_generation"] == 2

    run(body())


@pytest.mark.postgres
@pytest.mark.regression
@pytest.mark.storage
def test_postgres_fresh_bootstrap_repeated_binding_authority(m007_database) -> None:
    """Fresh init and migration 007 twice preserve valid, forged, and foreign outcomes."""
    import asyncpg

    from scribe_mcp.storage.postgres import schema as schema_mod

    async def body() -> None:
        conn = await asyncpg.connect(m007_database)
        try:
            await schema_mod.ensure_schema_on_connection(conn=conn, schema_name="scribe")
            await schema_mod.ensure_schema_on_connection(conn=conn, schema_name="scribe")

            ledger_before = [
                tuple(row)
                for row in await conn.fetch(
                    "SELECT name, completed_at FROM scribe_migrations ORDER BY name;"
                )
            ]
            assert any(name == _M007_NAME for name, _ in ledger_before)
            assert await conn.fetchval(
                "SELECT to_regclass('scribe.scribe_schema_readiness') IS NOT NULL;"
            )
            assert await conn.fetchval(
                """
                SELECT t.tgenabled = 'O'
                FROM pg_trigger AS t
                JOIN pg_class AS c ON c.oid = t.tgrelid
                JOIN pg_namespace AS n ON n.oid = c.relnamespace
                WHERE n.nspname = 'scribe'
                  AND c.relname = 'session_projects'
                  AND t.tgname = 'session_projects_classify_binding';
                """
            )

            await conn.executemany(
                "INSERT INTO scribe_projects (name, repo_root, project_key, progress_log_path) "
                "VALUES ($1, $2, $3, $4);",
                [
                    ("alpha", "/fixture/repo", "pk-alpha", "/fixture/alpha.md"),
                    ("beta", "/fixture/foreign", "pk-beta", "/fixture/beta.md"),
                ],
            )
            await conn.executemany(
                "INSERT INTO scribe_sessions (session_id, repo_root) VALUES ($1, $2);",
                [
                    ("s-valid", "/fixture/repo"),
                    ("s-forged", "/fixture/repo"),
                    ("s-foreign", "/fixture/repo"),
                    ("s-name", "/fixture/repo"),
                ],
            )
            await conn.execute(
                "INSERT INTO session_projects (session_id, project_name) VALUES ('s-name', 'beta');"
            )
            await conn.executemany(
                """
                INSERT INTO session_projects (
                    session_id, project_name, project_key, binding_generation,
                    binding_state, binding_state_reason
                ) VALUES ($1, $2, $3, 500, 'resolved', NULL);
                """,
                [
                    ("s-valid", "alpha", "pk-alpha"),
                    ("s-forged", "alpha", "pk-forged"),
                    ("s-foreign", "beta", "pk-beta"),
                ],
            )

            bindings_before = await _bindings(conn)
            assert bindings_before["s-valid"]["project_key"] == "pk-alpha"
            assert bindings_before["s-valid"]["binding_state"] == "resolved"
            assert bindings_before["s-valid"]["binding_generation"] == 1
            assert bindings_before["s-forged"]["project_key"] is None
            assert bindings_before["s-forged"]["binding_state_reason"] == "project_key_mismatch"
            assert bindings_before["s-forged"]["binding_generation"] == 1
            # From 008 on an exact key and name select that project in any root,
            # while the name alone never leaves the session root.
            assert bindings_before["s-foreign"]["project_key"] == "pk-beta"
            assert bindings_before["s-foreign"]["binding_state"] == "resolved"
            assert bindings_before["s-foreign"]["binding_generation"] == 1
            assert bindings_before["s-name"]["project_key"] is None
            assert bindings_before["s-name"]["binding_state_reason"] == "project_identity_zero_matches"

            constraints_before = await conn.fetch(
                """
                SELECT contype, conname, pg_get_constraintdef(oid)
                FROM pg_constraint
                WHERE conrelid = 'scribe.session_projects'::regclass
                ORDER BY contype, conname;
                """
            )
            migration_sql = await asyncio.to_thread(
                (schema_mod.MIGRATIONS_PATH / "007_reliability_receipts.sql").read_text,
                encoding="utf-8",
            )
            await conn.execute(migration_sql)
            await conn.execute(migration_sql)
            await schema_mod.ensure_schema_on_connection(conn=conn, schema_name="scribe")

            assert await _bindings(conn) == bindings_before
            assert await conn.fetch(
                """
                SELECT contype, conname, pg_get_constraintdef(oid)
                FROM pg_constraint
                WHERE conrelid = 'scribe.session_projects'::regclass
                ORDER BY contype, conname;
                """
            ) == constraints_before
            ledger_after = [
                tuple(row)
                for row in await conn.fetch(
                    "SELECT name, completed_at FROM scribe_migrations ORDER BY name;"
                )
            ]
            assert ledger_after == ledger_before
            assert await conn.fetchval(
                "SELECT COUNT(*) FROM scribe_migrations WHERE name = $1;", _M007_NAME
            ) == 1
        finally:
            await conn.close()

    run(body())


# --- Postgres migration 008: the project key decides a binding ----------------

_M008_FILE = "008_session_binding_api.sql"
_M008_HOME = "/fixture/repo"
_M008_AWAY = "/fixture/away"
_CLASSIFIER = "session_projects_classify_binding"


def _classifier_body(sql_text: str) -> str:
    """The text between the classifier's dollar quotes, as pg_proc stores it."""
    start = sql_text.index(f"CREATE OR REPLACE FUNCTION {_CLASSIFIER}()")
    open_quote = sql_text.index("$$", start) + 2
    return sql_text[open_quote : sql_text.index("$$;", open_quote)]


async def _installed_body(conn) -> str:
    rows = await conn.fetch(
        """
        SELECT p.prosrc
        FROM pg_proc AS p
        JOIN pg_namespace AS n ON n.oid = p.pronamespace
        WHERE n.nspname = 'scribe' AND p.proname = $1;
        """,
        _CLASSIFIER,
    )
    assert len(rows) == 1
    return rows[0]["prosrc"]


async def _enabled_triggers(conn) -> list:
    return [
        (row["tgname"], row["enabled"])
        for row in await conn.fetch(
            """
            SELECT tgname, tgenabled::text AS enabled
            FROM pg_trigger
            WHERE tgrelid = 'scribe.session_projects'::regclass AND NOT tgisinternal
            ORDER BY tgname;
            """
        )
    ]


def _pre_008_migrations(tmp_path: Path) -> Path:
    import shutil

    from scribe_mcp.storage.postgres import schema as schema_mod

    target = tmp_path / "pre_008_migrations"
    target.mkdir()
    for path in sorted(schema_mod.MIGRATIONS_PATH.iterdir()):
        if path.suffix == ".sql" and path.name < "008_":
            shutil.copy(path, target / path.name)
    return target


async def _start(conn, **kwargs) -> None:
    from scribe_mcp.storage.postgres import schema as schema_mod

    await schema_mod.ensure_schema_on_connection(conn=conn, schema_name="scribe", **kwargs)


async def _add_projects(conn, *projects) -> None:
    await conn.executemany(
        "INSERT INTO scribe_projects (name, repo_root, project_key, progress_log_path) "
        "VALUES ($1, $2, $3, '/fixture/log.md');",
        list(projects),
    )


async def _add_sessions(conn, *session_ids: str) -> None:
    await conn.executemany(
        "INSERT INTO scribe_sessions (session_id, repo_root) VALUES ($1, $2);",
        [(session_id, _M008_HOME) for session_id in session_ids],
    )


async def _bind(conn, session_id: str, name, key=None) -> dict:
    await conn.execute(
        """
        INSERT INTO session_projects (session_id, project_name, project_key)
        VALUES ($1, $2, $3);
        """,
        session_id,
        name,
        key,
    )
    return (await _bindings(conn))[session_id]


async def _update(conn, session_id: str, assignments: str, *args) -> dict:
    await conn.execute(
        f"UPDATE session_projects SET {assignments} WHERE session_id = $1;", session_id, *args
    )
    return (await _bindings(conn))[session_id]


async def _row_versions(conn) -> list:
    """Every column plus the physical row version, so a same-value rewrite shows."""
    return [
        tuple(row)
        for row in await conn.fetch(
            "SELECT ctid::text, xmin::text, * FROM session_projects ORDER BY session_id;"
        )
    ]


async def _ledger(conn) -> dict:
    return {
        row["name"]: row["completed_at"]
        for row in await conn.fetch("SELECT name, completed_at FROM scribe_migrations;")
    }


def _outcome(row: dict) -> tuple:
    return (
        row["project_name"],
        row["project_key"],
        row["binding_state"],
        row["binding_state_reason"],
        row["binding_generation"],
    )


@pytest.mark.postgres
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.parametrize("starting_point", ["empty", "before_007", "at_007"])
def test_migration_008_every_starting_point_installs_one_cross_root_classifier(
    m007_database, tmp_path, starting_point
):
    import asyncpg

    from scribe_mcp.storage.postgres import schema as schema_mod

    async def body() -> None:
        conn = await asyncpg.connect(m007_database)
        try:
            if starting_point == "before_007":
                await _bootstrap_pre_007(conn, tmp_path)
            elif starting_point == "at_007":
                await _start(conn, migrations_path=_pre_008_migrations(tmp_path))
            await _start(conn)
            await _start(conn)

            await _add_projects(conn, ("away", _M008_AWAY, "pk-away"))
            await _add_sessions(conn, "s-cross")
            row = await _bind(conn, "s-cross", "away", "pk-away")
            assert _outcome(row) == ("away", "pk-away", "resolved", None, 1)
            assert await _enabled_triggers(conn) == [(_CLASSIFIER, "O")]

            installed = await _installed_body(conn)
            assert installed == _classifier_body(
                (schema_mod.MIGRATIONS_PATH / _M008_FILE).read_text(encoding="utf-8")
            )
            assert installed == _classifier_body(
                schema_mod.SCHEMA_PATH.read_text(encoding="utf-8")
            )
        finally:
            await conn.close()

    run(body())


@pytest.mark.postgres
@pytest.mark.regression
@pytest.mark.storage
def test_migration_008_alone_replaces_the_007_classifier(m007_database, tmp_path):
    """Without init.sql in the way: the 008 file by itself changes the function."""
    import asyncpg

    from scribe_mcp.storage.postgres import schema as schema_mod

    async def body() -> None:
        conn = await asyncpg.connect(m007_database)
        try:
            await _start(conn, migrations_path=_pre_008_migrations(tmp_path))
            await _add_projects(conn, ("away", _M008_AWAY, "pk-away"))
            await _add_sessions(conn, "s-old", "s-new")
            assert (await _bind(conn, "s-old", "away", "pk-away"))["binding_state"] == "unresolved"
            before = await _row_versions(conn)

            sql_008 = (schema_mod.MIGRATIONS_PATH / _M008_FILE).read_text(encoding="utf-8")
            await conn.execute(sql_008)
            await conn.execute(sql_008)

            assert await _row_versions(conn) == before
            assert await _installed_body(conn) == _classifier_body(sql_008)
            assert await _enabled_triggers(conn) == [(_CLASSIFIER, "O")]
            row = await _bind(conn, "s-new", "away", "pk-away")
            assert _outcome(row) == ("away", "pk-away", "resolved", None, 1)
        finally:
            await conn.close()

    run(body())


@pytest.mark.postgres
@pytest.mark.regression
@pytest.mark.storage
def test_migration_008_upgrade_and_reapply_rewrite_no_row(m007_database, tmp_path):
    import asyncpg

    from scribe_mcp.storage.postgres import schema as schema_mod

    async def body() -> None:
        conn = await asyncpg.connect(m007_database)
        try:
            await _start(conn, migrations_path=_pre_008_migrations(tmp_path))
            await _add_projects(
                conn,
                ("home", _M008_HOME, "pk-home"),
                ("away", _M008_AWAY, "pk-away"),
            )
            await _add_sessions(conn, "s-resolved", "s-zero", "s-cleared")
            await _bind(conn, "s-resolved", "home", "pk-home")
            await _bind(conn, "s-zero", "away", "pk-away")
            await _bind(conn, "s-cleared", None)
            await conn.execute("ALTER TABLE session_projects ADD COLUMN extension_note TEXT;")
            await conn.execute(
                "CREATE INDEX idx_extension_note ON session_projects (extension_note);"
            )
            await _update(conn, "s-resolved", "extension_note = 'kept'")
            rows_before = await _row_versions(conn)
            ledger_before = await _ledger(conn)

            await _start(conn)
            ledger_upgraded = await _ledger(conn)
            assert set(ledger_upgraded) - set(ledger_before) == {f"sql:{_M008_FILE}"}
            assert {name: ledger_upgraded[name] for name in ledger_before} == ledger_before

            await _start(conn)
            await conn.execute(
                (schema_mod.MIGRATIONS_PATH / _M008_FILE).read_text(encoding="utf-8")
            )
            assert await _ledger(conn) == ledger_upgraded
            assert await _row_versions(conn) == rows_before
            assert await conn.fetchval("SELECT to_regclass('scribe.idx_extension_note') IS NOT NULL;")
        finally:
            await conn.close()

    run(body())


@pytest.mark.postgres
@pytest.mark.regression
@pytest.mark.storage
def test_migration_008_supplied_key_must_match_one_project_and_its_name(m007_database):
    import asyncpg

    async def body() -> None:
        conn = await asyncpg.connect(m007_database)
        try:
            await _start(conn)
            await _add_projects(
                conn,
                ("same", _M008_HOME, "pk-same-home"),
                ("same", _M008_AWAY, "pk-same-away"),
                ("away", _M008_AWAY, "pk-away"),
                ("twice", _M008_HOME, "pk-twice"),
                ("twice", _M008_AWAY, "pk-twice"),
            )
            cases = {
                # session id: (name, supplied key, stored key, reason)
                "s-away": ("same", "pk-same-away", "pk-same-away", None),
                "s-home": ("same", "pk-same-home", "pk-same-home", None),
                "s-wrong-name": ("same", "pk-away", None, "project_key_mismatch"),
                "s-unknown": ("same", "pk-nowhere", None, "project_key_mismatch"),
                "s-padded": ("away", " pk-away ", None, "project_key_mismatch"),
                "s-other-case": ("SAME", "pk-same-home", None, "project_key_mismatch"),
                "s-padded-name": (" same ", "pk-same-home", None, "project_key_mismatch"),
                "s-blank": ("same", "   ", None, "project_key_missing"),
                "s-empty": ("same", "", None, "project_key_missing"),
                "s-unnamed": (None, "pk-away", None, "project_name_absent"),
                "s-duplicate": ("twice", "pk-twice", None, "project_identity_ambiguous"),
                # Name only: the session root alone, never another root.
                "s-name": ("same", None, "pk-same-home", None),
                "s-name-away": ("away", None, None, "project_identity_zero_matches"),
            }
            await _add_sessions(conn, *cases)
            for session_id, (name, supplied, stored, reason) in cases.items():
                row = await _bind(conn, session_id, name, supplied)
                state = "resolved" if stored else "unresolved"
                assert _outcome(row) == (name, stored, state, reason, 1), session_id

            await conn.execute(
                "ALTER TABLE session_projects DROP CONSTRAINT session_projects_session_id_fkey;"
            )
            orphan = await _bind(conn, "s-gone", "away", "pk-away")
            assert _outcome(orphan) == ("away", None, "unresolved", "session_missing", 1)
        finally:
            await conn.close()

    run(body())


@pytest.mark.postgres
@pytest.mark.regression
@pytest.mark.storage
def test_migration_008_generation_follows_cross_root_binding_changes_only(m007_database):
    import asyncpg

    async def body() -> None:
        conn = await asyncpg.connect(m007_database)
        try:
            await _start(conn)
            await _add_projects(
                conn,
                ("home", _M008_HOME, "pk-home"),
                ("away", _M008_AWAY, "pk-away"),
                ("same", _M008_HOME, "pk-same-home"),
                ("same", _M008_AWAY, "pk-same-away"),
            )
            await _add_sessions(conn, "s-life", "s-key", "s-rename", "s-names", "s-reason")
            await _bind(conn, "s-life", "away", "pk-away")

            touched = await _update(conn, "s-life", "updated_at = NOW(), binding_generation = 900")
            assert _outcome(touched) == ("away", "pk-away", "resolved", None, 1)

            changed = await _update(
                conn, "s-life", "project_name = 'home', project_key = 'pk-home'"
            )
            assert _outcome(changed) == ("home", "pk-home", "resolved", None, 2)

            # A changed name with the old key still in the row is a name write:
            # it stays in the session root.
            by_name = await _update(conn, "s-life", "project_name = 'away'")
            assert _outcome(by_name) == (
                "away", None, "unresolved", "project_identity_zero_matches", 3
            )

            cleared = await _update(conn, "s-life", "project_name = NULL, project_key = 'pk-away'")
            assert _outcome(cleared) == (None, None, "unresolved", "project_name_absent", 4)
            again = await _update(conn, "s-life", "project_name = NULL")
            assert _outcome(again) == _outcome(cleared)

            rebound = await _update(
                conn, "s-life", "project_name = 'away', project_key = 'pk-away'"
            )
            assert _outcome(rebound) == ("away", "pk-away", "resolved", None, 5)

            # Only the key changes: two projects share the name.
            await _bind(conn, "s-key", "same", "pk-same-home")
            for key, generation in (
                ("pk-same-away", 2),
                ("pk-same-away", 2),
                ("pk-same-home", 3),
            ):
                moved = await _update(conn, "s-key", "project_key = $2", key)
                assert _outcome(moved) == ("same", key, "resolved", None, generation)

            # A new name with the key taken off in one write is a name write.
            await _bind(conn, "s-rename", "away", "pk-away")
            renamed = await _update(
                conn, "s-rename", "project_name = 'home', project_key = NULL"
            )
            assert _outcome(renamed) == ("home", "pk-home", "resolved", None, 2)

            # Only the name changes: both names are unresolved for the same reason.
            await _bind(conn, "s-names", "ghost-a")
            for _ in range(2):
                other = await _update(conn, "s-names", "project_name = 'ghost-b'")
                assert _outcome(other) == (
                    "ghost-b", None, "unresolved", "project_identity_zero_matches", 2
                )

            # Only the reason changes: the same name, now with an unknown key.
            unkeyed = await _bind(conn, "s-reason", "ghost")
            assert _outcome(unkeyed) == (
                "ghost", None, "unresolved", "project_identity_zero_matches", 1
            )
            for _ in range(2):
                keyed = await _update(conn, "s-reason", "project_key = 'pk-nowhere'")
                assert _outcome(keyed) == (
                    "ghost", None, "unresolved", "project_key_mismatch", 2
                )
        finally:
            await conn.close()

    run(body())


@pytest.mark.postgres
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.parametrize(
    ("assignments", "reason"),
    [
        # A later ordinary write still carries the key of the deleted project.
        ("updated_at = NOW()", "project_key_mismatch"),
        # The key is taken off the row while the name stays.
        ("project_key = NULL", "project_key_missing"),
    ],
)
def test_migration_008_update_that_loses_the_target_does_not_repoint(
    m007_database, assignments, reason
):
    import asyncpg

    async def body() -> None:
        conn = await asyncpg.connect(m007_database)
        try:
            await _start(conn)
            await _add_projects(
                conn,
                ("same", _M008_HOME, "pk-same-home"),
                ("same", _M008_AWAY, "pk-same-away"),
            )
            await _add_sessions(conn, "s-target", "s-sibling")
            await _bind(conn, "s-target", "same", "pk-same-away")
            await _bind(conn, "s-sibling", "same", "pk-same-home")
            sibling_before = (await _row_versions(conn))[0]

            await conn.execute("DELETE FROM scribe_projects WHERE project_key = 'pk-same-away';")
            row = await _update(conn, "s-target", assignments)

            assert _outcome(row) == ("same", None, "unresolved", reason, 2)
            assert (await _row_versions(conn))[0] == sibling_before
        finally:
            await conn.close()

    run(body())


if __name__ == "__main__":
    pytest.main([__file__, "-v"])

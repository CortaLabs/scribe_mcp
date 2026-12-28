from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sqlite3
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import asyncpg
import pytest

from scribe_mcp.storage.postgres import schema as postgres_schema
from scribe_mcp.storage.pool import SQLiteConnectionPool
from scribe_mcp.storage.sqlite import SQLiteStorage
from scribe_mcp.storage.sqlite import internals as sqlite_internals
from scribe_mcp.storage.sqlite import schema as sqlite_schema
from scribe_mcp.storage.models import compute_project_key, compute_repo_id


_BOUNDARY = "-- scribe:statement-boundary"


class _SchemaRecorder:
    def __init__(self, *, fail_on: str | None = None, error: Exception | None = None) -> None:
        self.calls: list[tuple[str, tuple[object, ...]]] = []
        self.fail_on = fail_on
        self.error = error

    async def execute(self, query: str, *args: object) -> None:
        self.calls.append((query, args))
        if self.fail_on is not None and self.fail_on in query:
            assert self.error is not None
            raise self.error
        if "CREATE OR REPLACE FUNCTION session_projects_classify_binding()" in query:
            assert "RETURN NEW;" in query
            assert query.rstrip().endswith("$$;"), "the classifier must be sent as a whole unit"

    async def fetchval(self, query: str, *args: object) -> object:
        self.calls.append((query, args))
        return None


def _write_migrations(tmp_path: Path) -> Path:
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    (migrations / "001_after_init.sql").write_text("SELECT 'migration';", encoding="utf-8")
    return migrations


def _write_init(tmp_path: Path, *statements: str) -> Path:
    schema_path = tmp_path / "init.sql"
    schema_path.write_text(f"\n{_BOUNDARY}\n".join(statements), encoding="utf-8")
    return schema_path


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_fresh_init_uses_migration_008_binding_classifier(test_agent: str) -> None:
    init_sql = postgres_schema.SCHEMA_PATH.read_text(encoding="utf-8")
    migration_sql = (
        postgres_schema.MIGRATIONS_PATH / "008_session_binding_api.sql"
    ).read_text(encoding="utf-8")
    classifier = "CREATE OR REPLACE FUNCTION session_projects_classify_binding()"
    init_start = init_sql.index(classifier)
    init_end = init_sql.index("$$;", init_start) + len("$$;")
    migration_start = migration_sql.index(classifier)
    migration_end = migration_sql.index("$$;", migration_start) + len("$$;")

    assert init_sql[init_start:init_end] == migration_sql[migration_start:migration_end]


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_applied_migration_007_bytes_are_frozen(test_agent: str) -> None:
    applied = (postgres_schema.MIGRATIONS_PATH / "007_reliability_receipts.sql").read_bytes()

    assert hashlib.sha256(applied).hexdigest() == (
        "9eda9e27741c18e3400921e3b9cb61a0a086ec429e05d1a08b77c9a9741688a8"
    )


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_postgres_bootstrap_preserves_complete_function_units(tmp_path: Path, test_agent: str) -> None:
    """The real packaged init passes complete function and trigger units to asyncpg."""
    conn = _SchemaRecorder()
    migrations = _write_migrations(tmp_path)

    asyncio.run(
        postgres_schema.ensure_schema_on_connection(
            conn=conn,
            schema_name="scribe",
            schema_path=postgres_schema.SCHEMA_PATH,
            migrations_path=migrations,
        )
    )

    classifier_calls = [
        query
        for query, _ in conn.calls
        if "CREATE OR REPLACE FUNCTION session_projects_classify_binding()" in query
    ]
    assert len(classifier_calls) == 1
    classifier = classifier_calls[0]
    packaged_sql = postgres_schema.SCHEMA_PATH.read_text(encoding="utf-8")
    function_start = packaged_sql.index("CREATE OR REPLACE FUNCTION session_projects_classify_binding()")
    function_end = packaged_sql.index("$$;", function_start) + len("$$;")
    assert classifier == packaged_sql[function_start:function_end]

    init_queries = [query for query, _ in conn.calls if _BOUNDARY not in query]
    drop_index = next(
        i for i, query in enumerate(init_queries)
        if "DROP TRIGGER IF EXISTS session_projects_classify_binding" in query
    )
    create_index = next(
        i for i, query in enumerate(init_queries)
        if "CREATE TRIGGER session_projects_classify_binding" in query
    )
    assert create_index == drop_index
    trigger_batch = init_queries[drop_index]
    assert trigger_batch.index("DROP TRIGGER") < trigger_batch.index("CREATE TRIGGER")
    assert init_queries.index(classifier) < drop_index

    migration_index = next(i for i, (query, _) in enumerate(conn.calls) if "SELECT 'migration';" in query)
    assert migration_index > max(i for i, (query, _) in enumerate(conn.calls) if "CREATE INDEX" in query)
    assert conn.calls[-1][0] == "SELECT pg_advisory_unlock(hashtext($1));"


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_postgres_bootstrap_keeps_an_unmarked_script_as_one_unit(tmp_path: Path) -> None:
    schema_path = tmp_path / "init.sql"
    schema_path.write_text("SELECT 1;\nSELECT 2;", encoding="utf-8")
    conn = _SchemaRecorder()

    asyncio.run(
        postgres_schema.ensure_schema_on_connection(
            conn=conn,
            schema_name="scribe",
            schema_path=schema_path,
            migrations_path=tmp_path / "no_migrations",
        )
    )

    assert sum(query == "SELECT 1;\nSELECT 2;" for query, _ in conn.calls) == 1
    assert conn.calls[-1][0] == "SELECT pg_advisory_unlock(hashtext($1));"


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.parametrize(
    "index_sql",
    [
        "CREATE INDEX idx_duplicate ON sample (value);",
        "CREATE UNIQUE INDEX idx_duplicate ON sample (value);",
    ],
)
def test_postgres_bootstrap_tolerates_duplicate_index_races_only_on_index_units(
    tmp_path: Path, index_sql: str
) -> None:
    migrations = _write_migrations(tmp_path)
    schema_path = _write_init(
        tmp_path,
        "CREATE TABLE sample (value TEXT);",
        "-- This leading comment mentions CREATE INDEX, but is not the command.\n"
        + index_sql,
        "CREATE TABLE after_index (value TEXT);",
    )
    conn = _SchemaRecorder(
        fail_on="idx_duplicate",
        error=asyncpg.UniqueViolationError("pg_class_relname_nsp_index duplicate race"),
    )

    asyncio.run(
        postgres_schema.ensure_schema_on_connection(
            conn=conn,
            schema_name="scribe",
            schema_path=schema_path,
            migrations_path=migrations,
        )
    )

    assert any("CREATE TABLE after_index" in query for query, _ in conn.calls)
    assert any("SELECT 'migration';" in query for query, _ in conn.calls)
    assert conn.calls[-1][0] == "SELECT pg_advisory_unlock(hashtext($1));"


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_postgres_bootstrap_defers_only_the_exact_additive_correlation_index(tmp_path: Path) -> None:
    migrations = _write_migrations(tmp_path)
    schema_path = _write_init(
        tmp_path,
        "-- additive index is supplied by the numbered migration\n"
        "CREATE INDEX idx_tool_calls_correlation ON tool_calls (correlation_id);",
        "CREATE TABLE after_index (value TEXT);",
    )
    conn = _SchemaRecorder(
        fail_on="idx_tool_calls_correlation",
        error=asyncpg.UndefinedColumnError("column correlation_id does not exist"),
    )

    asyncio.run(
        postgres_schema.ensure_schema_on_connection(
            conn=conn,
            schema_name="scribe",
            schema_path=schema_path,
            migrations_path=migrations,
        )
    )

    assert any("CREATE TABLE after_index" in query for query, _ in conn.calls)
    assert any("SELECT 'migration';" in query for query, _ in conn.calls)
    assert conn.calls[-1][0] == "SELECT pg_advisory_unlock(hashtext($1));"


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.parametrize(
    ("statement", "error"),
    [
        (
            "-- CREATE INDEX idx_decoy ON sample (value);\nINSERT INTO sample VALUES ('x');",
            asyncpg.UniqueViolationError("pg_class_relname_nsp_index duplicate race"),
        ),
        (
            "CREATE INDEX idx_other ON sample (value);",
            asyncpg.UndefinedColumnError("column correlation_id does not exist"),
        ),
    ],
)
def test_postgres_bootstrap_propagates_unrelated_index_errors_and_unlocks(
    tmp_path: Path, statement: str, error: Exception
) -> None:
    migrations = _write_migrations(tmp_path)
    schema_path = _write_init(tmp_path, statement)
    failure_token = "INSERT INTO sample" if "INSERT INTO sample" in statement else "idx_other"
    conn = _SchemaRecorder(fail_on=failure_token, error=error)

    with pytest.raises(type(error)):
        asyncio.run(
            postgres_schema.ensure_schema_on_connection(
                conn=conn,
                schema_name="scribe",
                schema_path=schema_path,
                migrations_path=migrations,
            )
        )

    assert not any("SELECT 'migration';" in query for query, _ in conn.calls)
    assert conn.calls[-1][0] == "SELECT pg_advisory_unlock(hashtext($1));"


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_sqlite_reopen_reclassifies_semantically_forged_binding(tmp_path: Path) -> None:
    """Reopen repairs forged authority while preserving valid generations and timestamps."""
    storage = SQLiteStorage(tmp_path / "test.db")
    asyncio.run(storage._initialise())
    conn = storage._connect()
    try:
        conn.execute(
            "INSERT INTO scribe_projects (name, repo_root, project_key, progress_log_path) "
            "VALUES (?, ?, ?, ?);",
            ("alpha", "/fixture/repo", "pk-alpha", "/fixture/alpha.md"),
        )
        conn.executemany(
            "INSERT INTO scribe_sessions (session_id, repo_root) VALUES (?, ?);",
            [("s-forged", "/fixture/repo"), ("s-valid", "/fixture/repo")],
        )
        conn.executemany(
            "INSERT INTO session_projects (session_id, project_name, project_key, "
            "binding_generation, binding_state, binding_state_reason) "
            "VALUES (?, ?, ?, ?, ?, ?);",
            [
                ("s-forged", "alpha", "pk-alpha", 1, "resolved", None),
                ("s-valid", "alpha", "pk-alpha", 1, "resolved", None),
            ],
        )
        conn.execute("DROP TRIGGER trg_session_projects_classify_insert;")
        conn.execute("DROP TRIGGER trg_session_projects_classify_update;")
        conn.execute(
            "UPDATE session_projects SET project_key = ?, binding_generation = ? "
            "WHERE session_id = ?;",
            ("pk-forged", 99, "s-forged"),
        )
        conn.execute(
            "UPDATE session_projects SET binding_generation = ? WHERE session_id = ?;",
            (7, "s-valid"),
        )
        conn.commit()
    finally:
        conn.close()

    asyncio.run(SQLiteStorage(storage._path)._initialise())
    conn = storage._connect()
    try:
        rows = {
            row[0]: tuple(row[1:])
            for row in conn.execute(
                "SELECT session_id, project_name, project_key, binding_generation, "
                "binding_state, binding_state_reason, updated_at FROM session_projects;"
            ).fetchall()
        }
        assert rows["s-forged"][:5] == ("alpha", None, 100, "unresolved", "project_key_mismatch")
        assert rows["s-valid"][:5] == ("alpha", "pk-alpha", 7, "resolved", None)
    finally:
        conn.close()

    asyncio.run(SQLiteStorage(storage._path)._initialise())
    conn = storage._connect()
    try:
        reopened_rows = {
            row[0]: tuple(row[1:])
            for row in conn.execute(
                "SELECT session_id, project_name, project_key, binding_generation, "
                "binding_state, binding_state_reason, updated_at FROM session_projects;"
            ).fetchall()
        }
        assert reopened_rows == rows
    finally:
        conn.close()


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_sqlite_reliability_rebuild_rolls_back_before_pooled_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed rebuild rolls back on its owner despite a second idle pool connection."""
    storage = SQLiteStorage(tmp_path / "rollback.db")
    conn = storage._connect()
    try:
        conn.execute(sqlite_schema.BACKGROUND_RECEIPT_TABLE_STATEMENTS[0])
        for statement in sqlite_schema.BACKGROUND_RECEIPT_INDEX_STATEMENTS:
            conn.execute(statement)
        conn.execute(
            "INSERT INTO background_receipts (operation_id, canonical_project_key, lane, "
            "idempotency_key, payload_digest, payload_bytes, durability_class, state) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?);",
            ("op-1", "project-1", "durable", "idem-1", "a" * 64, 12, "durable", "accepted"),
        )
        conn.execute(
            "CREATE TABLE rollback_sequence_probe (id INTEGER PRIMARY KEY AUTOINCREMENT);"
        )
        conn.execute("INSERT INTO rollback_sequence_probe DEFAULT VALUES;")
        conn.commit()
    finally:
        conn.close()
    pool = SQLiteConnectionPool(storage._path, min_size=1, max_size=3)
    storage._internals.pool = pool
    internals = storage._internals

    try:
        conn_a = pool.acquire()
        conn_b = pool.acquire()
        try:
            assert conn_a is not conn_b
            before = _sqlite_rebuild_state(conn_a)
            conn_a_id, conn_b_id = id(conn_a), id(conn_b)
        finally:
            pool.release(conn_a)
            pool.release(conn_b)

        assert pool.size == 2
        assert pool.active == 0
        fifo = [pool.acquire(), pool.acquire()]
        try:
            assert [id(conn) for conn in fifo] == [conn_a_id, conn_b_id]
        finally:
            pool.release(fifo[0])
            pool.release(fifo[1])

        rebuild_statements = sqlite_schema.BACKGROUND_RECEIPT_REBUILD_STATEMENTS
        rename_index = rebuild_statements.index(
            "ALTER TABLE background_receipts_reliability_new RENAME TO background_receipts;"
        )
        failing_statements = [
            *rebuild_statements[:rename_index],
            "UPDATE sqlite_sequence SET seq = seq + 1 WHERE name = 'rollback_sequence_probe';",
            "SELECT * FROM scribe_forced_rebuild_failure;",
        ]

        # RED control: the legacy split callbacks release A before rollback, so FIFO gives B the rollback.
        def legacy_two_callback_attempt() -> None:
            try:
                def rebuild_on_connection(conn: sqlite3.Connection) -> None:
                    conn.execute("BEGIN IMMEDIATE;")
                    for statement in failing_statements:
                        conn.execute(statement)

                # Manufacture the historical split-callback leak explicitly;
                # production _run_with_connection now rolls back on failure.
                conn = pool.acquire()
                try:
                    rebuild_on_connection(conn)
                finally:
                    pool.release(conn)
            except sqlite3.OperationalError:
                conn = pool.acquire()
                try:
                    conn.rollback()
                finally:
                    pool.release(conn)
                raise

        with pytest.raises(sqlite3.OperationalError, match="scribe_forced_rebuild_failure"):
            legacy_two_callback_attempt()

        legacy_a, legacy_b = pool.acquire(), pool.acquire()
        try:
            assert [id(legacy_a), id(legacy_b)] == [conn_a_id, conn_b_id]
            assert legacy_a.in_transaction
            assert not legacy_b.in_transaction
            assert _sqlite_replacement_artifacts(legacy_a)
            assert not _sqlite_replacement_artifacts(legacy_b)
            assert legacy_a.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'background_receipts';"
            ).fetchone() is None
            assert legacy_b.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'background_receipts';"
            ).fetchone() is not None

            # Clean the deliberately reproduced legacy leak before exercising production code.
            legacy_a.rollback()
            assert _sqlite_rebuild_state(legacy_a) == before
            assert not _sqlite_replacement_artifacts(legacy_a)
        finally:
            pool.release(legacy_a)
            pool.release(legacy_b)

        callback_state_before_release: list[tuple[int, bool]] = []
        pool_release = pool.release

        def observe_release(conn: sqlite3.Connection) -> None:
            callback_state_before_release.append((id(conn), conn.in_transaction))
            pool_release(conn)

        monkeypatch.setattr(pool, "release", observe_release)
        with pytest.raises(sqlite3.OperationalError, match="scribe_forced_rebuild_failure"):
            asyncio.run(sqlite_schema._execute_rebuild(storage._execute_many, failing_statements))

        assert callback_state_before_release == [(conn_a_id, False)]
        assert pool.size == 2
        assert pool.active == 0

        after_a, after_b = pool.acquire(), pool.acquire()
        try:
            assert [id(after_a), id(after_b)] == [conn_b_id, conn_a_id]
            for conn in (after_a, after_b):
                assert not conn.in_transaction
                assert not _sqlite_replacement_artifacts(conn)
                assert _sqlite_rebuild_state(conn)[1:] == before[1:]
        finally:
            pool.release(after_a)
            pool.release(after_b)

        monkeypatch.setattr(pool, "release", pool_release)
        asyncio.run(
            storage._execute(
                "INSERT INTO background_receipts (operation_id, canonical_project_key, lane, "
                "idempotency_key, payload_digest, payload_bytes, durability_class, state) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?);",
                ("op-2", "project-1", "durable", "idem-2", "b" * 64, 14, "durable", "accepted"),
            )
        )
        conn = storage._connect()
        try:
            rows = conn.execute(
                "SELECT operation_id FROM background_receipts ORDER BY operation_id;"
            ).fetchall()
            assert [tuple(row) for row in rows] == [("op-1",), ("op-2",)]
        finally:
            conn.close()

        assert pool.active == 0
        final_a, final_b = pool.acquire(), pool.acquire()
        try:
            assert {id(final_a), id(final_b)} == {conn_a_id, conn_b_id}
            assert all(not conn.in_transaction for conn in (final_a, final_b))
            assert all(not _sqlite_replacement_artifacts(conn) for conn in (final_a, final_b))
        finally:
            pool.release(final_a)
            pool.release(final_b)
    finally:
        asyncio.run(storage.close())


def _sqlite_replacement_artifacts(conn: sqlite3.Connection) -> tuple[sqlite3.Row, ...]:
    return tuple(
        conn.execute(
            "SELECT type, name, tbl_name FROM sqlite_master "
            "WHERE name LIKE '%_reliability_new' OR tbl_name LIKE '%_reliability_new' "
            "ORDER BY type, name;"
        ).fetchall()
    )


def _sqlite_rebuild_state(conn: sqlite3.Connection) -> tuple[object, ...]:
    schema = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'background_receipts';"
    ).fetchone()[0]
    indexes = tuple(
        conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'index' "
            "AND tbl_name = 'background_receipts' ORDER BY name;"
        ).fetchall()
    )
    rows = tuple(
        conn.execute("SELECT * FROM background_receipts ORDER BY operation_id;").fetchall()
    )
    sequences = tuple(
        conn.execute("SELECT name, seq FROM sqlite_sequence ORDER BY name;").fetchall()
    )
    in_transaction = conn.in_transaction
    return id(conn), schema, indexes, rows, sequences, in_transaction


# Frozen legacy identity DDL: these three name references must exist BEFORE
# setup. Do not derive them from the schema being tested or seed via setup().
_SQLITE_IDENTITY_LEGACY_DDL = """
CREATE TABLE scribe_projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    repo_root TEXT NOT NULL, repo_id TEXT, project_key TEXT,
    progress_log_path TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    docs_json TEXT, status TEXT, phase TEXT, confidence REAL DEFAULT 0.0,
    completed_at TIMESTAMP, last_activity TIMESTAMP, description TEXT,
    last_entry_at TEXT, last_access_at TEXT, last_status_change TEXT,
    tags TEXT, meta TEXT, bridge_id TEXT, bridge_managed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE scribe_sessions (
    session_id TEXT PRIMARY KEY, transport_session_id TEXT, agent_id TEXT,
    repo_root TEXT, mode TEXT NOT NULL DEFAULT 'sentinel'
        CHECK(mode IN ('sentinel','project')),
    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_active_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE session_projects (
    session_id TEXT PRIMARY KEY REFERENCES scribe_sessions(session_id) ON DELETE CASCADE,
    project_name TEXT REFERENCES scribe_projects(name) ON DELETE SET NULL,
    project_key TEXT CHECK(project_key IS NULL OR trim(project_key) <> ''),
    binding_generation INTEGER NOT NULL DEFAULT 1 CHECK(binding_generation >= 1),
    binding_state TEXT NOT NULL DEFAULT 'unresolved'
        CHECK(binding_state IN ('resolved','unresolved')),
    binding_state_reason TEXT DEFAULT 'project_name_absent',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK((binding_state='resolved' AND project_key IS NOT NULL AND binding_state_reason IS NULL)
       OR (binding_state='unresolved' AND project_key IS NULL
           AND trim(COALESCE(binding_state_reason,'')) <> ''))
);
CREATE TABLE agent_projects (
    agent_id TEXT PRIMARY KEY,
    project_name TEXT REFERENCES scribe_projects(name) ON DELETE SET NULL,
    version INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_by TEXT, session_id TEXT
);
CREATE TABLE agent_recent_projects (
    agent_id TEXT NOT NULL,
    project_name TEXT NOT NULL REFERENCES scribe_projects(name) ON DELETE CASCADE,
    last_access_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(agent_id,project_name)
);
"""


def _sqlite_identity_insert(conn: sqlite3.Connection, table: str, values: dict) -> None:
    columns = ', '.join('"' + column + '"' for column in values)
    placeholders = ', '.join('?' for _ in values)
    conn.execute(f'INSERT INTO "{table}" ({columns}) VALUES ({placeholders})', tuple(values.values()))


def _sqlite_identity_legacy(path: Path, test_agent: str, *, extensions: bool = False) -> dict:
    """A valid, populated pre-upgrade file; setup has never seen this file."""
    roots = {name: str(path.parent / name) for name in ('repo-a', 'repo-c', 'repo-b')}
    with sqlite3.connect(path) as conn:
        conn.execute('PRAGMA foreign_keys=ON')
        conn.executescript(_SQLITE_IDENTITY_LEGACY_DDL)
        # Reuse only unrelated data-table definitions, never identity DDL or
        # classifier triggers. Every project-id child table gets real payload.
        for statement in [*sqlite_schema.CORE_TABLE_STATEMENTS[1:],
                          *sqlite_schema.DOCUMENT_TABLE_STATEMENTS,
                          *sqlite_schema.PLANNING_TABLE_STATEMENTS,
                          *sqlite_schema.ARCHIVE_TABLE_STATEMENTS,
                          *sqlite_schema.TELEMETRY_TABLE_STATEMENTS,
                          sqlite_schema.SESSION_TABLE_STATEMENTS[0]]:
            conn.execute(statement)
        # This legacy file already completed the unrelated additive column
        # migrations. Concurrent identity upgrades must not race on those.
        for table, declarations in {
            'scribe_entries': ('priority TEXT', 'category TEXT', 'tags TEXT', 'confidence REAL DEFAULT 1.0'),
            'agent_sessions': ('recent_tools TEXT', 'session_started_at TEXT', 'last_activity_at TEXT'),
            'tool_calls': ('repo_root TEXT', 'duration_ms REAL', "status TEXT NOT NULL DEFAULT 'success'",
                           'format_requested TEXT', 'project_name TEXT', 'agent_id TEXT', 'error_message TEXT',
                           'response_size_bytes INTEGER', 'correlation_id TEXT', 'measurement_scope TEXT'),
        }.items():
            existing = {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}
            for declaration in declarations:
                if declaration.split()[0] not in existing:
                    conn.execute(f'ALTER TABLE {table} ADD COLUMN {declaration}')
        # A real legacy database has its FTS index maintained alongside old
        # entries; creating an empty index only at setup would make a later
        # cascade delete issue FTS "delete" commands for unindexed rows.
        for statement in sqlite_schema.FTS_TABLE_STATEMENTS:
            conn.execute(statement)
        if extensions:
            conn.executescript("""
                ALTER TABLE scribe_projects ADD COLUMN extension_blob BLOB;
                ALTER TABLE scribe_projects ADD COLUMN extension_code TEXT COLLATE NOCASE
                    NOT NULL DEFAULT 'kept' CHECK(length(extension_code) > 0);
                ALTER TABLE scribe_projects ADD COLUMN extension_generated TEXT
                    GENERATED ALWAYS AS (extension_code || ':' || name) VIRTUAL;
                CREATE UNIQUE INDEX extension_project_code ON scribe_projects(extension_code);
                CREATE INDEX extension_project_phase ON scribe_projects(phase COLLATE NOCASE);
                CREATE TABLE extension_audit (project_id INTEGER, old_value TEXT, new_value TEXT);
                CREATE TRIGGER extension_project_audit AFTER UPDATE OF description ON scribe_projects
                BEGIN INSERT INTO extension_audit VALUES(OLD.id, OLD.description, NEW.description); END;
                CREATE VIEW extension_project_view AS SELECT id, extension_code FROM scribe_projects;
                CREATE TABLE extension_children (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER REFERENCES scribe_projects(id) ON DELETE CASCADE,
                    nil_value, integer_value INTEGER, real_value REAL, text_value TEXT, blob_value BLOB
                );
            """)
        for index, (name, root) in enumerate((('shared', roots['repo-a']), ('other', roots['repo-c'])), 1):
            payload = dict(id=index, name=name, repo_root=root, repo_id=compute_repo_id(root),
                           project_key=compute_project_key(repo_root=root, project_name=name),
                           progress_log_path=str(Path(root) / 'PROGRESS_LOG.md'),
                           created_at=f'2020-01-0{index} 01:02:03', updated_at=f'2020-02-0{index} 04:05:06',
                           docs_json=json.dumps({'owner': name, 'value': index}), status='in_progress',
                           phase=f'phase-{index}', confidence=0.25 * index,
                           completed_at=None if index == 1 else '2021-01-01 00:00:00',
                           last_activity='2022-01-01 00:00:00', description=f'preserve-{name}',
                           last_entry_at='2022-02-02', last_access_at='2022-03-03',
                           last_status_change='2022-04-04', tags='["kept"]', meta='{"exact":true}',
                           bridge_id=f'bridge-{index}', bridge_managed=index % 2)
            if extensions:
                payload.update(extension_blob=bytes([0, index, 255]), extension_code=f'code-{index}')
            _sqlite_identity_insert(conn, 'scribe_projects', payload)
            required = {
                'scribe_entries': dict(id=f'e-{index}', ts='2020-01-01', ts_iso='2020-01-01T00:00:00Z',
                                       emoji='ℹ️', agent=test_agent, message=f'message-{index}', meta='{"n":1}',
                                       raw_line=f'raw-{index}', sha256=str(index) * 64),
                'scribe_metrics': dict(total_entries=11 + index, success_count=index, warn_count=2),
                'doc_changes': dict(doc_name='ARCHITECTURE_GUIDE.md', action='replace', agent=test_agent),
                'document_sections': dict(document_type='custom', section_id=f's-{index}',
                                          file_path=f'/fixture/{index}', content=f'content-{index}', file_hash='hash'),
                'custom_templates': dict(template_name=f't-{index}', template_content='{{exact}}'),
                'document_changes': dict(change_type='updated', metadata='{"preserve":null}'),
                'sync_status': dict(file_path=f'/sync/{index}', last_file_hash=f'h-{index}'),
                'agent_report_cards': dict(file_path=f'/report/{index}', agent_name=test_agent, overall_grade=87.5),
                'dev_plans': dict(id=index, project_name=name, plan_type='architecture', file_path=f'/plan/{index}'),
                'phases': dict(id=index, dev_plan_id=index, phase_number=index, phase_name=f'p-{index}',
                               confidence_score=0.75),
                'milestones': dict(phase_id=index, milestone_name=f'm-{index}'),
                'benchmarks': dict(benchmark_type='integrity', test_name='preserve', metric_name='bytes',
                                   metric_value=17.25, metric_unit='B'),
                'checklists': dict(phase_id=index, checklist_item=f'c-{index}', acceptance_criteria='exact'),
                'performance_metrics': dict(metric_category='testing', metric_name='duration',
                                            metric_value=3.5, metric_unit='s'),
                'scribe_entries_archive': dict(id=f'archive-{index}', ts='2020-01-01',
                                               ts_iso='2020-01-01T00:00:00Z', emoji='ℹ️',
                                               message='archived', raw_line='raw', sha256='a' * 64),
            }
            for table, row in required.items():
                _sqlite_identity_insert(conn, table, dict(project_id=index, **row))
            if extensions:
                _sqlite_identity_insert(conn, 'extension_children', dict(
                    project_id=index, nil_value=None, integer_value=2**40 + index,
                    real_value=0.125 * index, text_value=f'0{index}', blob_value=b'\x00\xff'))
            conn.execute('INSERT INTO scribe_sessions(session_id,repo_root,agent_id) VALUES(?,?,?)',
                         (f's-{index}', root, test_agent))
            conn.execute('INSERT INTO session_projects VALUES(?,?,?,?,?,?,?)',
                         (f's-{index}', name, payload['project_key'], 7 + index, 'resolved', None,
                          '2020-03-01 00:00:00'))
        conn.execute('INSERT INTO scribe_sessions(session_id,repo_root) VALUES(?,?)',
                     ('s-null', roots['repo-b']))
        conn.execute('INSERT INTO session_projects VALUES(?,?,?,?,?,?,?)',
                     ('s-null', 'shared', None, 5, 'unresolved', 'project_identity_zero_matches', '2020-03-02'))
        conn.execute('INSERT INTO agent_projects VALUES(?,?,?,?,?,?)',
                     (test_agent, 'shared', 13, '2020-03-03', test_agent, 's-1'))
        # The global compatibility row is intentionally unattributable.
        conn.execute('INSERT INTO agent_projects VALUES(?,?,?,?,?,?)',
                     ('Scribe', 'shared', 17, '2020-03-04', test_agent, None))
        conn.execute('INSERT INTO agent_recent_projects VALUES(?,?,?)', (test_agent, 'shared', '2020-03-05'))
        conn.execute("INSERT INTO scribe_projects(id,name,repo_root,progress_log_path) VALUES(900,'deleted-max','/deleted','/deleted/log')")
        conn.execute('DELETE FROM scribe_projects WHERE id=900')
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
        assert conn.execute("SELECT seq FROM sqlite_sequence WHERE name='scribe_projects'").fetchone() == (900,)
        assert sum(row[2] == 'scribe_projects' and row[4] == 'name'
                   for table in ('session_projects', 'agent_projects', 'agent_recent_projects')
                   for row in conn.execute(f'PRAGMA foreign_key_list({table})')) == 3
    return roots


def _sqlite_identity_snapshot(path: Path) -> dict:
    """Full typed multisets: Python equality alone conflates 1 and 1.0."""
    with sqlite3.connect(path) as conn:
        schema = tuple(conn.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema "
                                    "WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name"))
        tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")]
        rows = {}
        columns = {}
        definitions = {}
        foreign_keys = {}
        for table in tables:
            quoted = '"' + table.replace('"', '""') + '"'
            definitions[table] = {row[1]: tuple(row[2:]) for row in conn.execute(f'PRAGMA table_xinfo({quoted})')}
            groups = {}
            for fk in conn.execute(f'PRAGMA foreign_key_list({quoted})'):
                groups.setdefault(fk[0], []).append((fk[1], tuple(fk[2:])))
            foreign_keys[table] = Counter(
                tuple(payload for _, payload in sorted(group)) for group in groups.values()
            )
            cursor = conn.execute(f'SELECT * FROM {quoted}')
            # FTS hidden xinfo columns are not emitted by SELECT *.
            columns[table] = tuple(column[0] for column in cursor.description)
            rows[table] = Counter(tuple((type(value).__name__, value) for value in row)
                                  for row in cursor)
        return dict(schema=schema, rows=rows, columns=columns, definitions=definitions, foreign_keys=foreign_keys)


def _sqlite_identity_assert_preserved(before: dict, after: dict) -> None:
    for table, rows in before['rows'].items():
        if table == 'sqlite_sequence':
            continue  # New setup tables may add sequences, old high-water marks cannot regress.
        expected_fks = before['foreign_keys'][table].copy()
        actual_fks = after['foreign_keys'][table].copy()
        if table in {'session_projects', 'agent_projects', 'agent_recent_projects'}:
            # Exactly these three label-only references may retire. All id,
            # session and extension relationships/actions must be identical.
            for relationships in (expected_fks, actual_fks):
                for group in list(relationships):
                    if len(group) == 1 and group[0][:3] == ('scribe_projects', 'project_name', 'name'):
                        del relationships[group]
        assert actual_fks == expected_fks, f'foreign-key relationship changed: {table}'
        for column, definition in before['definitions'][table].items():
            assert after['definitions'][table][column] == definition, (table, column)
        original_columns = before['columns'][table]
        positions = [after['columns'][table].index(column) for column in original_columns]
        projected = Counter()
        for row, count in after['rows'][table].items():
            projected[tuple(row[position] for position in positions)] += count
        assert projected == rows, f'complete typed payload changed: {table}'


async def _sqlite_identity_add_sibling(storage: SQLiteStorage, roots: dict):
    return await storage.upsert_project(name='shared', repo_root=roots['repo-b'],
                                        progress_log_path=str(Path(roots['repo-b']) / 'PROGRESS_LOG.md'),
                                        docs_json='{"owner":"B"}')


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_sqlite_identity_legacy_same_label_upgrade(tmp_path: Path, test_agent: str) -> None:
    """Real old-schema RED: setup succeeds, public same-label insert must succeed."""
    path = tmp_path / 'legacy.db'
    roots = _sqlite_identity_legacy(path, test_agent)
    storage = SQLiteStorage(path)

    async def journey():
        try:
            await storage.setup()
            own = await storage.fetch_project('shared', repo_root=roots['repo-a'])
            assert own is not None and own.id == 1
            sibling = await _sqlite_identity_add_sibling(storage, roots)
            assert sibling.id != own.id and sibling.project_key != own.project_key
            assert await storage.fetch_project('shared') is None
            assert (await storage.fetch_project('shared', project_key=sibling.project_key)).id == sibling.id
            before = _sqlite_identity_snapshot(path)
            again = await storage.upsert_project(name='shared', repo_root=roots['repo-a'],
                                                 progress_log_path=own.progress_log_path, docs_json='{"changed":"A"}')
            assert again.id == own.id
            assert (await storage.fetch_project('shared', repo_root=roots['repo-b'])).docs_json == '{"owner":"B"}'
            assert _sqlite_identity_snapshot(path)['rows']['session_projects'] == before['rows']['session_projects']
        finally:
            await storage.close()
    asyncio.run(journey())


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_sqlite_identity_fresh_same_label_journey(tmp_path: Path, test_agent: str) -> None:
    storage = SQLiteStorage(tmp_path / 'fresh.db')

    async def journey():
        try:
            await storage.setup()
            roots = {name: str(tmp_path / name) for name in ('repo-a', 'repo-b')}
            a = await storage.upsert_project(name='shared', repo_root=roots['repo-a'],
                                             progress_log_path=str(tmp_path / 'a.md'))
            b = await _sqlite_identity_add_sibling(storage, roots)
            assert a.project_key != b.project_key and a.id != b.id
            for session, root, record in (('s-a', roots['repo-a'], a), ('s-b', roots['repo-b'], b)):
                await storage.upsert_session(session_id=session, repo_root=root, agent_id=test_agent)
                await storage.set_session_project(session, record.project_key)
                binding = await storage.get_session_project(session)
                assert binding.project_key == record.project_key
                assert binding.canonical_repo_root == root
            with storage._connect() as conn:
                assert conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1
                assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
        finally:
            await storage.close()
    asyncio.run(journey())


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.parametrize('identity_keys', ['persisted', 'missing'])
def test_sqlite_identity_cascade_guard_extensions_and_sequence(
    tmp_path: Path, test_agent: str, identity_keys: str
) -> None:
    """N8: every discovered child, metadata byte, type and extension survives."""
    path = tmp_path / 'extensions.db'
    roots = _sqlite_identity_legacy(path, test_agent, extensions=True)
    before = _sqlite_identity_snapshot(path)
    if identity_keys == 'missing':
        # A real pre-trigger legacy row needs deterministic identity backfill.
        # The expected snapshot permits only these two fields to change back;
        # binding payload, generation and timestamps must survive C05 unchanged.
        with sqlite3.connect(path) as conn:
            conn.execute('UPDATE scribe_projects SET repo_id=NULL, project_key=NULL WHERE id=2')
    storage = SQLiteStorage(path)

    async def journey():
        try:
            await storage.setup()
            with storage._connect() as conn:
                identity = conn.execute('SELECT repo_id,project_key FROM scribe_projects WHERE id=2').fetchone()
                assert tuple(identity) == (
                    compute_repo_id(roots['repo-c']),
                    compute_project_key(repo_root=roots['repo-c'], project_name='other'),
                )
            _sqlite_identity_assert_preserved(before, _sqlite_identity_snapshot(path))
            with storage._connect() as conn:
                for obj in before['schema']:
                    if obj[1].startswith('extension_'):
                        actual = conn.execute('SELECT type,name,tbl_name,sql FROM sqlite_schema WHERE name=?',
                                              (obj[1],)).fetchone()
                        assert tuple(actual) == obj
                assert conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1
                assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
            sibling = await _sqlite_identity_add_sibling(storage, roots)
            assert sibling.id > 900, 'deleted AUTOINCREMENT maximum must not be reused'
            with storage._connect() as conn:
                conn.execute("UPDATE scribe_projects SET description='new' WHERE id=1")
                assert tuple(conn.execute('SELECT * FROM extension_audit').fetchone()) == (1, 'preserve-shared', 'new')
                with pytest.raises(sqlite3.IntegrityError):
                    conn.execute("UPDATE scribe_projects SET extension_code='' WHERE id=1")
                with pytest.raises(sqlite3.IntegrityError):
                    conn.execute("UPDATE scribe_projects SET extension_code='CODE-1' WHERE id=2")
        finally:
            await storage.close()
    asyncio.run(journey())


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.parametrize('sibling_remains', [False, True], ids=['last-parent', 'sibling-remains'])
def test_sqlite_identity_raw_delete_cleanup_and_sibling_isolation(
    tmp_path: Path, test_agent: str, sibling_remains: bool
) -> None:
    """N1/N3: raw SQL cleanup, exactly one invalidation, C3 NULL-key scope."""
    path = tmp_path / 'delete.db'
    roots = _sqlite_identity_legacy(path, test_agent)
    storage = SQLiteStorage(path)

    async def journey():
        try:
            await storage.setup()
            if sibling_remains:
                sibling = await _sqlite_identity_add_sibling(storage, roots)
                await storage.upsert_session(session_id='s-b', repo_root=roots['repo-b'])
                await storage.set_session_project('s-b', sibling.project_key)
                with storage._connect() as conn:
                    conn.execute("INSERT INTO scribe_entries(id,project_id,ts,ts_iso,emoji,message,raw_line,sha256) "
                                 "VALUES('sibling-entry',?,'ts','iso','x','B bytes','B raw','B hash')", (sibling.id,))
                    _sqlite_identity_insert(conn, 'scribe_metrics', dict(
                        project_id=sibling.id, total_entries=42, success_count=19,
                        warn_count=3, error_count=2, last_update='2020-05-01'))
                    _sqlite_identity_insert(conn, 'doc_changes', dict(
                        project_id=sibling.id, doc_name='B.md', action='replace',
                        agent=test_agent, metadata='{"B":"untouched"}'))
                    _sqlite_identity_insert(conn, 'document_sections', dict(
                        project_id=sibling.id, document_type='custom', section_id='B',
                        content='B document bytes', file_hash='B document hash'))
                    _sqlite_identity_insert(conn, 'dev_plans', dict(
                        id=sibling.id, project_id=sibling.id, project_name='shared',
                        plan_type='architecture', file_path='/B/plan', metadata='{"B":7}'))
                    _sqlite_identity_insert(conn, 'phases', dict(
                        project_id=sibling.id, dev_plan_id=sibling.id, phase_number=1,
                        phase_name='B phase', confidence_score=0.875, metadata='{"B":null}'))
            before = _sqlite_identity_snapshot(path)
            with storage._connect() as conn:
                conn.execute('DELETE FROM scribe_projects WHERE id=?', (1,))
                rows = {row['session_id']: dict(row) for row in conn.execute('SELECT * FROM session_projects')}
                assert rows['s-1']['binding_state'] == 'unresolved'
                assert rows['s-1']['project_key'] is None
                assert rows['s-1']['binding_generation'] == 9
                assert rows['s-1']['project_name'] == ('shared' if sibling_remains else None)
                assert rows['s-1']['binding_state_reason'] == (
                    'project_key_missing' if sibling_remains else 'project_name_absent')
                assert rows['s-null']['project_name'] == ('shared' if sibling_remains else None)
                assert rows['s-null']['binding_generation'] == (5 if sibling_remains else 6)
                agents = {row['agent_id']: dict(row) for row in conn.execute('SELECT * FROM agent_projects')}
                assert agents[test_agent]['project_name'] is None
                assert agents[test_agent]['version'] == 14
                assert agents['Scribe']['project_name'] == ('shared' if sibling_remains else None)
                assert agents['Scribe']['version'] == (17 if sibling_remains else 18)
                recent_count = conn.execute("SELECT COUNT(*) FROM agent_recent_projects WHERE project_name='shared'").fetchone()[0]
                assert recent_count == int(sibling_remains)
                assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
                assert conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1
                cascade_tables = {
                    table for table in before['columns']
                    for fk in conn.execute(f'PRAGMA foreign_key_list("{table}")')
                    if fk[2] == 'scribe_projects' and fk[3] == 'project_id' and fk[6] == 'CASCADE'
                }
            after = _sqlite_identity_snapshot(path)
            # Every non-target id child is byte/type-identical, not just its count.
            for table, columns in before['columns'].items():
                if 'project_id' not in columns:
                    continue
                position = columns.index('project_id')
                expected = Counter({row: count for row, count in before['rows'][table].items()
                                    if row[position] != ('int', 1)})
                if table not in cascade_tables:
                    expected = before['rows'][table]
                assert after['rows'][table] == expected, table
            for session in ('s-2', 's-b') if sibling_remains else ('s-2',):
                index = before['columns']['session_projects'].index('session_id')
                prior = Counter({row: count for row, count in before['rows']['session_projects'].items()
                                 if row[index] == ('str', session)})
                current = Counter({row: count for row, count in after['rows']['session_projects'].items()
                                   if row[index] == ('str', session)})
                assert current == prior
            if sibling_remains:
                # C3: preserve the complete unattributable row, including time.
                for table, column, value in (('agent_projects', 'agent_id', 'Scribe'),
                                             ('session_projects', 'session_id', 's-null')):
                    index = before['columns'][table].index(column)
                    assert [row for row in before['rows'][table] if row[index] == ('str', value)] == [
                        row for row in after['rows'][table] if row[index] == ('str', value)]
                assert after['rows']['agent_recent_projects'] == before['rows']['agent_recent_projects']
        finally:
            await storage.close()
    asyncio.run(journey())


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_sqlite_identity_inconsistent_nonnull_key_fails_without_write(tmp_path: Path, test_agent: str) -> None:
    """C3: an inconsistent foreign key is a validation failure, never label cleanup."""
    path = tmp_path / 'inconsistent.db'
    _sqlite_identity_legacy(path, test_agent)
    with sqlite3.connect(path) as conn:
        foreign_key = conn.execute('SELECT project_key FROM scribe_projects WHERE id=2').fetchone()[0]
        conn.execute("UPDATE session_projects SET project_key=? WHERE session_id='s-1'", (foreign_key,))
    before = _sqlite_identity_snapshot(path)
    storage = SQLiteStorage(path)

    async def journey():
        try:
            with pytest.raises((RuntimeError, sqlite3.DatabaseError, ValueError)):
                await storage.setup()
            assert not storage._initialised
            assert _sqlite_identity_snapshot(path) == before
        finally:
            await storage.close()
    asyncio.run(journey())


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.parametrize('target', ['absent', 'ambiguous', 'unique'])
def test_sqlite_identity_name_mutations_are_guarded(tmp_path: Path, test_agent: str, target: str) -> None:
    """N4: zero/ambiguous mutations have zero effects; scoped/unique paths work."""
    path = tmp_path / 'mutation.db'
    roots = _sqlite_identity_legacy(path, test_agent)
    storage = SQLiteStorage(path)

    async def journey():
        try:
            await storage.setup()
            if target == 'ambiguous':
                await _sqlite_identity_add_sibling(storage, roots)
            name = 'missing' if target == 'absent' else 'shared'
            before = _sqlite_identity_snapshot(path)
            updated = await storage.update_project_docs(name, '{"new":true}')
            assert updated is (target == 'unique')
            if target != 'unique':
                assert _sqlite_identity_snapshot(path) == before
                assert await storage.delete_project(name) is False
                assert _sqlite_identity_snapshot(path) == before
            else:
                assert (await storage.fetch_project(name, repo_root=roots['repo-a'])).docs_json == '{"new":true}'
                assert await storage.delete_project(name) is True
                assert await storage.fetch_project(name) is None
                with storage._connect() as conn:
                    agents = {row['agent_id']: dict(row) for row in conn.execute('SELECT * FROM agent_projects')}
                    assert test_agent in agents and 'Scribe' in agents, 'public deletion erased compatibility rows'
                    assert agents[test_agent]['project_name'] is None
                    assert agents[test_agent]['version'] == 14
                    assert agents['Scribe']['project_name'] is None
                    assert agents['Scribe']['version'] == 18
            if target == 'ambiguous':
                assert await storage.update_project_docs('shared', '{"scoped":"A"}', repo_root=roots['repo-a']) is True
                assert (await storage.fetch_project('shared', repo_root=roots['repo-a'])).docs_json == '{"scoped":"A"}'
                assert (await storage.fetch_project('shared', repo_root=roots['repo-b'])).docs_json == '{"owner":"B"}'
        finally:
            await storage.close()
    asyncio.run(journey())


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_sqlite_identity_forged_key_and_local_binding(tmp_path: Path, test_agent: str) -> None:
    """N10 remains independently runnable without duplicate-name support."""
    path = tmp_path / 'forged.db'
    roots = _sqlite_identity_legacy(path, test_agent)
    storage = SQLiteStorage(path)

    async def journey():
        try:
            await storage.setup()
            local = await storage.fetch_project('shared', repo_root=roots['repo-a'])
            foreign = await storage.fetch_project('other', repo_root=roots['repo-c'])
            with storage._connect() as conn:
                sibling_before = tuple(conn.execute("SELECT * FROM session_projects WHERE session_id='s-2'").fetchone())
                conn.execute("INSERT INTO scribe_sessions(session_id,repo_root) VALUES('forged',?)", (roots['repo-a'],))
                conn.execute("INSERT INTO session_projects(session_id,project_name,project_key,binding_state,binding_state_reason) "
                             "VALUES('forged','shared',?,'resolved',NULL)",
                             (foreign.project_key,))
                row = conn.execute("SELECT * FROM session_projects WHERE session_id='forged'").fetchone()
                assert (row['project_key'], row['binding_state'], row['binding_state_reason']) == (
                    None, 'unresolved', 'project_key_mismatch')
                assert row['binding_generation'] == 1
                conn.execute("UPDATE session_projects SET project_key=?,binding_state='resolved',binding_state_reason=NULL "
                             "WHERE session_id='forged'", (local.project_key,))
                row = conn.execute("SELECT * FROM session_projects WHERE session_id='forged'").fetchone()
                assert (row['project_key'], row['binding_state'], row['binding_generation']) == (local.project_key, 'resolved', 2)
                assert tuple(conn.execute("SELECT * FROM session_projects WHERE session_id='s-2'").fetchone()) == sibling_before
        finally:
            await storage.close()
    asyncio.run(journey())


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_sqlite_identity_parent_rename_guard(tmp_path: Path, test_agent: str) -> None:
    """N11: even an unreferenced parent cannot change its identity label."""
    path = tmp_path / 'rename.db'
    _sqlite_identity_legacy(path, test_agent)
    storage = SQLiteStorage(path)

    async def journey():
        try:
            await storage.setup()
            # A child FK alone is insufficient: exercise a childless row too.
            solo = await storage.upsert_project(name='childless', repo_root=str(tmp_path),
                                                progress_log_path=str(tmp_path / 'log'))
            before = _sqlite_identity_snapshot(path)
            with storage._connect() as conn:
                conn.execute('UPDATE scribe_projects SET name=name WHERE id=?', (solo.id,))
                conn.commit()
                assert _sqlite_identity_snapshot(path) == before
                with pytest.raises(sqlite3.IntegrityError):
                    conn.execute("UPDATE scribe_projects SET name='renamed' WHERE id=?", (solo.id,))
                conn.rollback()
            assert _sqlite_identity_snapshot(path) == before
        finally:
            await storage.close()
    asyncio.run(journey())


def _sqlite_identity_fault_connections(monkeypatch: pytest.MonkeyPatch, path: Path, fault: str):
    """Inject IO faults at observable SQL boundaries, executing real SQLite DDL."""
    original_connect = sqlite3.connect
    observations = dict(connections=[], fired=False, attempted_off=False, drops=[], before=None)

    class FaultConnection(sqlite3.Connection):
        migrating = False
        replaced = False
        rollback_seen = False
        closed = False
        transaction_at_close = False

        def execute(self, sql, parameters=()):
            normalized = re.sub(r'["`\[\]]', '', ' '.join(sql.upper().split()))
            if re.match(r'PRAGMA FOREIGN_KEYS\s*=\s*(OFF|0)', normalized):
                self.migrating = True
                observations['attempted_off'] = True
                if observations['before'] is None:
                    observations['before'] = _sqlite_identity_snapshot(path)
                if fault == 'off-noop':
                    observations['fired'] = True
                    return super().execute('PRAGMA foreign_keys')
                if fault == 'active-transaction':
                    observations['fired'] = True
                    super().execute('BEGIN')
            if self.migrating and re.match(r'PRAGMA FOREIGN_KEYS\s*=\s*(ON|1)', normalized) and fault == 'restore-on':
                observations['fired'] = True
                return super().execute('PRAGMA foreign_keys')
            if re.match(r'DROP TABLE(?: IF EXISTS)? (SCRIBE_PROJECTS|SESSION_PROJECTS|AGENT_PROJECTS|AGENT_RECENT_PROJECTS)(?:\s|;|$)', normalized):
                observations['drops'].append(normalized)
            cursor = super().execute(sql, parameters)
            if self.migrating and re.match(r'DROP TABLE(?: IF EXISTS)? SCRIBE_PROJECTS(?:\s|;|$)', normalized):
                self.replaced = True
                if fault in ('after-parent', 'rollback'):
                    observations['fired'] = True
                    raise sqlite3.OperationalError('injected identity after-parent failure')
            if self.migrating and fault == 'after-copy' and normalized.startswith('INSERT') and re.search(
                r'FROM SCRIBE_PROJECTS(?:\s|;|$)', normalized
            ):
                observations['fired'] = True
                raise sqlite3.OperationalError('injected identity after-copy failure')
            if self.replaced and fault == 'objects' and normalized.startswith('CREATE') and 'EXTENSION_PROJECT_' in normalized:
                observations['fired'] = True
                raise sqlite3.OperationalError('injected identity object restoration failure')
            if self.replaced and fault == 'validation' and 'PRAGMA FOREIGN_KEY_CHECK' in normalized:
                observations['fired'] = True
                raise sqlite3.OperationalError('injected identity validation failure')
            if self.replaced and fault == 'cancel' and 'PRAGMA FOREIGN_KEY_CHECK' in normalized:
                observations['fired'] = True
                raise asyncio.CancelledError('injected identity cancellation')
            return cursor

        def commit(self):
            if self.replaced and fault == 'commit':
                observations['fired'] = True
                raise sqlite3.OperationalError('injected identity commit failure')
            return super().commit()

        def rollback(self):
            self.rollback_seen = True
            if self.replaced and fault == 'rollback':
                raise sqlite3.OperationalError('injected identity rollback failure')
            return super().rollback()

        def close(self):
            self.transaction_at_close = self.in_transaction
            self.closed = True
            return super().close()

    def connect(database, *args, **kwargs):
        # Snapshot/readback connections intentionally bypass fault injection.
        # Only product connections have check_same_thread=False.
        if Path(database) == path and kwargs.get('check_same_thread') is False:
            kwargs['factory'] = FaultConnection
            connection = original_connect(database, *args, **kwargs)
            observations['connections'].append(connection)
            return connection
        return original_connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, 'connect', connect)
    return observations


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.parametrize('fault', ['after-copy', 'after-parent', 'objects', 'validation', 'commit', 'cancel'])
def test_sqlite_identity_migration_failure_rolls_back(
    tmp_path: Path, test_agent: str, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """N6: injected failure is reached, rolled back on owner, and never ready."""
    path = tmp_path / 'failure.db'
    _sqlite_identity_legacy(path, test_agent, extensions=True)
    observed = _sqlite_identity_fault_connections(monkeypatch, path, fault)
    storage = SQLiteStorage(path)

    async def journey():
        try:
            with pytest.raises((sqlite3.DatabaseError, RuntimeError, asyncio.CancelledError)):
                await storage.setup()
            assert observed['fired'], f'failure boundary never exercised: {fault}'
            assert not storage._initialised
            assert observed['before'] is not None
            assert _sqlite_identity_snapshot(path) == observed['before']
            owners = [conn for conn in observed['connections'] if conn.migrating]
            assert owners and all(conn.rollback_seen for conn in owners)
            assert all(not conn.transaction_at_close for conn in owners)
            with storage._connect() as conn:
                assert conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1
                assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
        finally:
            await storage.close()
    asyncio.run(journey())


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.parametrize('fault', ['off-noop', 'active-transaction'])
def test_sqlite_identity_pragma_failure_aborts_before_drop(
    tmp_path: Path, test_agent: str, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """N7: a failed OFF switch cannot cascade children away."""
    path = tmp_path / 'pragma.db'
    _sqlite_identity_legacy(path, test_agent, extensions=True)
    original = _sqlite_identity_snapshot(path)
    observed = _sqlite_identity_fault_connections(monkeypatch, path, fault)
    storage = SQLiteStorage(path)

    async def journey():
        try:
            with pytest.raises((sqlite3.DatabaseError, RuntimeError)):
                await storage.setup()
            assert observed['attempted_off'] and observed['fired']
            assert observed['drops'] == []
            assert not storage._initialised
            assert _sqlite_identity_snapshot(path) == observed['before']
            _sqlite_identity_assert_preserved(original, _sqlite_identity_snapshot(path))
            with storage._connect() as conn:
                assert conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1
        finally:
            await storage.close()
    asyncio.run(journey())


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.parametrize('fault', ['rollback', 'restore-on'])
def test_sqlite_identity_failed_connection_is_quarantined(
    tmp_path: Path, test_agent: str, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """N6/C5: failed rollback/restoration never returns poisoned owners to a pool."""
    path = tmp_path / 'quarantine.db'
    _sqlite_identity_legacy(path, test_agent, extensions=True)
    observed = _sqlite_identity_fault_connections(monkeypatch, path, fault)
    storage = SQLiteStorage(path)

    async def journey():
        try:
            with pytest.raises((sqlite3.DatabaseError, RuntimeError)):
                await storage.setup()
            assert observed['fired']
            assert not storage._initialised
            owners = [conn for conn in observed['connections'] if conn.migrating]
            assert owners and all(conn.closed for conn in owners)
            for conn in owners:
                with pytest.raises(sqlite3.ProgrammingError, match='closed'):
                    conn.execute('SELECT 1')
            assert storage._pool is None or storage._pool.active == 0
            if fault == 'rollback':
                assert _sqlite_identity_snapshot(path) == observed['before']
            with storage._connect() as conn:
                assert conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1
        finally:
            await storage.close()
    asyncio.run(journey())


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_sqlite_identity_reopen_is_canonical_and_stable(tmp_path: Path, test_agent: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """N9: canonical predicate, one session FK, parent controls, no replay DDL."""
    path = tmp_path / 'reopen.db'
    _sqlite_identity_legacy(path, test_agent)
    first = SQLiteStorage(path)
    asyncio.run(first.setup())
    asyncio.run(first.close())
    with first._connect() as conn:
        assert conn.execute(f'SELECT ({sqlite_schema.SESSION_PROJECTS_CANONICAL_PREDICATE})').fetchone()[0] == 1
        fks = conn.execute('PRAGMA foreign_key_list(session_projects)').fetchall()
        assert [(row['table'], row['from'], row['to'], row['on_delete']) for row in fks] == [
            ('scribe_sessions', 'session_id', 'session_id', 'CASCADE')]
        parent_triggers = [row[0].upper() for row in conn.execute(
            "SELECT sql FROM sqlite_schema WHERE type='trigger' AND tbl_name='scribe_projects'")]
        assert any('DELETE' in sql and 'SESSION_PROJECTS' in sql for sql in parent_triggers)
        assert any('UPDATE OF NAME' in sql and 'RAISE' in sql for sql in parent_triggers)
    before = _sqlite_identity_snapshot(path)
    from scribe_mcp.storage.sqlite.internals import SQLiteInternals
    original = SQLiteInternals.connect
    statements = []

    def traced_connect(internals):
        conn = original(internals)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(SQLiteInternals, 'connect', traced_connect)
    for _ in range(2):
        reopened = SQLiteStorage(path)
        try:
            asyncio.run(reopened.setup())
            assert _sqlite_identity_snapshot(path) == before
        finally:
            asyncio.run(reopened.close())
    destructive = [sql for sql in statements if re.match(r'\s*(DROP TABLE|ALTER TABLE)', sql, re.I)]
    assert destructive == []


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_sqlite_identity_concurrent_reopen(tmp_path: Path, test_agent: str) -> None:
    """N9: independent storage owners serialize the actual legacy upgrade."""
    path = tmp_path / 'concurrent.db'
    roots = _sqlite_identity_legacy(path, test_agent)
    before = _sqlite_identity_snapshot(path)
    barrier = threading.Barrier(2)

    def reopen():
        storage = SQLiteStorage(path)
        barrier.wait(timeout=10)
        try:
            asyncio.run(storage.setup())
            return 'ready'
        except sqlite3.OperationalError as exc:
            assert 'locked' in str(exc).lower(), str(exc)
            assert not storage._initialised
            return 'bounded-contention'
        finally:
            asyncio.run(storage.close())

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: reopen(), range(2)))
    assert 'ready' in results
    storage = SQLiteStorage(path)

    async def journey():
        try:
            await storage.setup()
            _sqlite_identity_assert_preserved(before, _sqlite_identity_snapshot(path))
            sibling = await _sqlite_identity_add_sibling(storage, roots)
            assert sibling.id > 900
            with storage._connect() as conn:
                assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
                assert conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1
        finally:
            await storage.close()
    asyncio.run(journey())


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.parametrize('operation', ['delete', 'docs'])
@pytest.mark.parametrize('serial_order', ['insert-before-write', 'insert-behind-lock'])
def test_sqlite_identity_two_connection_mutation_order(
    tmp_path: Path, test_agent: str, monkeypatch: pytest.MonkeyPatch, operation: str, serial_order: str
) -> None:
    """N5: barriers at the real SQLite boundary, with independent writer owners."""
    path = tmp_path / 'race.db'
    roots = _sqlite_identity_legacy(path, test_agent)
    original_connect = sqlite3.connect
    reached, release, insert_attempted = threading.Event(), threading.Event(), threading.Event()
    state = dict(armed=False, owner=None, paused=False)

    class RaceConnection(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            normalized = ' '.join(sql.upper().split())
            targeted = (normalized.startswith('DELETE FROM SCRIBE_PROJECTS')
                        or normalized.startswith('DELETE FROM AGENT_PROJECTS')
                        or (normalized.startswith('UPDATE SCRIBE_PROJECTS') and 'DOCS_JSON' in normalized))
            is_owner = state['armed'] and id(self) == state['owner']
            if (state['armed'] and id(self) != state['owner']
                and (normalized.startswith('INSERT INTO SCRIBE_PROJECTS')
                     or normalized.startswith('CREATE UNIQUE INDEX'))):
                insert_attempted.set()
            before = serial_order == 'insert-before-write'
            boundary = targeted or normalized.startswith('BEGIN IMMEDIATE')
            if is_owner and not state['paused'] and boundary and before and not self.in_transaction:
                state['paused'] = True
                reached.set()
                assert release.wait(10), 'controller did not release pre-write barrier'
            cursor = super().execute(sql, parameters)
            if is_owner and not state['paused'] and boundary and not before and self.in_transaction:
                state['paused'] = True
                reached.set()
                assert release.wait(10), 'controller did not release held-write-lock barrier'
            return cursor

    def connect(database, *args, **kwargs):
        if Path(database) == path and kwargs.get('check_same_thread') is False:
            kwargs['factory'] = RaceConnection
        return original_connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, 'connect', connect)
    writer, sibling_writer = SQLiteStorage(path), SQLiteStorage(path)
    asyncio.run(writer.setup())
    asyncio.run(sibling_writer.setup())
    owner = writer._pool.acquire()
    state['owner'] = id(owner)
    writer._pool.release(owner)
    state['armed'] = True

    async def mutate():
        if operation == 'delete':
            return await writer.delete_project('shared')
        return await writer.update_project_docs('shared', '{"race":"A"}')

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            mutation = executor.submit(lambda: asyncio.run(mutate()))
            try:
                assert reached.wait(10), 'public mutation never reached a write serialization boundary'
                insertion = executor.submit(lambda: asyncio.run(_sqlite_identity_add_sibling(sibling_writer, roots)))
                if serial_order == 'insert-before-write':
                    sibling = insertion.result(timeout=10)
                    expected = _sqlite_identity_snapshot(path)
                    release.set()
                    assert mutation.result(timeout=10) is False
                    assert _sqlite_identity_snapshot(path) == expected
                else:
                    assert insert_attempted.wait(10), 'second connection never attempted competing insertion'
                    assert not insertion.done(), 'second writer bypassed an acquired SQLite write lock'
                    release.set()
                    assert mutation.result(timeout=10) is True
                    sibling = insertion.result(timeout=10)
                    fetched = asyncio.run(sibling_writer.fetch_project('shared', repo_root=roots['repo-b']))
                    assert fetched.id == sibling.id and fetched.docs_json == '{"owner":"B"}'
                    with writer._connect() as conn:
                        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
                        other = conn.execute('SELECT description FROM scribe_projects WHERE id=2').fetchone()[0]
                        assert other == 'preserve-other'
            finally:
                release.set()
                # Consume completion/exception before any connection is closed.
                # A failed legacy insertion can leave its owner's transaction
                # open. Close that owner before awaiting the first writer, and
                # retain the original prerequisite failure as the test error.
                if 'insertion' in locals() and insertion.done() and insertion.exception() is not None:
                    asyncio.run(sibling_writer.close())
                    try:
                        mutation.result(timeout=10)
                    except (sqlite3.DatabaseError, AssertionError):
                        pass
                elif not mutation.done():
                    mutation.result(timeout=10)
    finally:
        state['armed'] = False
        asyncio.run(writer.close())
        asyncio.run(sibling_writer.close())


async def _sqlite_identity_reader_context(router, storage, root, session, test_agent, target_name):
    from dataclasses import replace
    from scribe_mcp.shared.execution_context import (
        AgentAttributionV1, AuthorizationEvidenceV1, ResolvedProjectTargetV1,
        build_resolved_request_context,
    )
    binding = await storage.get_session_project(session)
    record = await storage.fetch_project(target_name, repo_root=root)
    context = await router.build_execution_context(dict(
        repo_root=root, session_id=session, stable_session_id=session,
        mode='project', intent='identity-regression',
        transport_session_id=f'identity-reader::actor={test_agent}',
        scope_provenance=dict(repo_root='verified', stable_session_id='verified'),
        trust_level='verified', session_binding=binding,
    ))
    immutable = build_resolved_request_context(
        caller_session_key=session,
        resolved_target=ResolvedProjectTargetV1(
            project_key=record.project_key, project_name=record.name,
            canonical_repo_root=root, repository_id=record.repo_id,
            resolution_source='caller_default', default_binding_generation=binding.binding_generation,
        ),
        agent_attribution=AgentAttributionV1(agent=test_agent, agent_id=test_agent),
        correlation_id='identity-reader-request', operating_mode='project',
        authorization_evidence=AuthorizationEvidenceV1(source='server_verified', verified=True,
                                                       scope_refs=(f'repo:{record.repo_id}',)),
    )
    return replace(context, resolved_request_context=immutable)


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.parametrize('reader', ['helper', 'state', 'get-project'])
@pytest.mark.parametrize('selection', ['attributable', 'unattributable', 'recents-only'])
@pytest.mark.parametrize('cache', ['cold', 'warm'])
@pytest.mark.parametrize('authority', ['local', 'absent'])
def test_sqlite_identity_selection_never_repoints(
    tmp_path: Path, test_agent: str, monkeypatch: pytest.MonkeyPatch,
    reader: str, selection: str, cache: str, authority: str
) -> None:
    """N2: singleton B plus stale A metadata is valid on the old schema too."""
    from scribe_mcp import server
    from scribe_mcp.shared.execution_context import RouterContextManager
    from scribe_mcp.state.agent_manager import AgentContextManager
    from scribe_mcp.state.manager import StateManager
    from scribe_mcp.tools.agent_project_utils import get_agent_project_data
    from scribe_mcp.tools.get_project import get_project

    path = tmp_path / 'reader.db'
    roots = {name: str(tmp_path / name) for name in ('repo-a', 'repo-b')}
    for root in roots.values():
        Path(root).mkdir()
        (Path(root) / 'PROGRESS_LOG.md').write_text(f'private:{root}\n')
    storage = SQLiteStorage(path)
    manager = StateManager(path=path, storage_backend=storage)
    router = RouterContextManager(storage_backend=storage)
    agent_manager = AgentContextManager(storage, manager)
    monkeypatch.setattr(server, 'storage_backend', storage)
    monkeypatch.setattr(server, 'state_manager', manager)
    monkeypatch.setattr(server, 'router_context_manager', router)
    monkeypatch.setattr(server, 'agent_context_manager', agent_manager)
    monkeypatch.setattr(server, 'agent_identity', None)

    async def journey():
        token = None
        try:
            await storage.setup()
            manager._backend_ready = True
            local = await storage.upsert_project(name='local', repo_root=roots['repo-a'],
                                          progress_log_path=str(Path(roots['repo-a']) / 'PROGRESS_LOG.md'))
            foreign = await _sqlite_identity_add_sibling(storage, roots)
            await storage.upsert_session(session_id='reader-a', repo_root=roots['repo-a'], agent_id=test_agent)
            await storage.set_session_project('reader-a', local.project_key)
            if selection != 'recents-only':
                await storage.set_agent_project(test_agent, 'shared', expected_version=None, updated_by=test_agent,
                                                session_id='reader-a' if selection == 'attributable' else '')
            with storage._connect() as conn:
                conn.execute('INSERT INTO agent_recent_projects(agent_id,project_name) VALUES(?,?)', (test_agent, 'shared'))
                # The global compatibility label is deliberately inert.
                if selection != 'recents-only':
                    conn.execute('INSERT INTO agent_projects(agent_id,project_name,version) VALUES(?,?,?)', ('Scribe', 'shared', 19))
            manager._recent_projects_cache = ['shared']
            if cache == 'warm':
                stale = dict(name='shared', root=roots['repo-b'], project_key=foreign.project_key,
                             progress_log=str(Path(roots['repo-b']) / 'PROGRESS_LOG.md'))
                manager._projects_cache = {'shared': dict(stale)}
                manager._projects_cache_at = float('inf')
                manager._session_projects_cache['reader-a'] = dict(stale)
            if authority == 'local':
                context = await _sqlite_identity_reader_context(router, storage, roots['repo-a'], 'reader-a', test_agent, 'local')
                token = router.set_current(context)
            before = _sqlite_identity_snapshot(path)
            file_before = (Path(roots['repo-b']) / 'PROGRESS_LOG.md').read_bytes()
            if reader == 'helper':
                project, recent = await get_agent_project_data(test_agent)
                assert not project or project.get('name') != 'shared', project
            elif reader == 'state':
                state = await manager.load()
                assert state.current_project != 'shared', state
            else:
                result = await get_project(agent=test_agent, format='structured')
                assert result.get('name') != 'shared', result
                assert result.get('project', {}).get('name') != 'shared', result
            assert (Path(roots['repo-b']) / 'PROGRESS_LOG.md').read_bytes() == file_before
            after = _sqlite_identity_snapshot(path)
            for table in ('scribe_projects', 'session_projects', 'agent_projects', 'scribe_entries'):
                assert after['rows'][table] == before['rows'][table], table
            if authority == 'local':
                assert router.get_current() is context
                assert context.resolved_request_context.resolved_target.project_name == 'local'
        finally:
            if token is not None:
                router.reset(token)
            await storage.close()
    asyncio.run(journey())


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.parametrize('reader', ['helper', 'state', 'get-project'])
def test_sqlite_identity_legitimate_reader_still_resolves(
    tmp_path: Path, test_agent: str, monkeypatch: pytest.MonkeyPatch, reader: str
) -> None:
    """N2 positive: current verified B authority still selects B without writes."""
    from scribe_mcp import server
    from scribe_mcp.shared.execution_context import RouterContextManager
    from scribe_mcp.state.agent_manager import AgentContextManager
    from scribe_mcp.state.manager import StateManager
    from scribe_mcp.tools.agent_project_utils import get_agent_project_data
    from scribe_mcp.tools.get_project import get_project

    path = tmp_path / 'legitimate-reader.db'
    root = tmp_path / 'repo-b'
    root.mkdir()
    log = root / 'PROGRESS_LOG.md'
    log.write_text('private B data\n')
    storage = SQLiteStorage(path)
    manager = StateManager(path=path, storage_backend=storage)
    router = RouterContextManager(storage_backend=storage)
    monkeypatch.setattr(server, 'storage_backend', storage)
    monkeypatch.setattr(server, 'state_manager', manager)
    monkeypatch.setattr(server, 'router_context_manager', router)
    monkeypatch.setattr(server, 'agent_context_manager', AgentContextManager(storage, manager))
    monkeypatch.setattr(server, 'agent_identity', None)

    async def journey():
        token = None
        try:
            await storage.setup()
            manager._backend_ready = True
            record = await storage.upsert_project(name='shared', repo_root=str(root), progress_log_path=str(log))
            await storage.upsert_session(session_id='reader-b', repo_root=str(root), agent_id=test_agent)
            await storage.set_session_project('reader-b', record.project_key)
            await storage.set_agent_project(test_agent, 'shared', expected_version=None,
                                            updated_by=test_agent, session_id='reader-b')
            context = await _sqlite_identity_reader_context(router, storage, str(root), 'reader-b', test_agent, 'shared')
            token = router.set_current(context)
            before = _sqlite_identity_snapshot(path)
            if reader == 'helper':
                project, recent = await get_agent_project_data(test_agent)
                assert project['name'] == 'shared' and project['root'] == str(root)
                assert 'shared' in recent
            elif reader == 'state':
                state = await manager.load()
                assert state.current_project == 'shared'
                assert state.get_session_project('reader-b')['project_key'] == record.project_key
                assert state.get_project('shared')['root'] == str(root)
            else:
                result = await get_project(agent=test_agent, format='structured')
                project = result.get('project') or result
                assert project['name'] == 'shared' and project['root'] == str(root)
            assert router.get_current() is context
            assert log.read_text() == 'private B data\n'
            after = _sqlite_identity_snapshot(path)
            for table in ('scribe_projects', 'session_projects', 'agent_projects', 'scribe_entries'):
                assert after['rows'][table] == before['rows'][table], table
        finally:
            if token is not None:
                router.reset(token)
            await storage.close()
    asyncio.run(journey())


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.parametrize('invalid_shape', ['unexpected-name-fk', 'dangling-id-fk'])
def test_sqlite_identity_unknown_relation_fails_before_mutation(
    tmp_path: Path, test_agent: str, invalid_shape: str
) -> None:
    """Unknown incoming name FKs and existing dangling rows cannot be discarded."""
    path = tmp_path / 'unsupported.db'
    _sqlite_identity_legacy(path, test_agent)
    # This offline writer constructs pre-existing corrupt input only.
    # Product connections still require foreign_keys=ON.
    with sqlite3.connect(path) as conn:
        if invalid_shape == 'unexpected-name-fk':
            conn.execute('CREATE TABLE unknown_label_child (label TEXT REFERENCES scribe_projects(name))')
            conn.execute("INSERT INTO unknown_label_child VALUES('shared')")
        else:
            conn.execute('CREATE TABLE unknown_id_child (id INTEGER REFERENCES scribe_projects(id))')
            conn.execute('INSERT INTO unknown_id_child VALUES(987654)')
    before = _sqlite_identity_snapshot(path)
    storage = SQLiteStorage(path)

    async def journey():
        try:
            with pytest.raises((sqlite3.DatabaseError, RuntimeError, ValueError)):
                await storage.setup()
            assert not storage._initialised
            assert _sqlite_identity_snapshot(path) == before
        finally:
            await storage.close()
    asyncio.run(journey())


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.parametrize('scenario', ['authorized-explicit', 'foreign-append', 'ambiguous-unbound'])
def test_sqlite_identity_real_runtime_targeting_preserves_defaults(
    tmp_path: Path, test_agent: str, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    """Real dispatch/tools/backend: request-local targets cannot mutate defaults."""
    from dataclasses import replace
    from types import SimpleNamespace
    import importlib
    from scribe_mcp import server
    from scribe_mcp.shared.execution_context import RouterContextManager, ResolvedRequestContextV1
    from scribe_mcp.shared.tool_runtime import execute_tool_call
    from scribe_mcp.state.agent_manager import AgentContextManager
    from scribe_mcp.state.manager import StateManager
    from scribe_mcp.tools.append_entry import append_entry
    from scribe_mcp.tools.get_project import get_project

    path = tmp_path / 'runtime.db'
    root_a, root_b = tmp_path / 'repo-a', tmp_path / 'repo-b'
    local_settings = replace(
        server.settings, project_root=tmp_path, default_repo_root=tmp_path,
        trusted_repo_roots=(root_a, root_b), default_state_path=tmp_path / 'state.json',
        sqlite_path=path, db_url=None, allow_network=False,
    )
    monkeypatch.setattr(server, 'settings', local_settings)
    monkeypatch.setattr(importlib.import_module('scribe_mcp.tools.append_entry'), 'settings', local_settings)
    for root in (root_a, root_b):
        root.mkdir()
        (root / '.git').mkdir()
    storage = SQLiteStorage(path)
    manager = StateManager(path=path, storage_backend=storage)
    router = RouterContextManager(storage_backend=storage)
    monkeypatch.setattr(server, 'storage_backend', storage)
    monkeypatch.setattr(server, 'state_manager', manager)
    monkeypatch.setattr(server, 'router_context_manager', router)
    monkeypatch.setattr(server, 'agent_context_manager', AgentContextManager(storage, manager))
    monkeypatch.setattr(server, 'agent_identity', None)
    observed = []

    async def actual_get(agent, project=None, format='structured'):
        context = router.get_current()
        observed.append(context)
        if scenario == 'authorized-explicit':
            assert isinstance(context.resolved_request_context, ResolvedRequestContextV1)
            immutable = context.resolved_request_context
            assert immutable.resolved_target.project_name == 'explicit'
            assert immutable.resolved_target.canonical_repo_root == str(root_a)
            result = await get_project(agent=agent, project=project, format=format)
            assert router.get_current() is context
            assert context.resolved_request_context is immutable
            return result
        return await get_project(agent=agent, project=project, format=format)

    async def actual_append(agent, project, message, format='structured'):
        observed.append(router.get_current())
        return await append_entry(agent=agent, project=project, message=message, format=format)

    async def journey():
        try:
            await storage.setup()
            manager._backend_ready = True
            for name, root in (('shared', root_a), ('explicit', root_a), ('foreign', root_b), ('shared', root_b)):
                log = root / f'{name}.md'
                log.write_text(f'{root.name}/{name}:preserved\n')
                record = await storage.upsert_project(name=name, repo_root=str(root), progress_log_path=str(log))
                if (name, root) == ('shared', root_a):
                    shared_a = record
            transport = f'identity-runtime::actor={test_agent}'
            await storage.upsert_session(session_id='runtime-a', transport_session_id=transport,
                                          repo_root=str(root_a), agent_id=test_agent, mode='project')
            await storage.upsert_agent_session(
                agent_id=test_agent, session_id='runtime-a', metadata={},
            )
            await storage.set_session_project('runtime-a', shared_a.project_key)
            await storage.set_agent_project(test_agent, 'shared', expected_version=None,
                                            updated_by=test_agent, session_id='runtime-a')
            before = _sqlite_identity_snapshot(path)
            files = {str(file): file.read_bytes() for root in (root_a, root_b)
                     for file in root.rglob('*') if file.is_file()}
            tool = 'append_entry' if scenario == 'foreign-append' else 'get_project'
            arguments = dict(agent=test_agent, format='structured',
                             project={'authorized-explicit': 'explicit', 'foreign-append': 'foreign',
                                      'ambiguous-unbound': 'shared'}[scenario])
            if tool == 'append_entry':
                arguments['message'] = 'must never reach foreign file'
            context_payload = dict(mode='project', transport_session_id=transport)
            transport_base = 'identity-runtime'
            if scenario == 'ambiguous-unbound':
                context_payload['transport_session_id'] = f'identity-unbound::actor={test_agent}'
                transport_base = 'identity-unbound'
            try:
                result = await execute_tool_call(
                    name=tool, arguments=arguments, kwargs={'context': context_payload},
                    registry={'get_project': actual_get, 'append_entry': actual_append},
                    app=SimpleNamespace(request_context=SimpleNamespace(
                        request=SimpleNamespace(headers={'mcp-session-id': transport_base}))),
                    storage_backend=storage,
                    settings=SimpleNamespace(project_root=tmp_path / 'unregistered-server-root', public_release=False),
                    state_manager=manager, router_context_manager=router,
                    sentinel_only=set(), sentinel_allowed={'get_project'},
                    log_scope_violation_cb=lambda *_args, **_kwargs: None,
                )
            except ValueError as exc:
                assert scenario != 'authorized-explicit', str(exc)
                result = {'ok': False, 'error': str(exc)}
            if scenario == 'authorized-explicit':
                project = result.get('project') or result
                assert project['name'] == 'explicit' and project['root'] == str(root_a)
                assert observed
            else:
                assert result.get('ok') is False or result.get('error'), result
            after = _sqlite_identity_snapshot(path)
            for table in ('session_projects', 'agent_projects', 'scribe_projects', 'scribe_entries'):
                assert after['rows'][table] == before['rows'][table], table
            assert {str(file): file.read_bytes() for root in (root_a, root_b)
                    for file in root.rglob('*') if file.is_file()} == files
        finally:
            try:
                await storage.end_session('runtime-a')
            finally:
                await storage.close()
    asyncio.run(journey())


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_sqlite_identity_additive_child_columns_survive_rebuild(
    tmp_path: Path, test_agent: str
) -> None:
    """Ordinary child extensions retain their schema and typed payload on upgrade."""
    path = tmp_path / 'child-extensions.db'
    _sqlite_identity_legacy(path, test_agent, extensions=True)
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            ALTER TABLE session_projects ADD COLUMN extension_text TEXT COLLATE NOCASE
                NOT NULL DEFAULT 'kept' CHECK(length(extension_text) > 0);
            ALTER TABLE session_projects ADD COLUMN extension_blob BLOB;
            ALTER TABLE session_projects ADD COLUMN extension_generated TEXT
                GENERATED ALWAYS AS (extension_text || ':' || session_id) VIRTUAL;
            ALTER TABLE agent_projects ADD COLUMN extension_real REAL DEFAULT 1.25;
            ALTER TABLE agent_recent_projects ADD COLUMN extension_integer INTEGER DEFAULT 9007199254740993;
            CREATE INDEX extension_session_text ON session_projects(extension_text COLLATE NOCASE);
            CREATE VIEW extension_session_view AS
                SELECT session_id, extension_generated, extension_blob FROM session_projects;
            CREATE TABLE extension_session_audit (session_id TEXT, old_value TEXT, new_value TEXT);
            CREATE TRIGGER extension_session_update AFTER UPDATE OF extension_text ON session_projects
            BEGIN
                INSERT INTO extension_session_audit VALUES(OLD.session_id, OLD.extension_text, NEW.extension_text);
            END;
        """)
        sessions = [row[0] for row in conn.execute('SELECT session_id FROM session_projects ORDER BY session_id')]
        assert len(sessions) == 3
        for index, session in enumerate(sessions):
            conn.execute('UPDATE session_projects SET extension_text=?, extension_blob=? WHERE session_id=?',
                         (f'Kept-{index}', None if index == 0 else bytes([0, index, 255]), session))
    before = _sqlite_identity_snapshot(path)
    storage = SQLiteStorage(path)

    async def journey():
        try:
            await storage.setup()
            after = _sqlite_identity_snapshot(path)
            _sqlite_identity_assert_preserved(before, after)
            assert all(obj in after['schema'] for obj in before['schema']
                       if obj[1].startswith('extension_'))
            with storage._connect() as conn:
                assert conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1
                assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
                assert conn.execute("SELECT seq FROM sqlite_sequence WHERE name='scribe_projects'").fetchone()[0] == 900
                assert conn.execute("SELECT session_id FROM session_projects WHERE extension_text='KEPT-0'").fetchone()[0] == sessions[0]
                assert conn.execute('SELECT extension_generated FROM extension_session_view WHERE session_id=?',
                                    (sessions[0],)).fetchone()[0] == f'Kept-0:{sessions[0]}'
                for table in ('session_projects', 'agent_projects', 'agent_recent_projects'):
                    assert not any(row[2] == 'scribe_projects' and row[4] == 'name'
                                   for row in conn.execute(f'PRAGMA foreign_key_list({table})'))
                generation = conn.execute('SELECT binding_generation FROM session_projects WHERE session_id=?',
                                          (sessions[0],)).fetchone()[0]
                conn.execute('UPDATE session_projects SET extension_text=? WHERE session_id=?',
                             ('Changed', sessions[0]))
                assert tuple(conn.execute('SELECT * FROM extension_session_audit ORDER BY rowid DESC LIMIT 1').fetchone()) == (
                    sessions[0], 'Kept-0', 'Changed')
                assert conn.execute('SELECT binding_generation FROM session_projects WHERE session_id=?',
                                    (sessions[0],)).fetchone()[0] == generation
                with pytest.raises(sqlite3.IntegrityError):
                    conn.execute('UPDATE session_projects SET extension_text=? WHERE session_id=?', ('', sessions[0]))
        finally:
            await storage.close()
        expected = _sqlite_identity_snapshot(path)
        for _ in range(2):
            reopened = SQLiteStorage(path)
            try:
                await reopened.setup()
                assert _sqlite_identity_snapshot(path) == expected
                with reopened._connect() as conn:
                    assert conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1
                    assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
            finally:
                await reopened.close()
    asyncio.run(journey())


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.parametrize('unsupported', [False, True], ids=['on-conflict-fail', 'unsupported-sort-order'])
def test_sqlite_identity_unique_name_on_conflict_upgrade(
    tmp_path: Path, test_agent: str, monkeypatch: pytest.MonkeyPatch, unsupported: bool
) -> None:
    """Retire supported alternate uniqueness; reject unsupported DDL without effects."""
    constraint = 'UNIQUE(name DESC)' if unsupported else 'UNIQUE(name)'
    ddl = _SQLITE_IDENTITY_LEGACY_DDL.replace('name TEXT NOT NULL UNIQUE,', 'name TEXT NOT NULL,')
    ddl = ddl.replace('bridge_managed INTEGER NOT NULL DEFAULT 0\n);',
                      f'bridge_managed INTEGER NOT NULL DEFAULT 0,\n    {constraint} ON CONFLICT FAIL\n);', 1)
    assert ddl != _SQLITE_IDENTITY_LEGACY_DDL
    monkeypatch.setitem(globals(), '_SQLITE_IDENTITY_LEGACY_DDL', ddl)
    path = tmp_path / 'alternate-unique.db'
    roots = _sqlite_identity_legacy(path, test_agent)
    before = _sqlite_identity_snapshot(path)
    storage = SQLiteStorage(path)

    async def journey():
        error = None
        try:
            try:
                await storage.setup()
            except RuntimeError as exc:
                error = exc
            if unsupported:
                assert _sqlite_identity_snapshot(path) == before, 'unsupported DDL changed database/ledger'
                assert error is not None and 'uniqueness' in str(error), error
                return
            assert error is None, str(error)
            _sqlite_identity_assert_preserved(before, _sqlite_identity_snapshot(path))
            sibling = await _sqlite_identity_add_sibling(storage, roots)
            assert sibling.project_key != compute_project_key(repo_root=roots['repo-a'], project_name='shared')
            with storage._connect() as conn:
                assert sqlite_schema._identity_upgrade_tables(conn) == []
                assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
                assert conn.execute("SELECT count(*) FROM scribe_migrations WHERE name='sqlite_project_identity_canonical'").fetchone()[0] == 1
        finally:
            await storage.close()
    asyncio.run(journey())


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_sqlite_identity_concurrent_legacy_missing_columns_upgrade(tmp_path: Path, test_agent: str) -> None:
    """The waiting independent owner refreshes all inventory under its write lock."""
    path = tmp_path / 'missing-identity-columns.db'
    roots = _sqlite_identity_legacy(path, test_agent, extensions=True)
    with sqlite3.connect(path) as conn:
        conn.execute('ALTER TABLE scribe_projects DROP COLUMN repo_id')
        conn.execute('ALTER TABLE scribe_projects DROP COLUMN project_key')
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
    before = _sqlite_identity_snapshot(path)
    assert not {'repo_id', 'project_key'} & set(before['columns']['scribe_projects'])
    reached, release = threading.Event(), threading.Event()
    owners = (SQLiteStorage(path), SQLiteStorage(path))
    connection_ids = []

    def upgrade(owner: SQLiteStorage, waiting: bool):
        statements = []
        timed_out = []
        with owner._internals._write_gate:
            conn = owner._internals.connect()
            connection_ids.append(id(conn))

            def trace(sql):
                statements.append(sql)
                if sql.strip().upper() == 'BEGIN IMMEDIATE':
                    reached.set()
                    if not release.wait(20):
                        timed_out.append(True)

            if waiting:
                conn.set_trace_callback(trace)
            try:
                sqlite_schema._upgrade_project_identity_connection(conn)
                assert conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1
                assert not timed_out, 'independent-owner barrier timed out'
                return conn.total_changes, statements
            finally:
                conn.close()
                asyncio.run(owner.close())

    with ThreadPoolExecutor(max_workers=2) as executor:
        second = executor.submit(upgrade, owners[1], True)
        try:
            assert reached.wait(20), 'second owner did not finish preflight'
            executor.submit(upgrade, owners[0], False).result(timeout=20)
            after_first = _sqlite_identity_snapshot(path)
            with sqlite3.connect(path) as conn:
                schema_version = conn.execute('PRAGMA schema_version').fetchone()[0]
        finally:
            release.set()
        changed, statements = second.result(timeout=20)
    assert len(set(connection_ids)) == 2
    assert changed == 0, 'already canonical second owner changed data or ledger'
    assert not any(re.match(r'\s*(CREATE|DROP|ALTER|INSERT|UPDATE|DELETE|REPLACE)\b', sql, re.I)
                   for sql in statements), statements
    assert _sqlite_identity_snapshot(path) == after_first
    _sqlite_identity_assert_preserved(before, after_first)
    with sqlite3.connect(path) as conn:
        assert conn.execute('PRAGMA schema_version').fetchone()[0] == schema_version
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
        assert conn.execute("SELECT repo_id,project_key FROM scribe_projects WHERE name='shared'").fetchone() == (
            compute_repo_id(roots['repo-a']), compute_project_key(repo_root=roots['repo-a'], project_name='shared'))


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_sqlite_identity_partial_parent_unique_index_survives_upgrade(
    tmp_path: Path, test_agent: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Partial uniqueness is extension data, not global name identity."""
    from scribe_mcp.storage.sqlite.internals import SQLiteInternals

    path = tmp_path / 'partial-parent-index.db'
    roots = _sqlite_identity_legacy(path, test_agent)
    index_name = 'parent_extension_unique'
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE UNIQUE INDEX parent_extension_unique ON scribe_projects(name) WHERE bridge_managed=1')
        index_sql = conn.execute('SELECT sql FROM sqlite_schema WHERE name=?', (index_name,)).fetchone()[0]
    before = _sqlite_identity_snapshot(path)
    statements = []
    original_connect = SQLiteInternals.connect

    def traced_connect(internals):
        conn = original_connect(internals)
        conn.set_trace_callback(statements.append)
        return conn

    def check_index(conn, sibling_id):
        retained = conn.execute('SELECT sql FROM sqlite_schema WHERE name=?', (index_name,)).fetchone()
        assert retained is not None, 'migration silently discarded partial parent unique index'
        assert retained[0] == index_sql
        entry = next(row for row in conn.execute("PRAGMA index_list('scribe_projects')") if row[1] == index_name)
        assert entry[2] == 1 and entry[4] == 1, 'unique/partial flags changed'
        assert conn.execute('SELECT bridge_managed FROM scribe_projects WHERE id=?', (sibling_id,)).fetchone()[0] == 0
        with pytest.raises(sqlite3.IntegrityError, match='scribe_projects.name'):
            conn.execute('UPDATE scribe_projects SET bridge_managed=1 WHERE id=?', (sibling_id,))
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
        assert sqlite_schema._identity_upgrade_tables(conn) == []
        assert conn.execute("SELECT count(*) FROM scribe_migrations WHERE name='sqlite_project_identity_canonical'").fetchone()[0] == 1

    async def journey():
        storage = SQLiteStorage(path)
        try:
            await storage.setup()
            after = _sqlite_identity_snapshot(path)
            assert any(obj[1] == index_name and obj[3] == index_sql for obj in after['schema']), (
                'migration silently discarded partial parent unique index')
            _sqlite_identity_assert_preserved(before, after)
            sibling = await _sqlite_identity_add_sibling(storage, roots)
            with storage._connect() as conn:
                check_index(conn, sibling.id)
        finally:
            await storage.close()
        expected = _sqlite_identity_snapshot(path)
        monkeypatch.setattr(SQLiteInternals, 'connect', traced_connect)
        for _ in range(2):
            reopened = SQLiteStorage(path)
            try:
                await reopened.setup()
                with reopened._connect() as conn:
                    check_index(conn, sibling.id)
                assert _sqlite_identity_snapshot(path) == expected
            finally:
                await reopened.close()
        assert not any(re.match(r'\s*(DROP\s+TABLE|ALTER\s+TABLE)\b', sql, re.I)
                       for sql in statements), statements
    asyncio.run(journey())


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.parametrize('partial_unique', [False, True])
def test_sqlite_identity_unkeyed_nonunique_parent_bootstrap(tmp_path, partial_unique):
    path = tmp_path / 'unkeyed_parent.db'
    root = str(tmp_path / 'repo_a')
    extension_sql = ('CREATE UNIQUE INDEX parent_extension ON scribe_projects(name) WHERE extra_num=1'
                     if partial_unique else 'CREATE INDEX parent_extension ON scribe_projects(extra_num)')
    with sqlite3.connect(path) as conn:
        conn.execute('''CREATE TABLE scribe_projects (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, repo_root TEXT NOT NULL,
            progress_log_path TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, docs_json TEXT,
            extra_blob BLOB, extra_num REAL CHECK(extra_num >= 0),
            extra_generated TEXT GENERATED ALWAYS AS (hex(extra_blob)) VIRTUAL)''')
        conn.execute(extension_sql)
        conn.execute('CREATE VIEW parent_extension_view AS SELECT id, extra_blob FROM scribe_projects')
        conn.executemany('INSERT INTO scribe_projects(name,repo_root,progress_log_path,extra_blob,extra_num) '
                         'VALUES(?,?,?,?,?)', [('alias-project', root, '/first', b'\x00\xff', 0.5),
                                               ('alias_project', root, '/second', None, 2.5)])
        before = conn.execute('SELECT id,name,repo_root,progress_log_path,created_at,updated_at,docs_json,'
                              'extra_blob,typeof(extra_blob),extra_num,typeof(extra_num),extra_generated '
                              'FROM scribe_projects ORDER BY id').fetchall()
        parent_sql = conn.execute("SELECT sql FROM sqlite_schema WHERE name='scribe_projects'").fetchone()[0]

    async def journey():
        storage = SQLiteStorage(path)
        try:
            await storage.setup()
            with storage._connect() as conn:
                after = conn.execute('SELECT id,name,repo_root,progress_log_path,created_at,updated_at,docs_json,'
                                     'extra_blob,typeof(extra_blob),extra_num,typeof(extra_num),extra_generated '
                                     'FROM scribe_projects ORDER BY id').fetchall()
                assert [tuple(row) for row in after] == before
                assert conn.execute("SELECT sql FROM sqlite_schema WHERE name='parent_extension'").fetchone()[0] == extension_sql
                upgraded_sql = conn.execute("SELECT sql FROM sqlite_schema WHERE name='scribe_projects'").fetchone()[0]
                assert parent_sql.removesuffix(')') in upgraded_sql
                identities = conn.execute('SELECT repo_id,project_key FROM scribe_projects ORDER BY id').fetchall()
                assert [row[0] for row in identities] == [compute_repo_id(root)] * 2
                assert identities[0][1] == compute_project_key(repo_root=root, project_name='alias-project')
                assert identities[1][1].startswith('pk_legacy_')
                assert len({row[1] for row in identities}) == 2
                assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
                assert conn.execute("SELECT count(*) FROM scribe_migrations WHERE name='sqlite_project_identity_canonical'").fetchone()[0] == 1
            sibling = await storage.upsert_project(name='alias-project', repo_root=str(tmp_path / 'repo_b'),
                                                  progress_log_path='/sibling')
            assert sibling.project_key != identities[0][1]
        finally:
            await storage.close()
        expected = _sqlite_identity_snapshot(path)
        for _ in range(2):
            reopened = SQLiteStorage(path)
            try:
                await reopened.setup()
                assert _sqlite_identity_snapshot(path) == expected
            finally:
                await reopened.close()
    asyncio.run(journey())


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.parametrize('global_unique', [False, True])
def test_sqlite_identity_mixed_keyed_nullable_identity_survives_backfill(tmp_path, global_unique):
    from scribe_mcp.storage.models import normalize_repo_root

    path = tmp_path / 'mixed_identity.db'
    roots = [str(tmp_path / f'repo_{index}') + '/./' for index in range(4)]
    with sqlite3.connect(path) as conn:
        conn.execute('''CREATE TABLE scribe_projects (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL'''
                     + (' UNIQUE' if global_unique else '') + ''', repo_root TEXT NOT NULL,
            repo_id TEXT, project_key TEXT, progress_log_path TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, docs_json TEXT,
            extension_blob BLOB, extension_num REAL,
            extension_generated TEXT GENERATED ALWAYS AS (hex(extension_blob)) VIRTUAL)''')
        conn.execute('CREATE INDEX mixed_extension_blob ON scribe_projects(extension_blob)')
        conn.execute('CREATE VIEW mixed_extension_view AS SELECT id, extension_generated FROM scribe_projects')
        conn.execute('CREATE TABLE mixed_extension_updates(parent_id INTEGER)')
        conn.execute('''CREATE TRIGGER mixed_extension_update AFTER UPDATE ON scribe_projects
                        BEGIN INSERT INTO mixed_extension_updates VALUES(OLD.id); END''')
        conn.executemany('INSERT INTO scribe_projects(name,repo_root,repo_id,project_key,progress_log_path,'
                         'extension_blob,extension_num) VALUES(?,?,?,?,?,?,?)', [
            ('keyed-null', roots[0], None, 'pk_persisted_null', '/keyed-null', b'\x00\xff', 1.25),
            ('keyed-value', roots[1], 'persisted-repo', 'pk_persisted_value', '/keyed-value', None, 2.5),
            ('unkeyed-value', roots[2], 'retain-unkeyed-repo', None, '/unkeyed-value', b'\x01', None),
            ('unkeyed-null', roots[3], None, None, '/unkeyed-null', b'', 4.75),
        ])
        keyed_sql = ('SELECT id,name,repo_root,repo_id,project_key,progress_log_path,created_at,updated_at,'
                     'docs_json,extension_blob,extension_num,extension_generated '
                     'FROM scribe_projects WHERE id<=2 ORDER BY id')
        keyed_before = conn.execute(keyed_sql).fetchall()
        payload_sql = ('SELECT id,name,progress_log_path,created_at,updated_at,docs_json,extension_blob,'
                       'typeof(extension_blob),extension_num,typeof(extension_num),extension_generated '
                       'FROM scribe_projects ORDER BY id')
        payload_before = conn.execute(payload_sql).fetchall()
        extensions_before = conn.execute("SELECT type,name,sql FROM sqlite_schema WHERE name LIKE 'mixed_extension_%' ORDER BY name").fetchall()

    async def journey():
        storage = SQLiteStorage(path)
        try:
            await storage.setup()
            with storage._connect() as conn:
                keyed_after = [tuple(row) for row in conn.execute(keyed_sql)]
                assert keyed_after == keyed_before, 'backfill rewrote a persisted keyed identity, including nullable repo_id/root/key'
                assert [tuple(row) for row in conn.execute(payload_sql)] == payload_before
                assert [tuple(row) for row in conn.execute("SELECT type,name,sql FROM sqlite_schema WHERE name LIKE 'mixed_extension_%' ORDER BY name")] == extensions_before
                assert [row[0] for row in conn.execute('SELECT parent_id FROM mixed_extension_updates ORDER BY rowid')] == [3, 4]
                for index, row in enumerate(conn.execute('SELECT repo_root,repo_id,project_key FROM scribe_projects WHERE id>2 ORDER BY id'), start=2):
                    root = normalize_repo_root(roots[index])
                    expected_repo_id = 'retain-unkeyed-repo' if index == 2 else compute_repo_id(root)
                    assert tuple(row) == (root, expected_repo_id, compute_project_key(repo_root=root, project_name=('unkeyed-value' if index == 2 else 'unkeyed-null')))
                assert conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1
                assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
                assert sqlite_schema._identity_upgrade_tables(conn) == []
                assert conn.execute("SELECT count(*) FROM scribe_migrations WHERE name='sqlite_project_identity_canonical'").fetchone()[0] == 1
        finally:
            await storage.close()
        expected = _sqlite_identity_snapshot(path)
        for _ in range(2):
            reopened = SQLiteStorage(path)
            try:
                await reopened.setup()
                assert _sqlite_identity_snapshot(path) == expected
            finally:
                await reopened.close()
    asyncio.run(journey())


# --- SQLite binding rule: the supplied project key decides ---------------------
# Same rule and order of cases as PostgreSQL migration 008. The SQLite table
# CHECK runs before the trigger, so every write here carries a state and reason
# the CHECK accepts; the trigger then replaces them.

_B_HOME = "/fixture/repo"
_B_AWAY = "/fixture/away"
_B_COLUMNS = (
    "session_id, project_name, project_key, binding_generation, "
    "binding_state, binding_state_reason, updated_at"
)
_B_PROJECTS = (
    ("same", _B_HOME, "pk-same-home"),
    ("same", _B_AWAY, "pk-same-away"),
    ("away", _B_AWAY, "pk-away"),
    ("home", _B_HOME, "pk-home"),
)


def _binding_setup(path: Path) -> None:
    async def body() -> None:
        storage = SQLiteStorage(path)
        try:
            await storage.setup()
        finally:
            await storage.close()

    asyncio.run(body())


def _binding_connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _binding_db(tmp_path: Path, *sessions: str) -> tuple[Path, sqlite3.Connection]:
    path = tmp_path / "binding.db"
    _binding_setup(path)
    conn = _binding_connect(path)
    for name, root, key in _B_PROJECTS:
        conn.execute(
            "INSERT INTO scribe_projects (name, repo_root, project_key, progress_log_path) "
            "VALUES (?, ?, ?, '/fixture/log.md')",
            (name, root, key),
        )
    _binding_sessions(conn, *sessions)
    return path, conn


def _binding_sessions(conn: sqlite3.Connection, *sessions: str) -> None:
    conn.executemany(
        "INSERT INTO scribe_sessions (session_id, repo_root) VALUES (?, ?)",
        [(session, _B_HOME) for session in sessions],
    )


def _binding_row(conn: sqlite3.Connection, session: str) -> tuple:
    return tuple(conn.execute(
        f"SELECT {_B_COLUMNS} FROM session_projects WHERE session_id = ?", (session,)
    ).fetchone())


def _outcome_of(conn: sqlite3.Connection, session: str) -> tuple:
    """(name, key, state, reason, generation)."""
    row = _binding_row(conn, session)
    return (row[1], row[2], row[4], row[5], row[3])


def _bind_row(conn: sqlite3.Connection, session: str, name, key=None) -> tuple:
    state, reason = ("resolved", None) if key is not None else ("unresolved", "written")
    conn.execute(
        "INSERT INTO session_projects (session_id, project_name, project_key, "
        "binding_state, binding_state_reason) VALUES (?, ?, ?, ?, ?)",
        (session, name, key, state, reason),
    )
    return _outcome_of(conn, session)


def _write_row(conn: sqlite3.Connection, session: str, **changes) -> tuple:
    """Update only the named columns, plus whatever state the CHECK requires."""
    if "project_key" in changes:
        key = changes["project_key"]
    else:
        key = _binding_row(conn, session)[2]
    changes.setdefault("binding_state", "resolved" if key is not None else "unresolved")
    changes.setdefault("binding_state_reason", None if key is not None else "written")
    assignments = ", ".join(f"{column} = ?" for column in changes)
    conn.execute(
        f"UPDATE session_projects SET {assignments} WHERE session_id = ?",
        (*changes.values(), session),
    )
    return _outcome_of(conn, session)


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_sqlite_binding_supplied_key_must_match_one_project_and_its_name(tmp_path: Path) -> None:
    cases = {
        # session id: (name, supplied key, stored key, reason)
        "s-away": ("same", "pk-same-away", "pk-same-away", None),
        "s-home": ("same", "pk-same-home", "pk-same-home", None),
        "s-wrong-name": ("same", "pk-away", None, "project_key_mismatch"),
        "s-unknown": ("same", "pk-nowhere", None, "project_key_mismatch"),
        "s-padded": ("away", " pk-away ", None, "project_key_mismatch"),
        "s-other-case": ("SAME", "pk-same-home", None, "project_key_mismatch"),
        "s-padded-name": (" same ", "pk-same-home", None, "project_key_mismatch"),
        "s-unnamed": (None, "pk-away", None, "project_name_absent"),
        # Name only: the session root alone, never another root.
        "s-name": ("same", None, "pk-same-home", None),
        "s-name-away": ("away", None, None, "project_identity_zero_matches"),
        "s-name-twice": ("twice", None, None, "project_identity_ambiguous"),
        "s-name-unkeyed": ("unkeyed", None, None, "project_key_missing"),
        "s-name-blank-key": ("blankkey", None, None, "project_key_missing"),
    }
    _, conn = _binding_db(tmp_path, *cases, "s-blank")
    conn.executemany(
        "INSERT INTO scribe_projects (name, repo_root, project_key, progress_log_path) "
        "VALUES (?, ?, ?, '/fixture/log.md')",
        [
            ("twice", _B_HOME, "pk-twice-a"),
            ("twice", _B_HOME, "pk-twice-b"),
            ("unkeyed", _B_HOME, None),
            ("blankkey", _B_HOME, "  "),
        ],
    )
    for session, (name, supplied, stored, reason) in cases.items():
        state = "resolved" if stored else "unresolved"
        assert _bind_row(conn, session, name, supplied) == (name, stored, state, reason, 1), session

    # PostgreSQL stores a blank key as project_key_missing; the SQLite table
    # CHECK refuses it before any trigger runs.
    for blank in ("", "   "):
        with pytest.raises(sqlite3.IntegrityError):
            _bind_row(conn, "s-blank", "same", blank)

    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute("DROP TRIGGER trg_session_projects_requires_session_insert")
    assert _bind_row(conn, "s-gone", "away", "pk-away") == (
        "away", None, "unresolved", "session_missing", 1
    )


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_sqlite_binding_generation_follows_binding_changes_only(tmp_path: Path) -> None:
    _, conn = _binding_db(tmp_path, "s-life", "s-key", "s-rename", "s-names", "s-reason")
    assert _bind_row(conn, "s-life", "away", "pk-away") == ("away", "pk-away", "resolved", None, 1)

    touched = _write_row(conn, "s-life", updated_at="2030-01-01", binding_generation=900)
    assert touched == ("away", "pk-away", "resolved", None, 1)

    changed = _write_row(conn, "s-life", project_name="home", project_key="pk-home")
    assert changed == ("home", "pk-home", "resolved", None, 2)

    # A changed name with the old key still in the row is a name write.
    by_name = _write_row(conn, "s-life", project_name="away")
    assert by_name == ("away", None, "unresolved", "project_identity_zero_matches", 3)

    cleared = _write_row(conn, "s-life", project_name=None, project_key="pk-away")
    assert cleared == (None, None, "unresolved", "project_name_absent", 4)
    assert _write_row(conn, "s-life", project_name=None) == cleared

    rebound = _write_row(conn, "s-life", project_name="away", project_key="pk-away")
    assert rebound == ("away", "pk-away", "resolved", None, 5)

    # Only the key changes: two projects share the name.
    _bind_row(conn, "s-key", "same", "pk-same-home")
    for key, generation in (("pk-same-away", 2), ("pk-same-away", 2), ("pk-same-home", 3)):
        assert _write_row(conn, "s-key", project_key=key) == ("same", key, "resolved", None, generation)

    # A new name with the key taken off in one write is a name write.
    _bind_row(conn, "s-rename", "away", "pk-away")
    renamed = _write_row(conn, "s-rename", project_name="home", project_key=None)
    assert renamed == ("home", "pk-home", "resolved", None, 2)

    # Only the name changes: both names are unresolved for the same reason.
    _bind_row(conn, "s-names", "ghost-a")
    for _ in range(2):
        other = _write_row(conn, "s-names", project_name="ghost-b")
        assert other == ("ghost-b", None, "unresolved", "project_identity_zero_matches", 2)

    # Only the reason changes: the same name, now with an unknown key.
    assert _bind_row(conn, "s-reason", "ghost") == (
        "ghost", None, "unresolved", "project_identity_zero_matches", 1
    )
    for _ in range(2):
        keyed = _write_row(conn, "s-reason", project_key="pk-nowhere")
        assert keyed == ("ghost", None, "unresolved", "project_key_mismatch", 2)


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"updated_at": "2030-01-01"}, "project_key_mismatch"),
        ({"project_key": None}, "project_key_missing"),
    ],
)
def test_sqlite_binding_update_that_loses_the_target_does_not_repoint(
    tmp_path: Path, changes: dict, reason: str
) -> None:
    """The classifier alone, without the delete cleanup."""
    _, conn = _binding_db(tmp_path, "s-target", "s-sibling")
    _bind_row(conn, "s-target", "same", "pk-same-away")
    _bind_row(conn, "s-sibling", "same", "pk-same-home")
    sibling = _binding_row(conn, "s-sibling")
    conn.execute("DROP TRIGGER trg_scribe_projects_cleanup_delete")
    conn.execute("DELETE FROM scribe_projects WHERE project_key = 'pk-same-away'")

    assert _write_row(conn, "s-target", **changes) == ("same", None, "unresolved", reason, 2)
    assert _binding_row(conn, "s-sibling") == sibling


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.parametrize("recursive", ["OFF", "ON"])
def test_sqlite_binding_delete_cleanup_never_repoints(tmp_path: Path, recursive: str) -> None:
    path, conn = _binding_db(tmp_path, "s-target", "s-sibling", "s-alone")
    _bind_row(conn, "s-target", "same", "pk-same-away")
    _bind_row(conn, "s-sibling", "same", "pk-same-home")
    _bind_row(conn, "s-alone", "away", "pk-away")
    sibling = _binding_row(conn, "s-sibling")
    conn.execute(f"PRAGMA recursive_triggers={recursive}")

    conn.execute("DELETE FROM scribe_projects WHERE project_key = 'pk-same-away'")
    assert _outcome_of(conn, "s-target") == (
        "same", None, "unresolved", "project_key_missing", 2
    )
    assert _binding_row(conn, "s-sibling") == sibling

    conn.execute("DELETE FROM scribe_projects WHERE project_key = 'pk-away'")
    assert _outcome_of(conn, "s-alone") == (
        None, None, "unresolved", "project_name_absent", 2
    )

    # A removed key survives a read and two restarts.
    removed = [_binding_row(conn, session) for session in ("s-target", "s-alone")]
    conn.close()
    for _ in range(2):
        _binding_setup(path)
    conn = _binding_connect(path)
    assert [_binding_row(conn, session) for session in ("s-target", "s-alone")] == removed


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_sqlite_binding_reopen_keeps_a_cross_root_binding(tmp_path: Path) -> None:
    """A same-named project in the session root must not take the binding over."""
    path, conn = _binding_db(tmp_path, "s-cross")
    assert _bind_row(conn, "s-cross", "same", "pk-same-away") == (
        "same", "pk-same-away", "resolved", None, 1
    )
    before = _binding_row(conn, "s-cross")
    conn.close()
    _binding_setup(path)
    assert _binding_row(_binding_connect(path), "s-cross") == before


def _store_rows(conn: sqlite3.Connection, rows: dict) -> None:
    """Store (name, key, generation, state, reason) as given, unclassified."""
    triggers = conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' "
        "AND name LIKE 'trg_session_projects_classify%'"
    ).fetchall()
    for name, _ in triggers:
        conn.execute(f"DROP TRIGGER {name}")
    conn.execute("PRAGMA ignore_check_constraints=ON")
    for session, values in rows.items():
        conn.execute(
            "INSERT INTO session_projects (session_id, project_name, project_key, "
            "binding_generation, binding_state, binding_state_reason, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, '2020-01-01')",
            (session, *values),
        )
    conn.execute("PRAGMA ignore_check_constraints=OFF")
    for _, sql in triggers:
        conn.execute(sql)


def _guard_rows(conn: sqlite3.Connection) -> list:
    return conn.execute("SELECT session_id FROM scribe_binding_classification_guard").fetchall()


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_sqlite_binding_startup_sweep_repairs_without_reattaching(tmp_path: Path) -> None:
    rows = {
        # session: stored (name, key, generation, state, reason) -> expected after start
        "s-never": (("same", None, 1, "unresolved", None),
                    ("same", "pk-same-home", "resolved", None, 1)),
        "s-never-unnamed": ((None, None, 1, "unresolved", None),
                            (None, None, "unresolved", "project_name_absent", 1)),
        "s-reasoned": (("same", None, 4, "unresolved", "project_key_missing"),
                       ("same", None, "unresolved", "project_key_missing", 4)),
        "s-resolved-keyless": (("same", None, 4, "resolved", None),
                               ("same", None, "unresolved", "project_key_missing", 5)),
        "s-bad-state": (("same", None, 4, "bogus", "project_key_mismatch"),
                        ("same", None, "unresolved", "project_key_mismatch", 5)),
        "s-bad-generation": (("same", None, 0, "unresolved", "project_key_missing"),
                             ("same", None, "unresolved", "project_key_missing", 1)),
        "s-forged": (("same", "pk-nowhere", 3, "resolved", None),
                     ("same", None, "unresolved", "project_key_mismatch", 4)),
        "s-wrong-name": (("same", "pk-away", 3, "resolved", None),
                         ("same", None, "unresolved", "project_key_mismatch", 4)),
        "s-forged-bad-generation": (("same", "pk-nowhere", 0, "resolved", None),
                                    ("same", None, "unresolved", "project_key_mismatch", 2)),
        "s-blank": (("same", "  ", 3, "resolved", None),
                    ("same", None, "unresolved", "project_key_missing", 4)),
        "s-nameless-key": ((None, "pk-away", 3, "resolved", None),
                           (None, None, "unresolved", "project_name_absent", 4)),
        "s-valid-cross": (("same", "pk-same-away", 6, "resolved", None),
                          ("same", "pk-same-away", "resolved", None, 6)),
        "s-valid-bad-generation": (("same", "pk-same-away", 0, "resolved", None),
                                   ("same", "pk-same-away", "resolved", None, 1)),
        # A key that was never classified decides; a reason forbids it.
        "s-unclassified-key": (("same", "pk-same-away", 1, "unresolved", None),
                               ("same", "pk-same-away", "resolved", None, 2)),
        "s-reasoned-key": (("same", "pk-same-away", 3, "unresolved", "project_key_missing"),
                           ("same", None, "unresolved", "project_key_missing", 4)),
    }
    path, conn = _binding_db(tmp_path, *rows)
    _store_rows(conn, {session: stored for session, (stored, _) in rows.items()})
    valid = _binding_row(conn, "s-valid-cross")
    reasoned = _binding_row(conn, "s-reasoned")
    conn.close()

    _binding_setup(path)
    conn = _binding_connect(path)
    for session, (_, expected) in rows.items():
        assert _outcome_of(conn, session) == expected, session
    assert _binding_row(conn, "s-valid-cross") == valid
    assert _binding_row(conn, "s-reasoned") == reasoned
    first = [_binding_row(conn, session) for session in rows]
    conn.close()

    _binding_setup(path)
    assert [_binding_row(_binding_connect(path), session) for session in rows] == first


def _triggers_533ffa82() -> dict:
    """The classify and cleanup triggers exactly as commit 533ffa82 created them."""

    def classification(supplied: str) -> tuple[str, str, str]:
        session_exists = (
            "EXISTS (SELECT 1 FROM scribe_sessions AS ss "
            "WHERE ss.session_id = NEW.session_id)"
        )
        rows = (
            "FROM scribe_projects AS p JOIN scribe_sessions AS ss ON ss.session_id = "
            "NEW.session_id WHERE p.repo_root = ss.repo_root AND p.name = NEW.project_name"
        )
        usable = " AND NULLIF(trim(p.project_key), '') IS NOT NULL"
        matches = f"(SELECT COUNT(*) {rows})"
        usable_count = f"(SELECT COUNT(*) {rows}{usable})"
        canonical = f"(SELECT p.project_key {rows}{usable} LIMIT 1)"
        resolvable = (
            f"NEW.project_name IS NOT NULL AND {session_exists} "
            f"AND {matches} = 1 AND {usable_count} = 1 "
            f"AND (({supplied}) IS NULL OR ({supplied}) = {canonical})"
        )
        reason = (
            "CASE WHEN NEW.project_name IS NULL THEN 'project_name_absent' "
            f"WHEN NOT {session_exists} THEN 'session_missing' "
            f"WHEN {matches} = 0 THEN 'project_identity_zero_matches' "
            f"WHEN {matches} > 1 THEN 'project_identity_ambiguous' "
            f"WHEN {usable_count} <> 1 THEN 'project_key_missing' "
            f"WHEN ({supplied}) IS NOT NULL AND ({supplied}) <> {canonical} "
            "THEN 'project_key_mismatch' ELSE NULL END"
        )
        return (
            f"CASE WHEN {resolvable} THEN {canonical} ELSE NULL END",
            f"CASE WHEN {resolvable} THEN 'resolved' ELSE 'unresolved' END",
            reason,
        )

    insert_key, insert_state, insert_reason = classification(
        "NULLIF(trim(NEW.project_key), '')"
    )
    update_key, update_state, update_reason = classification(
        "CASE WHEN NEW.project_name IS NOT OLD.project_name "
        "AND NEW.project_key IS OLD.project_key "
        "THEN NULL ELSE NULLIF(trim(NEW.project_key), '') END"
    )
    generation = (
        "CASE WHEN OLD.binding_state IS NOT NULL AND NOT ("
        "OLD.project_key IS NULL AND OLD.binding_generation = 1 "
        "AND OLD.binding_state = 'unresolved' AND OLD.binding_state_reason IS NULL"
        ") AND (NEW.session_id IS NOT OLD.session_id OR "
        "NEW.project_name IS NOT OLD.project_name OR "
        f"({update_key}) IS NOT OLD.project_key OR "
        f"({update_state}) IS NOT OLD.binding_state OR "
        f"({update_reason}) IS NOT OLD.binding_state_reason"
        ") THEN CASE WHEN OLD.binding_generation IS NULL OR OLD.binding_generation < 1 "
        "THEN 2 ELSE OLD.binding_generation + 1 END "
        "ELSE CASE WHEN OLD.binding_generation IS NULL OR OLD.binding_generation < 1 "
        "THEN 1 ELSE OLD.binding_generation END END"
    )
    return {
        "trg_session_projects_classify_insert": f"""
    CREATE TRIGGER trg_session_projects_classify_insert
    AFTER INSERT ON session_projects
    FOR EACH ROW
    BEGIN
        INSERT OR REPLACE INTO scribe_binding_classification_guard (session_id)
        VALUES (NEW.session_id);
        UPDATE session_projects
        SET project_key = {insert_key},
            binding_generation = 1,
            binding_state = {insert_state},
            binding_state_reason = {insert_reason}
        WHERE session_id = NEW.session_id;
        DELETE FROM scribe_binding_classification_guard
        WHERE session_id = NEW.session_id;
    END;
    """,
        "trg_session_projects_classify_update": f"""
    CREATE TRIGGER trg_session_projects_classify_update
    AFTER UPDATE ON session_projects
    FOR EACH ROW
    WHEN NOT EXISTS (
        SELECT 1 FROM scribe_binding_classification_guard AS guard
        WHERE guard.session_id = NEW.session_id
    )
    BEGIN
        INSERT OR REPLACE INTO scribe_binding_classification_guard (session_id)
        VALUES (NEW.session_id);
        UPDATE session_projects
        SET project_key = {update_key},
            binding_generation = {generation},
            binding_state = {update_state},
            binding_state_reason = {update_reason}
        WHERE session_id = NEW.session_id;
        DELETE FROM scribe_binding_classification_guard
        WHERE session_id = NEW.session_id;
    END;
    """,
        "trg_scribe_projects_cleanup_delete": """
    CREATE TRIGGER trg_scribe_projects_cleanup_delete
    AFTER DELETE ON scribe_projects FOR EACH ROW
    BEGIN
        UPDATE session_projects
        SET project_name = CASE WHEN EXISTS (SELECT 1 FROM scribe_projects WHERE name=OLD.name)
                THEN project_name ELSE NULL END,
            project_key=NULL, binding_state='unresolved',
            binding_state_reason=CASE WHEN EXISTS (SELECT 1 FROM scribe_projects WHERE name=OLD.name)
                THEN 'project_identity_zero_matches' ELSE 'project_name_absent' END
        WHERE project_name=OLD.name AND (project_key=OLD.project_key OR (
            project_key IS NULL AND binding_state='unresolved'
            AND NOT EXISTS (SELECT 1 FROM scribe_projects WHERE name=OLD.name)));
        UPDATE agent_projects
        SET project_name=NULL, version=version+1, updated_at=CURRENT_TIMESTAMP
        WHERE project_name=OLD.name AND (
            NOT EXISTS (SELECT 1 FROM scribe_projects WHERE name=OLD.name)
            OR EXISTS (SELECT 1 FROM scribe_sessions AS ss
                WHERE ss.session_id=agent_projects.session_id AND ss.repo_root=OLD.repo_root));
        DELETE FROM agent_recent_projects WHERE project_name=OLD.name
            AND NOT EXISTS (SELECT 1 FROM scribe_projects WHERE name=OLD.name);
    END;
    """,
    }


def _install_533ffa82_triggers(conn: sqlite3.Connection) -> None:
    for name, statement in _triggers_533ffa82().items():
        conn.execute(f"DROP TRIGGER {name}")
        conn.execute(statement)


def _trigger_sql(conn: sqlite3.Connection) -> dict:
    return dict(conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'trigger'").fetchall())


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_sqlite_binding_first_start_after_upgrade_follows_the_new_rule(tmp_path: Path) -> None:
    path, conn = _binding_db(tmp_path, "s-cross", "s-forged")
    conn.execute("ALTER TABLE session_projects ADD COLUMN extension_note TEXT")
    _bind_row(conn, "s-cross", "same", "pk-same-away")
    _bind_row(conn, "s-forged", "same", "pk-same-home")
    conn.execute("UPDATE session_projects SET extension_note = 'kept' WHERE session_id = 's-cross'")
    current = _trigger_sql(conn)
    _install_533ffa82_triggers(conn)
    # A keyed row the old rule would attach to the session root by name.
    conn.execute("DROP TRIGGER trg_session_projects_classify_update")
    conn.execute("UPDATE session_projects SET project_key = 'pk-nowhere' WHERE session_id = 's-forged'")
    conn.execute(_triggers_533ffa82()["trg_session_projects_classify_update"])
    cross = _binding_row(conn, "s-cross")
    conn.close()

    _binding_setup(path)
    conn = _binding_connect(path)
    assert _binding_row(conn, "s-cross") == cross
    assert _outcome_of(conn, "s-forged") == (
        "same", None, "unresolved", "project_key_mismatch", 2
    )
    assert _trigger_sql(conn) == current
    # Current triggers need no table rebuild, so an added column survives.
    assert conn.execute(
        "SELECT extension_note FROM session_projects WHERE session_id = 's-cross'"
    ).fetchone()[0] == "kept"


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_sqlite_binding_key_backfill_with_older_cleanup_trigger_starts(tmp_path: Path) -> None:
    """A project row without a key re-runs the identity upgrade on such a database."""
    path, conn = _binding_db(tmp_path, "s-cross")
    _bind_row(conn, "s-cross", "same", "pk-same-away")
    current = _trigger_sql(conn)
    _install_533ffa82_triggers(conn)
    conn.execute(
        "INSERT INTO scribe_projects (name, repo_root, progress_log_path) "
        "VALUES ('late', '/fixture/late', '/fixture/late.md')"
    )
    cross = _binding_row(conn, "s-cross")
    conn.close()

    _binding_setup(path)
    conn = _binding_connect(path)
    assert _binding_row(conn, "s-cross") == cross
    assert _trigger_sql(conn) == current


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_sqlite_identity_upgrade_accepts_a_cross_root_keyed_binding(
    tmp_path: Path, test_agent: str
) -> None:
    path = tmp_path / "cross.db"
    roots = _sqlite_identity_legacy(path, test_agent)
    with sqlite3.connect(path) as conn:
        conn.execute(
            "UPDATE scribe_sessions SET repo_root = ? WHERE session_id = 's-1'", (roots["repo-b"],)
        )
        before = conn.execute("SELECT * FROM session_projects WHERE session_id = 's-1'").fetchone()
    for _ in range(2):
        _binding_setup(path)
        with sqlite3.connect(path) as conn:
            assert sqlite_schema._identity_upgrade_tables(conn) == []
            assert conn.execute(
                "SELECT * FROM session_projects WHERE session_id = 's-1'"
            ).fetchone() == before


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_sqlite_identity_upgrade_refuses_a_key_that_names_no_project(
    tmp_path: Path, test_agent: str
) -> None:
    path = tmp_path / "unknown-key.db"
    _sqlite_identity_legacy(path, test_agent)
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE session_projects SET project_key = 'pk-nowhere' WHERE session_id = 's-1'")
    before = _sqlite_identity_snapshot(path)
    with pytest.raises(RuntimeError, match="Inconsistent canonical session project key"):
        _binding_setup(path)
    assert _sqlite_identity_snapshot(path) == before


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_sqlite_binding_startup_repair_retries_a_locked_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another process holding the write lock delays the repair, not the start."""
    path = tmp_path / "locked.db"
    _binding_setup(path)
    storage = SQLiteStorage(path)
    # The repair runs in a worker thread, which is where the lock is released.
    other = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    released = []

    def release(_seconds: float) -> None:
        released.append(True)
        other.execute("COMMIT")

    other.execute("BEGIN IMMEDIATE")
    monkeypatch.setattr(sqlite_internals.time, "sleep", release)
    try:
        asyncio.run(
            sqlite_schema._execute_rebuild(
                storage._execute_many, ["CREATE TABLE retry_probe (x INTEGER)"]
            )
        )
    finally:
        asyncio.run(storage.close())
    assert released == [True]
    assert other.execute("SELECT 1 FROM sqlite_master WHERE name = 'retry_probe'").fetchone()


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_sqlite_binding_startup_sweep_releases_the_guard(tmp_path: Path) -> None:
    path, conn = _binding_db(tmp_path, "s-repaired")
    _store_rows(conn, {"s-repaired": ("same", None, 4, "resolved", None)})
    conn.close()
    _binding_setup(path)
    conn = _binding_connect(path)
    assert _guard_rows(conn) == []
    assert _write_row(conn, "s-repaired", project_key="pk-same-away") == (
        "same", "pk-same-away", "resolved", None, 6
    )
    assert _write_row(conn, "s-repaired", project_name="ghost") == (
        "ghost", None, "unresolved", "project_identity_zero_matches", 7
    )


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_sqlite_binding_failed_startup_sweep_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Including the older triggers that this start had to replace."""
    path, conn = _binding_db(tmp_path, "s-keyless", "s-forged")
    _install_533ffa82_triggers(conn)
    _store_rows(conn, {
        "s-keyless": ("same", None, 4, "resolved", None),
        "s-forged": ("same", "pk-nowhere", 3, "resolved", None),
    })
    before = [_binding_row(conn, "s-keyless"), _binding_row(conn, "s-forged")]
    triggers = _trigger_sql(conn)
    conn.close()
    monkeypatch.setattr(
        sqlite_schema,
        "_BINDING_REPAIR_STATEMENTS",
        (*sqlite_schema._BINDING_REPAIR_STATEMENTS, "SELECT * FROM forced_sweep_failure"),
    )
    with pytest.raises(sqlite3.OperationalError, match="forced_sweep_failure"):
        _binding_setup(path)
    conn = _binding_connect(path)
    assert [_binding_row(conn, "s-keyless"), _binding_row(conn, "s-forged")] == before
    assert _trigger_sql(conn) == triggers
    assert _guard_rows(conn) == []


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_sqlite_binding_second_start_updates_no_binding_row(tmp_path: Path) -> None:
    path, conn = _binding_db(tmp_path, "s-keyless", "s-forged", "s-valid", "s-never")
    _store_rows(conn, {
        "s-keyless": ("same", None, 4, "resolved", None),
        "s-forged": ("same", "pk-nowhere", 3, "resolved", None),
        "s-valid": ("same", "pk-same-away", 6, "resolved", None),
        "s-never": ("same", None, 1, "unresolved", None),
    })
    conn.close()
    _binding_setup(path)
    conn = _binding_connect(path)
    conn.execute("CREATE TABLE binding_updates (session_id TEXT)")
    conn.execute(
        "CREATE TRIGGER binding_update_log AFTER UPDATE ON session_projects "
        "BEGIN INSERT INTO binding_updates VALUES (NEW.session_id); END"
    )
    conn.close()
    _binding_setup(path)
    conn = _binding_connect(path)
    assert conn.execute("SELECT session_id FROM binding_updates").fetchall() == []
    # A rebuild of session_projects would drop the log and observe nothing.
    assert conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'trigger' AND name = 'binding_update_log'"
    ).fetchone()[0] == 1


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_sqlite_binding_malformed_row_without_a_name_ends_name_absent(tmp_path: Path) -> None:
    path, conn = _binding_db(tmp_path, "s-nameless")
    _store_rows(conn, {"s-nameless": (None, None, 4, "bogus", "written")})
    conn.close()
    _binding_setup(path)
    assert _outcome_of(_binding_connect(path), "s-nameless") == (
        None, None, "unresolved", "project_name_absent", 5
    )


# ---------------------------------------------------------------------------
# Several processes starting on one SQLite file that does not exist yet
# ---------------------------------------------------------------------------

import logging  # noqa: E402
import os  # noqa: E402
import re  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402
import time  # noqa: E402
from types import SimpleNamespace  # noqa: E402

import scribe_mcp  # noqa: E402
from scribe_mcp.shared import project_registry  # noqa: E402
from scribe_mcp.shared.project_registry import ProjectRegistry  # noqa: E402
from scribe_mcp.storage.sqlite import compat_migrations  # noqa: E402
from scribe_mcp.storage.sqlite import internals as sqlite_internals  # noqa: E402
from scribe_mcp.storage.sqlite import migrations as sqlite_migrations  # noqa: E402
from scribe_mcp.storage.sqlite import projects as sqlite_projects  # noqa: E402
from scribe_mcp.storage.sqlite import telemetry_support  # noqa: E402
from scribe_mcp.storage.sqlite.internals import SQLiteInternals  # noqa: E402

_ADD_COLUMN = re.compile(r"\s*ALTER TABLE (\w+) ADD COLUMN (\w+)\b")

# Every process waits before each ADD COLUMN until all of them are about to run
# it, so each one has already seen the column missing. A process that fails, or
# a wait that times out, switches the waiting off for everybody.
_GATED_STARTER = r"""
import asyncio, glob, os, re, sqlite3, sys, time

database, gate, parties = sys.argv[1], sys.argv[2], int(sys.argv[3])
abort = os.path.join(gate, "abort")
add_column = re.compile(r"\s*ALTER TABLE (\w+) ADD COLUMN (\w+)\b")

def meet(key):
    open(os.path.join(gate, f"{key}.{os.getpid()}"), "w").close()
    deadline = time.monotonic() + 30
    while not os.path.exists(abort) and len(glob.glob(os.path.join(gate, f"{key}.*"))) < parties:
        if time.monotonic() > deadline:
            open(abort, "w").close()
        time.sleep(0.002)

def gate_add_column(sql):
    match = add_column.match(sql)
    if match:
        meet("-".join(match.groups()))

class GatedCursor(sqlite3.Cursor):
    def execute(self, sql, *args):
        gate_add_column(sql)
        return super().execute(sql, *args)

class GatedConnection(sqlite3.Connection):
    def cursor(self, factory=GatedCursor):
        return super().cursor(factory)

    def execute(self, sql, *args):
        gate_add_column(sql)
        return super().execute(sql, *args)

real_connect = sqlite3.connect
sqlite3.connect = lambda *a, **k: real_connect(*a, **{**k, "factory": GatedConnection})

from scribe_mcp.shared.project_registry import ProjectRegistry
from scribe_mcp.storage.sqlite import SQLiteStorage

async def main():
    ProjectRegistry(database)
    storage = SQLiteStorage(database)
    try:
        await storage.setup()
    finally:
        await storage.close()

print("ready", flush=True)
while not os.path.exists(os.path.join(gate, "go")):
    time.sleep(0.002)
try:
    asyncio.run(main())
except BaseException as exc:
    open(abort, "w").close()
    print(f"failed: {type(exc).__name__}: {exc}", flush=True)
else:
    print("started", flush=True)
"""


def _schema_snapshot(path: Path) -> tuple[object, ...]:
    conn = sqlite3.connect(path)
    try:
        objects = sorted(
            tuple(row)
            for row in conn.execute(
                "SELECT type, name, tbl_name, COALESCE(sql, '') FROM sqlite_master"
            )
        )
        columns = {
            name: [tuple(row) for row in conn.execute(f"PRAGMA table_xinfo('{name}')")]
            for kind, name, *_ in objects
            if kind == "table"
        }
        completed = sorted(row[0] for row in conn.execute("SELECT name FROM scribe_migrations"))
    finally:
        conn.close()
    return objects, columns, completed


def _set_up_once(path: Path) -> None:
    async def _run() -> None:
        storage = SQLiteStorage(path)
        try:
            await storage.setup()
        finally:
            await storage.close()

    asyncio.run(_run())


def _intercept_add_column(monkeypatch: pytest.MonkeyPatch, before_add) -> None:
    """Call ``before_add(statement, table, column)`` ahead of every ADD COLUMN."""
    real_connect = sqlite3.connect

    def _hook(sql: str) -> None:
        match = _ADD_COLUMN.match(sql)
        if match:
            before_add(sql, *match.groups())

    class _Cursor(sqlite3.Cursor):
        def execute(self, sql, *args):
            _hook(sql)
            return super().execute(sql, *args)

    class _Connection(sqlite3.Connection):
        def cursor(self, factory=_Cursor):
            return super().cursor(factory)

        def execute(self, sql, *args):
            _hook(sql)
            return super().execute(sql, *args)

    monkeypatch.setattr(
        sqlite3,
        "connect",
        lambda *a, **k: real_connect(*a, **{**k, "factory": _Connection}),
    )


def _add_from_another_connection(monkeypatch: pytest.MonkeyPatch, path: Path) -> list[str]:
    """Let a second connection win every column between the check and the add."""
    real_connect = sqlite3.connect
    won: list[str] = []

    def _win(statement: str, table: str, column: str) -> None:
        rival = real_connect(path, timeout=5)
        try:
            if column not in {row[1] for row in rival.execute(f"PRAGMA table_info({table})")}:
                rival.execute(statement)
                rival.commit()
                won.append(f"{table}.{column}")
        finally:
            rival.close()

    _intercept_add_column(monkeypatch, _win)
    return won


def _run_ensure_column(path: Path) -> None:
    sqlite_migrations.ensure_column_sync(
        lambda: sqlite3.connect(path), "example", "added", "TEXT NOT NULL DEFAULT 'x'"
    )


def _run_project_identity(path: Path) -> None:
    internals = SQLiteInternals(path)
    asyncio.run(
        sqlite_projects._ensure_project_identity_schema(
            execute_fn=internals.execute, fetchone_fn=internals.fetchone
        )
    )


def _run_docs_json(path: Path) -> None:
    compat_migrations.migrate_add_docs_json_column_sync(
        connect_fn=lambda: sqlite3.connect(path), logger=logging.getLogger(__name__)
    )


def _run_tool_call_metadata(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        telemetry_support.ensure_tool_call_metadata_columns(conn)
    finally:
        conn.close()


def _run_registry(path: Path) -> None:
    ProjectRegistry(path)


_REGISTRY_COLUMNS = [
    (name, "TEXT", 0, None)
    for name in (
        "description",
        "status",
        "last_entry_at",
        "last_access_at",
        "last_status_change",
        "tags",
        "meta",
    )
]


# site: (table before the columns exist, table, runner, columns it has to add)
_COLUMN_SITES = {
    "registry_projects": (
        "CREATE TABLE scribe_projects (id INTEGER PRIMARY KEY, name TEXT)",
        "scribe_projects",
        _run_registry,
        _REGISTRY_COLUMNS,
    ),
    "registry_dev_plans": (
        "CREATE TABLE scribe_projects (id INTEGER PRIMARY KEY, name TEXT, "
        + ", ".join(f"{column[0]} TEXT" for column in _REGISTRY_COLUMNS)
        + "); CREATE TABLE dev_plans (id INTEGER PRIMARY KEY, project_id INTEGER)",
        "dev_plans",
        _run_registry,
        [("plan_type", "TEXT", 0, None)],
    ),
    "ensure_column": (
        "CREATE TABLE example (id INTEGER PRIMARY KEY)",
        "example",
        _run_ensure_column,
        [("added", "TEXT", 1, "'x'")],
    ),
    "project_identity": (
        "CREATE TABLE scribe_projects (id INTEGER PRIMARY KEY, name TEXT NOT NULL, "
        "repo_root TEXT NOT NULL, progress_log_path TEXT NOT NULL)",
        "scribe_projects",
        _run_project_identity,
        [
            ("repo_id", "TEXT", 0, None),
            ("project_key", "TEXT", 0, None),
            ("bridge_id", "TEXT", 0, None),
            ("bridge_managed", "INTEGER", 1, "0"),
        ],
    ),
    "docs_json": (
        "CREATE TABLE scribe_projects (id INTEGER PRIMARY KEY)",
        "scribe_projects",
        _run_docs_json,
        [("docs_json", "TEXT", 0, None)],
    ),
    "tool_call_metadata": (
        "CREATE TABLE tool_calls (id INTEGER PRIMARY KEY)",
        "tool_calls",
        _run_tool_call_metadata,
        [
            ("duration_ms", "REAL", 0, None),
            ("status", "TEXT", 1, "'success'"),
            ("format_requested", "TEXT", 0, None),
            ("project_name", "TEXT", 0, None),
            ("agent_id", "TEXT", 0, None),
            ("error_message", "TEXT", 0, None),
            ("response_size_bytes", "INTEGER", 0, None),
            ("repo_root", "TEXT", 0, None),
            ("correlation_id", "TEXT", 0, None),
            ("measurement_scope", "TEXT", 0, None),
        ],
    ),
}


def _old_table(tmp_path: Path, site: str) -> Path:
    path = tmp_path / f"{site}.db"
    conn = sqlite3.connect(path)
    conn.executescript(_COLUMN_SITES[site][0])
    conn.commit()
    conn.close()
    return path


def _columns_after_id_and_base(path: Path, site: str) -> list[tuple[object, ...]]:
    _, table, _, expected = _COLUMN_SITES[site]
    conn = sqlite3.connect(path)
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    finally:
        conn.close()
    names = {column[0] for column in expected}
    return [(row[1], row[2], row[3], row[4]) for row in rows if row[1] in names]


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_sqlite_processes_starting_together_on_a_new_file_all_start(tmp_path: Path) -> None:
    parties = 3
    database = tmp_path / "shared.db"
    gate = tmp_path / "gate"
    gate.mkdir()
    source = Path(scribe_mcp.__file__).resolve().parents[1]
    env = dict(
        os.environ,
        PYTHONPATH=f"{source}{os.pathsep}{source.parent}",
        SCRIBE_SQLITE_BUSY_TIMEOUT_MS="10000",
        SCRIBE_REGISTRY_DB_TIMEOUT_SECONDS="10",
        SCRIBE_REGISTRY_DB_BUSY_TIMEOUT_MS="10000",
    )
    starters = [
        subprocess.Popen(
            [sys.executable, "-c", _GATED_STARTER, str(database), str(gate), str(parties)],
            cwd=tmp_path,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        for _ in range(parties)
    ]
    try:
        for starter in starters:
            assert starter.stdout.readline().strip() == "ready"
        (gate / "go").touch()
        outcomes = [starter.communicate(timeout=90)[0].strip() for starter in starters]
    finally:
        for starter in starters:
            if starter.poll() is None:
                starter.kill()
                starter.wait()

    assert outcomes == ["started"] * parties
    # The processes really did meet: one column per check-then-add step.
    assert len(list(gate.glob("scribe_projects-status.*"))) == parties
    assert len(list(gate.glob("scribe_projects-bridge_id.*"))) == parties

    single = tmp_path / "single.db"
    ProjectRegistry(single)
    _set_up_once(single)
    assert _schema_snapshot(database) == _schema_snapshot(single)


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_sqlite_setup_accepts_every_column_added_by_another_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    single = tmp_path / "single.db"
    _set_up_once(single)
    contended = tmp_path / "contended.db"
    won = _add_from_another_connection(monkeypatch, contended)

    _set_up_once(contended)

    assert {"scribe_projects.status", "scribe_projects.bridge_id"} <= set(won)
    assert _schema_snapshot(contended) == _schema_snapshot(single)


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.parametrize("site", sorted(_COLUMN_SITES))
def test_sqlite_column_step_accepts_a_column_added_between_check_and_add(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, site: str
) -> None:
    path = _old_table(tmp_path, site)
    _, table, run, expected = _COLUMN_SITES[site]
    won = _add_from_another_connection(monkeypatch, path)

    run(path)

    assert won == [f"{table}.{column[0]}" for column in expected]
    assert _columns_after_id_and_base(path, site) == expected


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.parametrize("message", ["disk I/O error", "duplicate column name: unrelated"])
@pytest.mark.parametrize("site", sorted(_COLUMN_SITES))
def test_sqlite_column_step_still_raises_other_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, site: str, message: str
) -> None:
    path = _old_table(tmp_path, site)

    def _fail(statement: str, table: str, column: str) -> None:
        raise sqlite3.OperationalError(message)

    _intercept_add_column(monkeypatch, _fail)

    with pytest.raises(sqlite3.OperationalError, match=message):
        _COLUMN_SITES[site][2](path)


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.parametrize("site", sorted(_COLUMN_SITES))
def test_sqlite_column_step_adds_what_is_missing_and_then_alters_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, site: str
) -> None:
    path = _old_table(tmp_path, site)
    _, _, run, expected = _COLUMN_SITES[site]
    run(path)
    assert _columns_after_id_and_base(path, site) == expected

    attempted: list[str] = []
    _intercept_add_column(monkeypatch, lambda statement, *_: attempted.append(statement))
    run(path)

    assert attempted == []


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_sqlite_ensure_column_still_raises_for_a_missing_table(tmp_path: Path) -> None:
    with pytest.raises(sqlite3.OperationalError, match="no such table: absent"):
        sqlite_migrations.ensure_column_sync(
            lambda: sqlite3.connect(tmp_path / "empty.db"), "absent", "added", "TEXT"
        )


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_sqlite_failed_column_add_is_not_recorded_as_a_completed_migration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    single = tmp_path / "single.db"
    _set_up_once(single)
    path = tmp_path / "failing.db"

    def _fail(statement: str, table: str, column: str) -> None:
        if (table, column) == ("scribe_projects", "tags"):
            raise sqlite3.OperationalError("disk I/O error")

    with monkeypatch.context() as patched:
        _intercept_add_column(patched, _fail)
        with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
            _set_up_once(path)

    conn = sqlite3.connect(path)
    completed = {row[0] for row in conn.execute("SELECT name FROM scribe_migrations")}
    conn.close()
    assert "projects_extended_columns_v1" not in completed

    _set_up_once(path)
    assert _schema_snapshot(path)[2] == _schema_snapshot(single)[2]
    assert "tags" in {column[1] for column in _schema_snapshot(path)[1]["scribe_projects"]}


# SQLite refuses the switch to WAL without running the busy handler while another
# connection holds the write lock, so busy_timeout alone does not cover it.


def _write_locked(path: Path, journal_mode: str) -> sqlite3.Connection:
    holder = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    holder.execute(f"PRAGMA journal_mode = {journal_mode}").fetchone()
    holder.execute("CREATE TABLE held (value)")
    holder.execute("BEGIN IMMEDIATE")
    return holder


def _watch_journal_switch(
    monkeypatch: pytest.MonkeyPatch, *, error: Exception | None = None, refused=None
) -> dict[str, int]:
    """Count the switch attempts and closes of every connection opened from now."""
    real_connect = sqlite3.connect
    seen = {"attempts": 0, "closed": 0}

    class _Connection(sqlite3.Connection):
        def execute(self, sql, *args):
            if not sql.startswith("PRAGMA journal_mode"):
                return super().execute(sql, *args)
            seen["attempts"] += 1
            if error is not None:
                raise error
            try:
                return super().execute(sql, *args)
            except sqlite3.OperationalError:
                if refused is not None:
                    refused()
                raise

        def close(self):
            seen["closed"] += 1
            super().close()

    monkeypatch.setattr(
        sqlite3,
        "connect",
        lambda *a, **k: real_connect(*a, **{**k, "factory": _Connection}),
    )
    return seen


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_sqlite_first_start_survives_a_refused_switch_to_wal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "switching.db"
    holder = _write_locked(path, "DELETE")
    refusals: list[bool] = []

    def _release() -> None:
        if not refusals:
            holder.execute("COMMIT")
        refusals.append(True)

    _watch_journal_switch(monkeypatch, refused=_release)
    try:
        _set_up_once(path)
    finally:
        holder.close()

    assert refusals == [True]


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_sqlite_switch_to_wal_gives_up_on_a_lock_that_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "held.db"
    holder = _write_locked(path, "DELETE")
    monkeypatch.setattr(sqlite_internals, "SQLITE_TIMEOUT_SECONDS", 0.3)
    monkeypatch.setattr(sqlite_internals, "SQLITE_BUSY_TIMEOUT_MS", 10)  # not the bound
    seen = _watch_journal_switch(monkeypatch)

    started = time.monotonic()
    try:
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            SQLiteInternals(path).connect()
    finally:
        elapsed = time.monotonic() - started
        holder.close()

    assert 0.3 <= elapsed < 5
    assert 1 < seen["attempts"] < 100
    assert seen["closed"] == 1  # the holder was opened before the count began


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_sqlite_switch_to_wal_raises_another_error_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _watch_journal_switch(monkeypatch, error=sqlite3.OperationalError("disk I/O error"))

    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        SQLiteInternals(tmp_path / "broken.db").connect()

    assert seen == {"attempts": 1, "closed": 1}


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_sqlite_connect_to_a_wal_file_does_not_wait_for_its_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "wal.db"
    holder = _write_locked(path, "WAL")
    seen = _watch_journal_switch(monkeypatch)
    sleeps: list[float] = []
    monkeypatch.setattr(sqlite_internals.time, "sleep", sleeps.append)

    try:
        SQLiteInternals(path).connect().close()
    finally:
        holder.close()

    assert seen["attempts"] == 1
    assert sleeps == []


# The project registry opens the same file, often before the storage does.


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_sqlite_registry_survives_a_refused_switch_to_wal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "registry.db"
    holder = _write_locked(path, "DELETE")
    refusals: list[bool] = []

    def _release() -> None:
        if not refusals:
            holder.execute("COMMIT")
        refusals.append(True)

    _watch_journal_switch(monkeypatch, refused=_release)
    try:
        ProjectRegistry(path)
    finally:
        holder.close()

    assert refusals == [True]


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_sqlite_registry_switch_to_wal_is_bounded_by_the_registry_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "held.db"
    holder = _write_locked(path, "DELETE")
    monkeypatch.setenv("SCRIBE_REGISTRY_DB_TIMEOUT_SECONDS", "0.3")
    monkeypatch.setenv("SCRIBE_REGISTRY_DB_BUSY_TIMEOUT_MS", "10")
    monkeypatch.setattr(sqlite_internals, "SQLITE_TIMEOUT_SECONDS", 30.0)  # not the bound
    seen = _watch_journal_switch(monkeypatch)

    started = time.monotonic()
    try:
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            ProjectRegistry(path)
    finally:
        elapsed = time.monotonic() - started
        holder.close()

    assert 0.3 <= elapsed < 5
    assert seen["closed"] == 1


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
def test_runtime_registry_that_cannot_be_opened_is_warned_about_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    attempts: list[bool] = []

    def _refuse() -> None:
        attempts.append(True)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(
        project_registry,
        "settings",
        SimpleNamespace(
            storage_backend="sqlite",
            mode="standalone",
            db_url="",
            remote_server_url="",
            public_release=False,
            release_profile="internal",
            project_root=tmp_path,  # no repository overrides to pick up
        ),
    )
    monkeypatch.setattr(project_registry, "ProjectRegistry", _refuse)
    monkeypatch.setattr(project_registry, "_RUNTIME_REGISTRY", None)

    with caplog.at_level(logging.WARNING, logger=project_registry.__name__):
        first = project_registry.get_runtime_project_registry()
        second = project_registry.get_runtime_project_registry()

    assert attempts == [True]  # the open itself failed, once, and not the setup
    assert first is second and first.available is False
    assert first.get_registry_advisory_context()["reason_code"] == "runtime_registry_bootstrap_error"
    warnings = [r for r in caplog.records if r.name == project_registry.__name__]
    assert [r.levelno for r in warnings] == [logging.WARNING]
    assert "database is locked" in warnings[0].getMessage()


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.parametrize("added_elsewhere", [False, True])
def test_sqlite_docs_json_addition_is_logged_only_by_the_process_that_made_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    added_elsewhere: bool,
) -> None:
    path = _old_table(tmp_path, "docs_json")
    if added_elsewhere:
        _add_from_another_connection(monkeypatch, path)

    with caplog.at_level(logging.INFO, logger=__name__):
        _run_docs_json(path)

    assert ("Successfully added docs_json" in caplog.text) is not added_elsewhere


# ---------------------------------------------------------------------------
# Session project binding on SQLite: set, get, clear
# ---------------------------------------------------------------------------

from contextlib import asynccontextmanager  # noqa: E402
from unittest.mock import AsyncMock  # noqa: E402

from scribe_mcp.storage.base import ConflictError  # noqa: E402
from scribe_mcp.storage.models import SessionBindingRecordV2  # noqa: E402

_PAST = "2000-01-01 00:00:00"
_LOGGED = ("session_projects", "scribe_sessions", "scribe_projects")


class _Keyed:
    """A real SQLite file with one session, three projects and a log of writes."""

    def __init__(self, storage, path, agent, alpha, beta, twin):
        self.storage, self.path, self.agent = storage, path, agent
        self.alpha, self.beta = alpha, beta  # both in the session's root
        self.twin = twin  # alpha's name, another root
        self.sid = "sqlite_binding_caller"

    async def add_session(self, session_id, repo_root=None):
        await self.storage.upsert_session(
            session_id=session_id, agent_id=self.agent,
            repo_root=repo_root or self.alpha.repo_root, mode="project")
        return session_id

    def sql(self, statement, *params):
        conn = _binding_connect(self.path)
        try:
            return [dict(row) for row in conn.execute(statement, params).fetchall()]
        finally:
            conn.close()

    def row(self, session_id=None):
        rows = self.sql(
            "SELECT rowid AS rowid, * FROM session_projects WHERE session_id = ?",
            session_id or self.sid)
        return rows[0] if rows else None

    def backdate(self, session_id=None):
        """A fixed old time, so that any later change of it is visible."""
        self.sql("UPDATE session_projects SET updated_at = ? WHERE session_id = ?",
                 _PAST, session_id or self.sid)

    def writes(self):
        return [(row["name"], row["op"]) for row in self.sql("SELECT name, op FROM binding_writes")]

    def forget_writes(self):
        self.sql("DELETE FROM binding_writes")

    def snapshot(self, skip=()):
        """All rows of all tables. The write log also exposes same-value writes."""
        tables = self.sql(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")
        return {
            table["name"]: sorted(repr(row) for row in self.sql(f'SELECT * FROM "{table["name"]}"'))
            for table in tables if table["name"] not in skip
        }

    async def assert_refused(self, call, session_id=None):
        """The call raises ConflictError, changes nothing and keeps the id private."""
        before = self.snapshot()
        with pytest.raises(ConflictError) as refused:
            await call
        assert (session_id or self.sid) not in str(refused.value)
        assert self.snapshot() == before

    async def assert_writes_nothing(self, call):
        before = self.snapshot()
        result = await call
        assert self.snapshot() == before
        return result

    @asynccontextmanager
    async def fault(self, assignments):
        """Change the row right after the classifier has finished with it.

        The classifier ends by deleting its guard row, so this runs after it,
        inside the writer's own transaction.
        """
        self.sql(
            "CREATE TRIGGER test_binding_fault AFTER DELETE ON scribe_binding_classification_guard "
            "BEGIN "
            "INSERT INTO scribe_binding_classification_guard VALUES (OLD.session_id); "
            f"UPDATE session_projects SET {assignments} WHERE session_id = OLD.session_id; "
            "DELETE FROM scribe_binding_classification_guard WHERE session_id = OLD.session_id; "
            "END")
        try:
            yield
        finally:
            self.sql("DROP TRIGGER test_binding_fault")

    @asynccontextmanager
    async def without_trigger(self, name):
        definition = self.sql("SELECT sql FROM sqlite_master WHERE name = ?", name)[0]["sql"]
        self.sql(f'DROP TRIGGER "{name}"')
        try:
            yield
        finally:
            self.sql(definition)


@asynccontextmanager
async def _keyed(tmp_path: Path, agent: str):
    path = tmp_path / "keyed.db"
    storage = SQLiteStorage(path)
    try:
        await storage.setup()
        projects = []
        for root, name in (("root_a", "alpha"), ("root_a", "beta"), ("root_b", "alpha")):
            directory = tmp_path / root
            directory.mkdir(exist_ok=True)
            projects.append(await storage.upsert_project(
                name=name, repo_root=str(directory),
                progress_log_path=str(directory / f"{name}.md")))
        context = _Keyed(storage, path, agent, *projects)
        await context.add_session(context.sid)
        context.sql("CREATE TABLE binding_writes (name TEXT, op TEXT)")
        for table in _LOGGED:
            for op in ("INSERT", "UPDATE", "DELETE"):
                context.sql(
                    f"CREATE TRIGGER log_{table}_{op} AFTER {op} ON {table} "
                    f"BEGIN INSERT INTO binding_writes VALUES ('{table}', '{op}'); END")
        yield context
    finally:
        await storage.close()


def _assert_tombstone(row, generation):
    assert (row["project_name"], row["project_key"]) == (None, None)
    assert (row["binding_state"], row["binding_state_reason"]) == ("unresolved", "project_name_absent")
    assert row["binding_generation"] == generation


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.asyncio
async def test_sqlite_keyed_first_bind_noop_and_change(tmp_path: Path, test_agent: str) -> None:
    async with _keyed(tmp_path, test_agent) as bound:
        store, sid = bound.storage, bound.sid

        first = await store.set_session_project(sid, bound.alpha.project_key)
        assert first == SessionBindingRecordV2(
            caller_session_key_hash=hashlib.sha256(sid.encode()).hexdigest(),
            project_key=bound.alpha.project_key,
            project_name="alpha",
            canonical_repo_root=bound.alpha.repo_root,
            binding_generation=1,
            updated_at=first.updated_at,
        )
        assert first.updated_at.tzinfo is not None
        assert await store.get_session_project(sid) == first

        bound.backdate()
        aged = await store.get_session_project(sid)
        for expected in (None, 1):
            assert await bound.assert_writes_nothing(
                store.set_session_project(sid, bound.alpha.project_key, expected)) == aged

        changed = await store.set_session_project(sid, bound.beta.project_key, 1)
        assert (changed.project_key, changed.project_name, changed.binding_generation) == (
            bound.beta.project_key, "beta", 2)
        assert changed.updated_at > aged.updated_at
        assert await store.get_session_project(sid) == changed

        # Same agent, another session: isolated by session id, and expectation 0 binds first.
        sibling = await bound.add_session("sqlite_binding_sibling")
        other = await store.set_session_project(sibling, bound.alpha.project_key, 0)
        assert other.binding_generation == 1
        assert await store.get_session_project(sid) == changed
        assert await store.get_session_project(sibling) == other


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.asyncio
async def test_sqlite_keyed_expectation_is_checked_before_writes_and_noops(
    tmp_path: Path, test_agent: str
) -> None:
    async with _keyed(tmp_path, test_agent) as bound:
        store, sid = bound.storage, bound.sid

        for expected in (1, -1):
            await bound.assert_refused(store.set_session_project(sid, bound.alpha.project_key, expected))
            await bound.assert_refused(store.clear_session_project(sid, expected))
        for expected in (None, 0):
            assert await bound.assert_writes_nothing(store.clear_session_project(sid, expected)) is None

        await store.set_session_project(sid, bound.alpha.project_key)
        for expected in (0, -1, 2):
            # The same target would be a no-op, the other one a write.
            for target in (bound.alpha, bound.beta):
                await bound.assert_refused(store.set_session_project(sid, target.project_key, expected))
            await bound.assert_refused(store.clear_session_project(sid, expected))


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.asyncio
async def test_sqlite_keyed_recreated_session_starts_again(tmp_path: Path, test_agent: str) -> None:
    """A raw deletion restarts at 1: a later expectation from before it is refused."""
    async with _keyed(tmp_path, test_agent) as bound:
        store, sid = bound.storage, bound.sid
        await store.set_session_project(sid, bound.alpha.project_key)
        await store.set_session_project(sid, bound.beta.project_key, 1)

        bound.sql("DELETE FROM scribe_sessions WHERE session_id = ?", sid)
        assert bound.row() is None
        await bound.add_session(sid)
        assert (await store.set_session_project(sid, bound.alpha.project_key)).binding_generation == 1

        await bound.assert_refused(store.set_session_project(sid, bound.beta.project_key, 2))
        await bound.assert_refused(store.clear_session_project(sid, 2))


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.asyncio
async def test_sqlite_keyed_clear_keeps_tombstone_and_touches_nothing_else(
    tmp_path: Path, test_agent: str
) -> None:
    async with _keyed(tmp_path, test_agent) as bound:
        store, sid = bound.storage, bound.sid
        sibling = await bound.add_session("sqlite_binding_sibling")
        await store.set_session_project(sibling, bound.alpha.project_key)
        await store.set_session_project(sid, bound.alpha.project_key)
        bound.backdate()
        sibling_row, rowid = bound.row(sibling), bound.row()["rowid"]

        # A change of target and a clear update this session's row and nothing else.
        others = bound.snapshot(skip=("session_projects", "binding_writes"))
        bound.forget_writes()
        await store.set_session_project(sid, bound.beta.project_key)
        assert set(bound.writes()) == {("session_projects", "UPDATE")}
        bound.backdate()
        bound.forget_writes()
        assert await store.clear_session_project(sid, 2) is None
        assert set(bound.writes()) == {("session_projects", "UPDATE")}

        tombstone = bound.row()
        _assert_tombstone(tombstone, 3)
        assert tombstone["rowid"] == rowid
        assert tombstone["updated_at"] > _PAST
        assert await store.get_session_project(sid) is None
        assert bound.row(sibling) == sibling_row
        assert bound.snapshot(skip=("session_projects", "binding_writes")) == others

        bound.backdate()
        for expected in (None, 3):
            assert await bound.assert_writes_nothing(store.clear_session_project(sid, expected)) is None
        for expected in (0, 2, -1):
            await bound.assert_refused(store.clear_session_project(sid, expected))
        for expected in (0, 2):
            await bound.assert_refused(store.set_session_project(sid, bound.alpha.project_key, expected))

        rebound = await store.set_session_project(sid, bound.alpha.project_key, 3)
        assert rebound.binding_generation == 4
        await bound.assert_refused(store.clear_session_project(sid, 1))


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.asyncio
async def test_sqlite_keyed_clear_without_expectation_clears_a_live_binding(
    tmp_path: Path, test_agent: str
) -> None:
    async with _keyed(tmp_path, test_agent) as bound:
        await bound.storage.set_session_project(bound.sid, bound.alpha.project_key)

        assert await bound.storage.clear_session_project(bound.sid) is None

        _assert_tombstone(bound.row(), 2)


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.asyncio
async def test_sqlite_keyed_unresolved_row_counts_for_the_expectation(
    tmp_path: Path, test_agent: str
) -> None:
    async with _keyed(tmp_path, test_agent) as bound:
        store, sid = bound.storage, bound.sid
        insert = "INSERT INTO session_projects (session_id, project_name) VALUES (?, 'missing')"
        bound.sql(insert, sid)
        assert await store.get_session_project(sid) is None
        await bound.assert_refused(store.set_session_project(sid, bound.alpha.project_key, 0))
        await bound.assert_refused(store.clear_session_project(sid, 0))

        assert await store.clear_session_project(sid, 1) is None
        _assert_tombstone(bound.row(), 2)

        other = await bound.add_session("sqlite_binding_unresolved")
        bound.sql(insert, other)
        record = await store.set_session_project(other, bound.alpha.project_key, 1)
        assert record.binding_generation == 2

        # No name, but another reason: not yet the tombstone, so it is normalized once.
        nameless = await bound.add_session("sqlite_binding_nameless")
        bound.sql(
            "INSERT INTO session_projects (session_id, project_name) VALUES (?, NULL)", nameless)
        async with bound.fault("binding_state_reason = 'written'"):
            bound.sql("UPDATE session_projects SET updated_at = updated_at WHERE session_id = ?", nameless)
        generation = bound.row(nameless)["binding_generation"]
        assert bound.row(nameless)["binding_state_reason"] == "written"
        assert await store.clear_session_project(nameless) is None
        _assert_tombstone(bound.row(nameless), generation + 1)


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.asyncio
async def test_sqlite_keyed_key_selects_same_named_project_after_root_change(
    tmp_path: Path, test_agent: str
) -> None:
    async with _keyed(tmp_path, test_agent) as bound:
        store, sid = bound.storage, bound.sid
        await store.set_session_project(sid, bound.alpha.project_key)
        await bound.add_session(sid, repo_root=bound.twin.repo_root)

        record = await store.set_session_project(sid, bound.twin.project_key, 1)

        assert (record.project_key, record.project_name, record.canonical_repo_root) == (
            bound.twin.project_key, "alpha", bound.twin.repo_root)
        assert record.binding_generation == 2
        assert await store.get_session_project(sid) == record

        # The key also selects a project outside the session's root.
        back = await store.set_session_project(sid, bound.alpha.project_key, 2)
        assert (back.canonical_repo_root, back.binding_generation) == (bound.alpha.repo_root, 3)
        assert await store.get_session_project(sid) == back


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.asyncio
@pytest.mark.parametrize("elsewhere", [False, True], ids=["same_root", "other_root"])
async def test_sqlite_keyed_new_spelling_of_the_project_is_the_same_target(
    tmp_path: Path, test_agent: str, elsewhere: bool
) -> None:
    async with _keyed(tmp_path, test_agent) as bound:
        store, sid, key = bound.storage, bound.sid, bound.alpha.project_key
        if elsewhere:
            await bound.add_session(sid, repo_root=bound.twin.repo_root)
        first = await store.set_session_project(sid, key)

        # SQLite keeps the old spelling on upsert and forbids a rename, so the
        # test removes that guard to store a new spelling under the same key.
        renamed = await store.upsert_project(
            name="Alpha", repo_root=bound.alpha.repo_root,
            progress_log_path=bound.alpha.progress_log_path)
        assert (renamed.project_key, renamed.name) == (key, "alpha")
        async with bound.without_trigger("trg_scribe_projects_name_guard"):
            bound.sql("UPDATE scribe_projects SET name = 'Alpha' WHERE project_key = ?", key)

        for expected in (None, 1):
            assert await bound.assert_writes_nothing(
                store.set_session_project(sid, key, expected)) == first
        assert await store.get_session_project(sid) == first

        await store.clear_session_project(sid, 1)
        rebound = await store.set_session_project(sid, key, 2)
        assert (rebound.project_name, rebound.binding_generation) == ("Alpha", 3)
        assert await store.get_session_project(sid) == rebound


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.asyncio
async def test_sqlite_keyed_refuses_unknown_session_and_key(tmp_path: Path, test_agent: str) -> None:
    async with _keyed(tmp_path, test_agent) as bound:
        store, sid = bound.storage, bound.sid
        missing = "sqlite_binding_missing"
        await bound.assert_refused(store.set_session_project(missing, bound.alpha.project_key), missing)
        await bound.assert_refused(store.clear_session_project(missing), missing)
        await bound.assert_refused(store.clear_session_project(missing, 0), missing)

        for key in (None, "", "missing-project-key", "alpha"):
            await bound.assert_refused(store.set_session_project(sid, key))
        await store.set_session_project(sid, bound.alpha.project_key)
        for key in (None, "", "missing-project-key", "beta"):
            await bound.assert_refused(store.set_session_project(sid, key, 1))


def _readback_fault(bound: _Keyed, name: str) -> str:
    """Assignments that leave a row the table accepts but the caller did not ask for."""
    another = lambda project: (  # noqa: E731
        f"project_key = '{project.project_key}', project_name = '{project.name}'")
    return {
        "unresolved": "project_key = NULL, binding_state = 'unresolved', "
                      "binding_state_reason = 'written'",
        "another_key": another(bound.beta),
        "another_key_same_name": another(bound.alpha),
        "another_name": "project_name = 'beta'",
        "generation_ahead": "binding_generation = binding_generation + 1",
        "generation_restarted": "binding_generation = CASE binding_generation WHEN 1 THEN 7 ELSE 1 END",
    }[name]


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.asyncio
@pytest.mark.parametrize("existing", [False, True], ids=["first_bind", "rebind"])
@pytest.mark.parametrize("fault", [
    "another_key", "another_key_same_name", "another_name",
    "generation_ahead", "generation_restarted", "unresolved",
])
async def test_sqlite_keyed_refused_readback_rolls_back(
    tmp_path: Path, test_agent: str, fault: str, existing: bool
) -> None:
    async with _keyed(tmp_path, test_agent) as bound:
        store, sid = bound.storage, bound.sid
        if existing:
            await store.set_session_project(sid, bound.alpha.project_key)
            bound.backdate()

        async with bound.fault(_readback_fault(bound, fault)):
            await bound.assert_refused(store.set_session_project(sid, bound.twin.project_key))

        record = await store.set_session_project(sid, bound.twin.project_key)
        assert record.binding_generation == (2 if existing else 1)


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [
    "binding_state_reason = 'something_else'",
    "project_name = 'alpha'",
    "binding_generation = binding_generation + 1",
    "project_name = 'alpha', project_key = (SELECT project_key FROM scribe_projects "
    "WHERE name = 'beta'), binding_state = 'resolved', binding_state_reason = NULL",
], ids=["another_reason", "name_put_back", "generation_ahead", "still_resolved"])
async def test_sqlite_keyed_clear_refuses_a_row_that_is_not_the_tombstone(
    tmp_path: Path, test_agent: str, fault: str
) -> None:
    async with _keyed(tmp_path, test_agent) as bound:
        store, sid = bound.storage, bound.sid
        await store.set_session_project(sid, bound.alpha.project_key)
        bound.backdate()
        record = await store.get_session_project(sid)

        async with bound.fault(fault):
            await bound.assert_refused(store.clear_session_project(sid))

        assert await store.get_session_project(sid) == record


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.asyncio
async def test_sqlite_keyed_writes_need_the_update_classifier(
    tmp_path: Path, test_agent: str
) -> None:
    """Without it the written row reads back as asked, only the generation stands still."""
    async with _keyed(tmp_path, test_agent) as bound:
        store, sid = bound.storage, bound.sid
        await store.set_session_project(sid, bound.alpha.project_key)

        async with bound.without_trigger("trg_session_projects_classify_update"):
            await bound.assert_refused(store.set_session_project(sid, bound.beta.project_key))
            await bound.assert_refused(store.clear_session_project(sid))


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.asyncio
async def test_sqlite_keyed_changed_binding_never_gets_an_earlier_time(
    tmp_path: Path, test_agent: str
) -> None:
    async with _keyed(tmp_path, test_agent) as bound:
        store, sid = bound.storage, bound.sid
        await store.set_session_project(sid, bound.alpha.project_key)
        # A row as older code left it: whole seconds, from this very second.
        bound.sql(
            "UPDATE session_projects SET updated_at = CURRENT_TIMESTAMP WHERE session_id = ?", sid)
        times = [bound.row()["updated_at"]]

        for change in (
            lambda: store.set_session_project(sid, bound.beta.project_key),
            lambda: store.clear_session_project(sid),
            lambda: store.set_session_project(sid, bound.alpha.project_key),
        ):
            await change()
            times.append(bound.row()["updated_at"])

        # One text form (UTC, a space, no zone), so that old and new rows sort together.
        assert times == sorted(times)
        for written in times[1:]:
            assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3}", written), written


_BINDING_STARTS = ("BEGIN IMMEDIATE","INSERT INTO SESSION_PROJECTS", "UPDATE SESSION_PROJECTS")


def _announcing_connect(original, announce, armed):
    """Connections that report when a caller reaches for the write lock."""

    class Announcing(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            if armed() and " ".join(sql.upper().split()).startswith(_BINDING_STARTS):
                announce()
            return super().execute(sql, parameters)

    def connect(*args, **kwargs):
        kwargs.setdefault("factory", Announcing)
        return original(*args, **kwargs)

    return connect


def _assert_one_winner(bound: _Keyed, outcomes: list, expected: int) -> None:
    assert sorted(outcome[0] for outcome in outcomes) == ["ConflictError", "ok"], outcomes
    winner = next(outcome for outcome in outcomes if outcome[0] == "ok")
    assert int(winner[1]) == expected + 1
    assert bound.row()["binding_generation"] == expected + 1


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.parametrize("existing", [False, True], ids=["no_row_yet", "existing_row"])
def test_sqlite_keyed_same_expectation_in_two_threads_succeeds_once(
    tmp_path: Path, test_agent: str, monkeypatch: pytest.MonkeyPatch, existing: bool
) -> None:
    armed, waiting = threading.Event(), threading.Semaphore(0)
    seen = threading.local()

    def announce():
        if not getattr(seen, "done", False):
            seen.done = True
            waiting.release()

    monkeypatch.setattr(sqlite3, "connect", _announcing_connect(
        sqlite3.connect, announce, lambda: armed.is_set()))
    started = threading.Barrier(3)
    go = threading.Event()
    outcomes: list = []

    async def scenario():
        async with _keyed(tmp_path, test_agent) as bound:
            expected = 0
            if existing:
                expected = (await bound.storage.set_session_project(
                    bound.sid, bound.twin.project_key)).binding_generation

            def caller(target):
                async def body():
                    store = SQLiteStorage(bound.path)  # own locks, as in another owner
                    try:
                        await store.setup()
                        started.wait(30)
                        assert go.wait(30)
                        try:
                            record = await store.set_session_project(
                                bound.sid, target.project_key, expected)
                            outcomes.append(("ok", record.binding_generation))
                        except Exception as exc:  # the other one must be a conflict
                            assert bound.sid not in str(exc)
                            outcomes.append((type(exc).__name__, str(exc)))
                    finally:
                        await store.close()

                asyncio.run(body())

            threads = [threading.Thread(target=caller, args=(target,))
                       for target in (bound.alpha, bound.beta)]
            for thread in threads:
                thread.start()
            started.wait(30)
            holder = _binding_connect(bound.path)
            try:
                holder.execute("BEGIN IMMEDIATE")
                armed.set()
                go.set()
                assert waiting.acquire(timeout=30) and waiting.acquire(timeout=30)
            finally:
                armed.clear()
                holder.rollback()
                holder.close()
                for thread in threads:
                    thread.join(60)
            _assert_one_winner(bound, outcomes, expected)

    asyncio.run(scenario())


_BINDING_CALLER = """
import asyncio, sqlite3, sys
from scribe_mcp.storage.sqlite import SQLiteStorage

path, sid, key, expected = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
state = {"armed": False, "said": False}

class Announcing(sqlite3.Connection):
    def execute(self, sql, parameters=()):
        statement = " ".join(sql.upper().split())
        starts = ("BEGIN IMMEDIATE", "INSERT INTO SESSION_PROJECTS", "UPDATE SESSION_PROJECTS")
        if state["armed"] and not state["said"] and statement.startswith(starts):
            state["said"] = True
            print("@@waiting", flush=True)
        return super().execute(sql, parameters)

original = sqlite3.connect
sqlite3.connect = lambda *args, **kwargs: original(*args, factory=Announcing, **kwargs)

async def main():
    store = SQLiteStorage(path)
    await store.setup()
    print("@@ready", flush=True)
    sys.stdin.readline()
    state["armed"] = True
    try:
        record = await store.set_session_project(sid, key, expected)
        print(f"@@ok {record.binding_generation}", flush=True)
    except Exception as exc:
        print(f"@@{type(exc).__name__} {exc}", flush=True)
    finally:
        await store.close()

asyncio.run(main())
"""


def _next_report(process) -> list:
    for line in process.stdout:
        if line.startswith("@@"):
            return line[2:].split(maxsplit=1)
    pytest.fail("the caller ended without a report")


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.parametrize("existing", [False, True], ids=["no_row_yet", "existing_row"])
def test_sqlite_keyed_same_expectation_in_two_processes_succeeds_once(
    tmp_path: Path, test_agent: str, existing: bool
) -> None:
    source = Path(scribe_mcp.__file__).resolve().parents[1]
    env = dict(os.environ, PYTHONPATH=f"{source}{os.pathsep}{source.parent}")

    async def scenario():
        async with _keyed(tmp_path, test_agent) as bound:
            expected = 0
            if existing:
                expected = (await bound.storage.set_session_project(
                    bound.sid, bound.twin.project_key)).binding_generation
            callers = []
            holder = _binding_connect(bound.path)
            try:
                for target in (bound.alpha, bound.beta):
                    callers.append(subprocess.Popen(
                        [sys.executable, "-c", _BINDING_CALLER, str(bound.path), bound.sid,
                         target.project_key, str(expected)],
                        cwd=tmp_path, env=env, stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True))
                for process in callers:
                    assert _next_report(process)[0].strip() == "ready"
                holder.execute("BEGIN IMMEDIATE")
                for process in callers:
                    process.stdin.write("go\n")
                    process.stdin.flush()
                for process in callers:
                    assert _next_report(process)[0].strip() == "waiting"
                holder.rollback()
                outcomes = [_next_report(process) for process in callers]
            finally:
                holder.close()
                for process in callers:
                    if process.poll() is None:
                        process.kill()
                    process.wait()
            assert all(bound.sid not in " ".join(outcome) for outcome in outcomes)
            _assert_one_winner(bound, [[part.strip() for part in outcome] for outcome in outcomes], expected)

    asyncio.run(scenario())


@pytest.mark.core
@pytest.mark.regression
@pytest.mark.storage
@pytest.mark.asyncio
async def test_sqlite_keyed_remote_shape_works_through_the_rest_route(
    tmp_path: Path, test_agent: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx
    from starlette.applications import Starlette
    from starlette.routing import Route

    import scribe_mcp.server as server_module
    import scribe_mcp.server_sse as sse_module
    from scribe_mcp.storage.remote import RemoteStorageBackend

    async with _keyed(tmp_path, test_agent) as bound:
        store, sid = bound.storage, bound.sid
        monkeypatch.setattr(server_module, "storage_backend", store)
        monkeypatch.setattr(server_module, "begin_transport_operation",
                            AsyncMock(return_value="running"))
        monkeypatch.setattr(server_module, "end_transport_operation", AsyncMock())
        monkeypatch.setattr(sse_module, "_is_public_release_transport", lambda: False)
        app = Starlette(routes=[Route(
            "/api/v1/backend/{operation}", sse_module.handle_backend_operation, methods=["POST"])])

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://scribe.test"
        ) as client:

            async def call(operation, **body):
                return await client.post(
                    f"/api/v1/backend/{operation}", json={"session_id": sid, **body})

            response = await call("set_session_project",
                                  project_key=bound.alpha.project_key, expected_generation=None)
            assert response.status_code == 200, response.text
            decoder = RemoteStorageBackend.__new__(RemoteStorageBackend)  # only its record decoder
            record = decoder._to_session_binding_record(response.json()["result"])
            assert record == await store.get_session_project(sid)

            response = await call("clear_session_project", expected_generation=0)
            assert response.json()["type"] == "ConflictError"
            assert sid not in response.text

            response = await call("clear_session_project", expected_generation=1)
            assert response.json() == {"result": None}
            assert await store.get_session_project(sid) is None

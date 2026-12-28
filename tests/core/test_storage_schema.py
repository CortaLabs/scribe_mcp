from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import asyncpg
import pytest

from scribe_mcp.storage.postgres import schema as postgres_schema
from scribe_mcp.storage.pool import SQLiteConnectionPool
from scribe_mcp.storage.sqlite import SQLiteStorage
from scribe_mcp.storage.sqlite import schema as sqlite_schema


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
def test_fresh_init_uses_migration_007_binding_classifier(test_agent: str) -> None:
    init_sql = postgres_schema.SCHEMA_PATH.read_text(encoding="utf-8")
    migration_sql = (
        postgres_schema.MIGRATIONS_PATH / "007_reliability_receipts.sql"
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
        assert rows["s-forged"][:5] == ("alpha", "pk-alpha", 100, "resolved", None)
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

                internals._run_with_connection(rebuild_on_connection)
            except sqlite3.OperationalError:
                internals._run_with_connection(lambda conn: conn.rollback())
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

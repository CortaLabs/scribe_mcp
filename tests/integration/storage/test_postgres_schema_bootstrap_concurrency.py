"""Concurrent scribe-server schema bootstrap (BUG-2026-09-13-0002).

Codex starts one scribe-server per subagent thread. init.sql used to drop and
re-create the unique ``idx_scribe_sessions_transport`` index on every start, and
the duplicate-index race guard only matched ``CREATE INDEX``, so a concurrent
start died before MCP initialize and its thread ran with no Scribe tools.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest

import scribe_mcp.storage.postgres as postgres_module
from scribe_mcp.scripts import bootstrap_postgres as bootstrap_script
from scribe_mcp.storage.postgres import PostgresStorage
from scribe_mcp.storage.postgres import schema as schema_mod


REPO_ROOT = Path(__file__).resolve().parents[3]
INIT_SQL = REPO_ROOT / "src/scribe_mcp/db/init.sql"


class _IndexRace(asyncpg.UniqueViolationError):
    def __init__(self) -> None:
        pass

    def __str__(self) -> str:
        return (
            'duplicate key value violates unique constraint "pg_class_relname_nsp_index"'
        )


@pytest.mark.parametrize(
    "statement",
    [
        "CREATE INDEX IF NOT EXISTS idx_a ON t(a)",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_b ON t(b) WHERE b IS NOT NULL",
        "  create unique index idx_c on t(c)",
    ],
)
def test_duplicate_index_race_guard_matches_unique_indexes(statement: str) -> None:
    assert schema_mod._is_duplicate_index_race(statement, _IndexRace())


def test_duplicate_index_race_guard_ignores_other_statements() -> None:
    assert not schema_mod._is_duplicate_index_race(
        "CREATE TABLE IF NOT EXISTS t (a int)", _IndexRace()
    )
    assert not schema_mod._is_duplicate_index_race(
        "DROP INDEX IF EXISTS idx_scribe_sessions_transport", _IndexRace()
    )


def test_init_sql_no_longer_rebuilds_the_transport_index_every_start() -> None:
    text = INIT_SQL.read_text(encoding="utf-8")
    assert "DROP INDEX IF EXISTS idx_scribe_sessions_transport" not in text
    assert "idx_scribe_sessions_transport" not in text


class _RecordingConn:
    def __init__(self, fail_on: str | None = None) -> None:
        self.calls: list[str] = []
        self.fail_on = fail_on

    async def execute(self, query: str, *args: object) -> str:
        self.calls.append(query)
        if self.fail_on and self.fail_on in query:
            raise RuntimeError("boom")
        return "OK"

    async def fetchval(self, query: str, *args: object) -> object:
        self.calls.append(query)
        return None


def test_bootstrap_holds_the_advisory_lock_and_releases_it_on_failure(
    tmp_path: Path,
) -> None:
    schema_sql = tmp_path / "init.sql"
    schema_sql.write_text("CREATE TABLE IF NOT EXISTS t (a int);\n", encoding="utf-8")
    conn = _RecordingConn(fail_on="CREATE TABLE IF NOT EXISTS t")
    with pytest.raises(RuntimeError):
        asyncio.run(
            schema_mod.ensure_schema_on_connection(
                conn=conn,
                schema_name="scribe_lock_probe",
                schema_path=schema_sql,
                migrations_path=tmp_path / "absent",
            )
        )
    assert "pg_advisory_lock" in conn.calls[0]
    assert "pg_advisory_unlock" in conn.calls[-1]


def test_concurrent_bootstrap_on_one_schema_never_fails() -> None:
    dsn = os.getenv("SCRIBE_TEST_POSTGRES_URL")
    if not dsn:
        pytest.skip("Set SCRIBE_TEST_POSTGRES_URL to run the live concurrent bootstrap")
    schema_name = f"scribe_bootstrap_race_{uuid.uuid4().hex[:12]}"

    async def one_start() -> None:
        conn = await asyncpg.connect(dsn)
        try:
            await schema_mod.ensure_schema_on_connection(
                conn=conn, schema_name=schema_name
            )
        finally:
            await conn.close()

    async def run() -> list[object]:
        probe = await asyncpg.connect(dsn)
        try:
            trgm_schema = await probe.fetchval(
                "SELECT n.nspname FROM pg_extension e JOIN pg_namespace n "
                "ON n.oid = e.extnamespace WHERE e.extname = 'pg_trgm'"
            )
        finally:
            await probe.close()
        if trgm_schema not in (None, "public"):
            # init.sql's gin_trgm_ops index resolves pg_trgm through
            # search_path = <schema>, public; an extension installed in another
            # schema cannot bootstrap a fresh disposable schema at all.
            pytest.skip(f"pg_trgm is installed in schema {trgm_schema!r}, not public")
        try:
            await one_start()  # a fresh schema first, then the steady-state race
            return await asyncio.gather(
                *(one_start() for _ in range(8)), return_exceptions=True
            )
        finally:
            conn = await asyncpg.connect(dsn)
            try:
                await conn.execute(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE;')
            finally:
                await conn.close()

    results = asyncio.run(run())
    assert [r for r in results if isinstance(r, BaseException)] == []


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.regression
@pytest.mark.parametrize("migrated_binding", [False, True], ids=["fresh", "upgraded"])
def test_binding_writer_keeps_classifier_during_bootstrap(migrated_binding: bool, test_agent: str) -> None:
    """A normal writer must never observe bootstrap's trigger replacement gap."""
    dsn = os.getenv("SCRIBE_TEST_POSTGRES_URL")
    if not dsn:
        pytest.skip("Set SCRIBE_TEST_POSTGRES_URL to run the live binding regression")
    schema_name = f"scribe_binding_race_{uuid.uuid4().hex[:12]}"

    async def run() -> None:
        bootstrap = await asyncpg.connect(dsn)
        writer = None
        task = None
        replacement_done = asyncio.Event()
        resume_bootstrap = asyncio.Event()

        class PausingBootstrap:
            async def execute(self, query: str, *args: object) -> str:
                result = await bootstrap.execute(query, *args)
                if "DROP TRIGGER IF EXISTS session_projects_classify_binding" in query:
                    # Pause only AFTER the real batch commits. With split batches
                    # the trigger is absent; an atomic replacement leaves it live.
                    replacement_done.set()
                    await resume_bootstrap.wait()
                return result

            async def fetchval(self, query: str, *args: object) -> object:
                return await bootstrap.fetchval(query, *args)

        try:
            trgm_schema = await bootstrap.fetchval(
                "SELECT n.nspname FROM pg_extension e JOIN pg_namespace n "
                "ON n.oid = e.extnamespace WHERE e.extname = 'pg_trgm'"
            )
            if trgm_schema not in (None, "public"):
                pytest.skip(f"pg_trgm is installed in schema {trgm_schema!r}, not public")
            await schema_mod.ensure_schema_on_connection(
                conn=bootstrap, schema_name=schema_name
            )
            if migrated_binding:
                # Migration 007 adds binding_state to legacy tables without a
                # default. Match that deployed shape as well as fresh init.sql.
                await bootstrap.execute(
                    f'ALTER TABLE "{schema_name}".session_projects '
                    "ALTER COLUMN binding_state DROP DEFAULT"
                )
            await bootstrap.execute(
                f'INSERT INTO "{schema_name}".scribe_projects '
                "(name, repo_root, project_key, progress_log_path) "
                "VALUES ($1, $2, $3, $4), ($5, $2, $6, $4)",
                "first", "/binding-race", "canonical-first", "/binding-race/log",
                "second", "canonical-second",
            )
            await bootstrap.execute(
                f'INSERT INTO "{schema_name}".scribe_sessions (session_id, repo_root) '
                "VALUES ($1, $2)", "binding-session", "/binding-race",
            )
            writer = await asyncpg.connect(dsn)
            await writer.execute(f'SET search_path TO "{schema_name}", public;')
            # This is the ordinary legacy upsert used by set_session_project;
            # classification, canonical identity and generation belong to SQL.
            binding_sql = (
                f'INSERT INTO "{schema_name}".session_projects '
                "(session_id, project_name, updated_at) VALUES ($1, $2, NOW()) "
                "ON CONFLICT(session_id) DO UPDATE SET "
                "project_name = EXCLUDED.project_name, updated_at = NOW()"
            )
            task = asyncio.create_task(schema_mod.ensure_schema_on_connection(
                conn=PausingBootstrap(), schema_name=schema_name
            ))
            await asyncio.wait_for(replacement_done.wait(), timeout=10)
            for project_name, project_key, generation in (
                ("first", "canonical-first", 1),
                ("second", "canonical-second", 2),
                ("second", "canonical-second", 2),
            ):
                await asyncio.wait_for(
                    writer.execute(binding_sql, "binding-session", project_name),
                    timeout=10,
                )
                binding = await writer.fetchrow(
                    f'SELECT project_key, binding_state, binding_state_reason, '
                    f'binding_generation FROM "{schema_name}".session_projects '
                    "WHERE session_id = $1", "binding-session",
                )
                assert dict(binding) == {
                    "project_key": project_key,
                    "binding_state": "resolved",
                    "binding_state_reason": None,
                    "binding_generation": generation,
                }
        finally:
            resume_bootstrap.set()
            try:
                if task is not None:
                    # Always finish/cancel the bootstrap before closing its
                    # connection or dropping this test's disposable schema.
                    await asyncio.wait_for(task, timeout=10)
            finally:
                try:
                    if writer is not None:
                        await writer.close()
                    await bootstrap.execute(
                        f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE;'
                    )
                finally:
                    await bootstrap.close()

    asyncio.run(run())


# --- pg_trgm lands in public --------------------------------------------------
#
# The server connects with search_path = <schema>, public, so an unqualified
# CREATE EXTENSION put pg_trgm inside the first Scribe schema: the next schema
# could not resolve gin_trgm_ops and dropping the first one removed the extension.

_TRGM_SCHEMA_SQL = (
    "SELECT n.nspname FROM pg_extension e JOIN pg_namespace n "
    "ON n.oid = e.extnamespace WHERE e.extname = 'pg_trgm'"
)


def _with_database(dsn: str, db_name: str) -> str:
    parts = urlsplit(dsn)
    return urlunsplit((parts.scheme, parts.netloc, f"/{db_name}", parts.query, parts.fragment))


async def _execute_once(dsn: str, sql: str) -> None:
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(sql)
    finally:
        await conn.close()


async def _trgm_schema(dsn: str) -> str | None:
    conn = await asyncpg.connect(dsn)
    try:
        return await conn.fetchval(_TRGM_SCHEMA_SQL)
    finally:
        await conn.close()


async def _start_server_schema(dsn: str, schema_name: str) -> None:
    """Bootstrap one schema over the connection shape the server uses."""
    conn = await asyncpg.connect(
        dsn, server_settings={"search_path": f"{schema_name},public"}
    )
    try:
        await schema_mod.ensure_schema_on_connection(conn=conn, schema_name=schema_name)
    finally:
        await conn.close()


@pytest.fixture
def fresh_database():
    """A database without pg_trgm, dropped afterwards. Never a shared DB."""
    base_dsn = os.getenv("SCRIBE_TEST_POSTGRES_URL")
    if not base_dsn:
        pytest.skip("Set SCRIBE_TEST_POSTGRES_URL to run the fresh-database bootstrap")
    admin_dsn = os.getenv(
        "SCRIBE_TEST_POSTGRES_ADMIN_URL", _with_database(base_dsn, "postgres")
    )
    db_name = f"scribe_trgm_{uuid.uuid4().hex[:10]}"
    try:
        asyncio.run(
            _execute_once(admin_dsn, f'CREATE DATABASE "{db_name}" TEMPLATE template0;')
        )
    except asyncpg.InsufficientPrivilegeError:
        pytest.skip("The fresh-database bootstrap needs CREATEDB")
    try:
        dsn = _with_database(base_dsn, db_name)
        assert asyncio.run(_trgm_schema(dsn)) is None
        yield dsn
    finally:
        asyncio.run(
            _execute_once(admin_dsn, f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE);')
        )


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.regression
def test_second_schema_bootstraps_and_pg_trgm_outlives_the_first(fresh_database: str) -> None:
    async def run() -> None:
        await _start_server_schema(fresh_database, "scribe_first")
        await _start_server_schema(fresh_database, "scribe_second")
        assert await _trgm_schema(fresh_database) == "public"
        await _execute_once(fresh_database, "DROP SCHEMA scribe_first CASCADE;")
        assert await _trgm_schema(fresh_database) == "public"
        await _start_server_schema(fresh_database, "scribe_second")

    asyncio.run(run())


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.regression
def test_two_schemas_starting_together_on_a_fresh_database(fresh_database: str) -> None:
    async def run() -> None:
        results = await asyncio.gather(
            _start_server_schema(fresh_database, "scribe_first"),
            _start_server_schema(fresh_database, "scribe_second"),
            return_exceptions=True,
        )
        assert [r for r in results if isinstance(r, BaseException)] == []
        assert await _trgm_schema(fresh_database) == "public"

    asyncio.run(run())


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.regression
def test_database_that_already_has_pg_trgm_is_left_as_it_is(
    fresh_database: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        # The shape the old code left behind: the extension inside a Scribe schema.
        await _execute_once(fresh_database, "CREATE SCHEMA scribe_legacy;")
        await _execute_once(
            fresh_database, "CREATE EXTENSION pg_trgm WITH SCHEMA scribe_legacy;"
        )
        await _start_server_schema(fresh_database, "scribe_legacy")
        await _run_bootstrap_script(fresh_database, "scribe_legacy", tmp_path, monkeypatch)
        assert await _trgm_schema(fresh_database) == "scribe_legacy"

    asyncio.run(run())


async def _run_bootstrap_script(
    dsn: str,
    schema_name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    app_user: str | None = None,
) -> None:
    """Run the operator script's schema step against the disposable database."""
    probe = await asyncpg.connect(dsn)
    try:
        role = await probe.fetchval("SELECT current_user")
        database = await probe.fetchval("SELECT current_database()")
    finally:
        await probe.close()
    cfg = bootstrap_script.BootstrapConfig(
        superuser_user=role, superuser_password="", superuser_host="", superuser_port=5432,
        superuser_db=database, admin_user=role, admin_password="", admin_host="",
        admin_port=5432, admin_db=database, app_user=app_user or role, app_password="", app_host="",
        app_port=5432, app_db=database, schema_name=schema_name,
        env_path=tmp_path / ".env", overwrite_env=False, persist_superuser_env=False,
        dry_run=False,
    )
    with monkeypatch.context() as patched:
        patched.setattr(bootstrap_script, "_build_dsn", lambda **_kwargs: dsn)
        await bootstrap_script._ensure_schema_and_privileges(cfg)


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.regression
def test_bootstrap_script_names_public_for_pg_trgm(
    fresh_database: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        # A schema named after the role comes first on the default search_path.
        probe = await asyncpg.connect(fresh_database)
        try:
            await probe.execute("CREATE SCHEMA AUTHORIZATION CURRENT_USER;")
        finally:
            await probe.close()
        await _run_bootstrap_script(fresh_database, "scribe", tmp_path, monkeypatch)
        assert await _trgm_schema(fresh_database) == "public"

    asyncio.run(run())


# --- a role that may not use public ------------------------------------------
#
# pg_trgm goes to public only when the connected role can use it there;
# otherwise it goes into the Scribe schema being started.

_TRGM_IDENTITY_SQL = (
    "SELECT e.oid, n.nspname FROM pg_extension e JOIN pg_namespace n "
    "ON n.oid = e.extnamespace WHERE e.extname = 'pg_trgm'"
)
_MOVE_PG_TRGM_SQL = "ALTER EXTENSION pg_trgm SET SCHEMA public;"


@pytest.fixture
def scribe_role(fresh_database: str):
    """A plain role that may create schemas in the disposable database."""
    role = f"scribe_role_{uuid.uuid4().hex[:10]}"
    database = urlsplit(fresh_database).path.lstrip("/")
    try:
        asyncio.run(_execute_once(fresh_database, f'CREATE ROLE "{role}" NOLOGIN;'))
    except asyncpg.InsufficientPrivilegeError:
        pytest.skip("The restricted-role bootstrap needs CREATEROLE")
    try:
        asyncio.run(
            _execute_once(
                fresh_database,
                f'GRANT "{role}" TO CURRENT_USER;'
                f'GRANT CONNECT, CREATE ON DATABASE "{database}" TO "{role}";',
            )
        )
        yield role
    finally:
        asyncio.run(
            _execute_once(
                fresh_database,
                f'DROP OWNED BY "{role}" CASCADE; DROP ROLE "{role}";',
            )
        )


async def _connect_as(dsn: str, role: str, schema_name: str) -> asyncpg.Connection:
    conn = await asyncpg.connect(
        dsn, server_settings={"search_path": f"{schema_name},public"}
    )
    await conn.execute(f'SET ROLE "{role}";')
    return conn


async def _start_as(dsn: str, role: str, schema_name: str) -> None:
    conn = await _connect_as(dsn, role, schema_name)
    try:
        assert await conn.fetchval("SELECT current_user") == role
        await schema_mod.ensure_schema_on_connection(conn=conn, schema_name=schema_name)
    finally:
        await conn.close()


async def _public_privileges(dsn: str, role: str) -> tuple[bool, bool]:
    conn = await asyncpg.connect(dsn)
    try:
        row = await conn.fetchrow(
            "SELECT has_schema_privilege($1, 'public', 'USAGE'), "
            "has_schema_privilege($1, 'public', 'CREATE')",
            role,
        )
        return row[0], row[1]
    finally:
        await conn.close()


async def _snapshot(dsn: str, schema_name: str) -> tuple[object, ...]:
    """What a repeated start must leave as it is."""
    conn = await asyncpg.connect(dsn)
    try:
        extension = await conn.fetchrow(_TRGM_IDENTITY_SQL)
        relations = await conn.fetch(
            "SELECT c.oid, c.relname FROM pg_class c JOIN pg_namespace n "
            "ON n.oid = c.relnamespace WHERE n.nspname = $1 ORDER BY c.oid",
            schema_name,
        )
        migrations = await conn.fetch(
            f'SELECT name, completed_at FROM "{schema_name}".scribe_migrations '
            "ORDER BY name"
        )
        return (
            tuple(extension),
            [tuple(row) for row in relations],
            [tuple(row) for row in migrations],
        )
    finally:
        await conn.close()


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.regression
def test_role_without_usage_on_public_starts_with_pg_trgm_in_its_schema(
    fresh_database: str, scribe_role: str
) -> None:
    async def run() -> None:
        await _execute_once(fresh_database, "REVOKE ALL ON SCHEMA public FROM PUBLIC;")
        assert await _public_privileges(fresh_database, scribe_role) == (False, False)

        await _start_as(fresh_database, scribe_role, "scribe_first")
        assert await _trgm_schema(fresh_database) == "scribe_first"
        before = await _snapshot(fresh_database, "scribe_first")
        await _start_as(fresh_database, scribe_role, "scribe_first")
        assert await _snapshot(fresh_database, "scribe_first") == before

        # A second schema cannot reach the extension, and the start says so.
        with pytest.raises(asyncpg.UndefinedObjectError, match="gin_trgm_ops"):
            await _start_as(fresh_database, scribe_role, "scribe_second")

    asyncio.run(run())


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.regression
def test_database_without_public_schema_starts(
    fresh_database: str, scribe_role: str
) -> None:
    async def run() -> None:
        await _execute_once(fresh_database, "DROP SCHEMA public CASCADE;")

        await _start_as(fresh_database, scribe_role, "scribe_first")
        assert await _trgm_schema(fresh_database) == "scribe_first"
        before = await _snapshot(fresh_database, "scribe_first")
        await _start_as(fresh_database, scribe_role, "scribe_first")
        assert await _snapshot(fresh_database, "scribe_first") == before

    asyncio.run(run())


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.regression
def test_bootstrap_script_without_public_schema(
    fresh_database: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        await _execute_once(fresh_database, "DROP SCHEMA public CASCADE;")
        await _run_bootstrap_script(fresh_database, "scribe", tmp_path, monkeypatch)
        assert await _trgm_schema(fresh_database) == "scribe"

    asyncio.run(run())


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.regression
def test_bootstrap_script_places_pg_trgm_for_the_application_role(
    fresh_database: str,
    scribe_role: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        # The script connects as a superuser; the application role may not use public.
        await _execute_once(fresh_database, "REVOKE ALL ON SCHEMA public FROM PUBLIC;")
        await _run_bootstrap_script(
            fresh_database, "scribe", tmp_path, monkeypatch, app_user=scribe_role
        )
        assert await _public_privileges(fresh_database, scribe_role) == (False, False)
        assert await _trgm_schema(fresh_database) == "scribe"

        await _start_as(fresh_database, scribe_role, "scribe")
        assert await _trgm_schema(fresh_database) == "scribe"

    asyncio.run(run())


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.regression
def test_role_with_usage_but_no_create_on_public_uses_public(
    fresh_database: str, scribe_role: str
) -> None:
    async def run() -> None:
        await _execute_once(
            fresh_database,
            "REVOKE CREATE ON SCHEMA public FROM PUBLIC;"
            "GRANT USAGE ON SCHEMA public TO PUBLIC;",
        )
        assert await _public_privileges(fresh_database, scribe_role) == (True, False)

        await _start_as(fresh_database, scribe_role, "scribe_first")
        assert await _trgm_schema(fresh_database) == "public"

    asyncio.run(run())


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.regression
def test_failed_start_leaves_no_pg_trgm_where_the_role_cannot_use_it(
    fresh_database: str, scribe_role: str
) -> None:
    async def run() -> None:
        # Neither public nor the existing Scribe schema is usable by the role.
        await _execute_once(
            fresh_database,
            "REVOKE ALL ON SCHEMA public FROM PUBLIC; CREATE SCHEMA scribe_closed;",
        )
        with pytest.raises(asyncpg.PostgresError):
            await _start_as(fresh_database, scribe_role, "scribe_closed")
        assert await _trgm_schema(fresh_database) is None

    asyncio.run(run())


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.regression
def test_moving_pg_trgm_to_public_lets_a_second_schema_start(
    fresh_database: str, scribe_role: str
) -> None:
    doc = (REPO_ROOT / "docs/INSTALL_AND_BOOTSTRAP.md").read_text(encoding="utf-8")
    assert _MOVE_PG_TRGM_SQL in doc

    async def search(schema_name: str) -> float:
        conn = await _connect_as(fresh_database, scribe_role, schema_name)
        try:
            await conn.execute(
                "INSERT INTO document_sections (project_root, file_path, content, file_hash) "
                "VALUES ('/trgm', 'note.md', 'trigram search note', 'h')"
            )
            return await conn.fetchval(
                "SELECT similarity(content, $1) FROM document_sections "
                "WHERE content % $1",
                "trigram search",
            )
        finally:
            await conn.close()

    async def run() -> None:
        await _execute_once(
            fresh_database,
            f'CREATE SCHEMA scribe_first AUTHORIZATION "{scribe_role}";'
            "CREATE EXTENSION pg_trgm WITH SCHEMA scribe_first;",
        )
        await _start_as(fresh_database, scribe_role, "scribe_first")
        with pytest.raises(asyncpg.UndefinedObjectError, match="gin_trgm_ops"):
            await _start_as(fresh_database, scribe_role, "scribe_second")

        # The documented command, run by the superuser.
        await _execute_once(fresh_database, _MOVE_PG_TRGM_SQL)

        for schema_name in ("scribe_first", "scribe_second"):
            await _start_as(fresh_database, scribe_role, schema_name)
            assert await search(schema_name) > 0.3
        assert await _trgm_schema(fresh_database) == "public"

    asyncio.run(run())


# --- the log entry of a tool call ---------------------------------------------
#
# record_tool_call_sync writes on its own connection for every tool call. It must
# not repeat the schema bootstrap once the storage instance has its schema.

_SESSION_ID = "telemetry-session"


@pytest.fixture
def telemetry_schema():
    """A schema name of its own in the test database, dropped afterwards."""
    dsn = os.getenv("SCRIBE_TEST_POSTGRES_URL")
    if not dsn:
        pytest.skip("Set SCRIBE_TEST_POSTGRES_URL to run the live telemetry writes")
    schema_name = f"scribe_telemetry_{uuid.uuid4().hex[:10]}"
    yield dsn, schema_name
    asyncio.run(_execute_once(dsn, f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE;'))


@pytest.fixture
def bootstraps(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Schemas the entry path bootstrapped. The real bootstrap still runs."""
    calls: list[str] = []
    real = postgres_module.ensure_schema_on_connection

    async def recording(**kwargs: object) -> None:
        calls.append(str(kwargs["schema_name"]))
        await real(**kwargs)

    monkeypatch.setattr(postgres_module, "ensure_schema_on_connection", recording)
    return calls


@pytest.fixture
def entry_warnings(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    messages: list[str] = []
    monkeypatch.setattr(
        postgres_module.LOGGER,
        "warning",
        lambda message, *args, **_kwargs: messages.append(message % args),
    )
    return messages


async def _ready_storage(dsn: str, schema_name: str) -> PostgresStorage:
    storage = PostgresStorage(dsn, schema_name=schema_name)
    await storage.setup()
    await storage.upsert_session(
        session_id=_SESSION_ID, repo_root="/fixture/telemetry", mode="project"
    )
    return storage


async def _write_entry(storage: PostgresStorage, session_id: str = _SESSION_ID) -> None:
    await asyncio.to_thread(
        storage.record_tool_call_sync, session_id=session_id, tool_name="probe"
    )


async def _entry_count(dsn: str, schema_name: str) -> int:
    conn = await asyncpg.connect(dsn)
    try:
        return await conn.fetchval(f'SELECT count(*) FROM "{schema_name}".tool_calls')
    finally:
        await conn.close()


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.regression
@pytest.mark.parametrize("held", ["bootstrap_lock", "session_projects_reader"])
def test_entry_on_a_ready_storage_waits_for_no_schema_lock(
    telemetry_schema: tuple[str, str], bootstraps: list[str], held: str
) -> None:
    dsn, schema_name = telemetry_schema

    async def run() -> None:
        storage = await _ready_storage(dsn, schema_name)
        holder = await asyncpg.connect(dsn)
        try:
            if held == "bootstrap_lock":
                await holder.execute(
                    "SELECT pg_advisory_lock(hashtext($1));",
                    schema_mod._bootstrap_lock_key(schema_name),
                )
            else:
                await holder.execute("BEGIN")
                await holder.fetch(f'SELECT * FROM "{schema_name}".session_projects')
            entry = asyncio.create_task(_write_entry(storage))
            try:
                done, _ = await asyncio.wait({entry}, timeout=10)
                written = await _entry_count(dsn, schema_name) if done else 0
            finally:
                # Closing releases the lock or the read, so a blocked entry ends.
                await holder.close()
                await entry
            assert done, "the entry waited for the held lock"
            assert written == 1
            assert bootstraps == []
        finally:
            await storage.close()

    asyncio.run(run())


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.regression
def test_entries_at_once_on_a_ready_storage_are_all_written(
    telemetry_schema: tuple[str, str], bootstraps: list[str]
) -> None:
    dsn, schema_name = telemetry_schema

    async def run() -> None:
        storage = await _ready_storage(dsn, schema_name)
        try:
            await asyncio.gather(*(_write_entry(storage) for _ in range(32)))
            assert await _entry_count(dsn, schema_name) == 32
            assert bootstraps == []
        finally:
            await storage.close()

    asyncio.run(run())


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.regression
def test_storage_that_was_not_set_up_bootstraps_for_its_first_entry_only(
    telemetry_schema: tuple[str, str], bootstraps: list[str]
) -> None:
    dsn, schema_name = telemetry_schema

    async def run() -> None:
        other = await _ready_storage(dsn, schema_name)
        try:
            storage = PostgresStorage(dsn, schema_name=schema_name)
            await _write_entry(storage)
            await _write_entry(storage)
            assert await _entry_count(dsn, schema_name) == 2
            assert bootstraps == [schema_name]
        finally:
            await other.close()

    asyncio.run(run())


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.regression
def test_entry_before_the_schema_exists_builds_it_and_is_refused_with_a_warning(
    telemetry_schema: tuple[str, str], entry_warnings: list[str]
) -> None:
    dsn, schema_name = telemetry_schema

    async def run() -> None:
        # No session row can exist yet, so the insert itself is refused.
        await _write_entry(PostgresStorage(dsn, schema_name=schema_name))
        assert await _entry_count(dsn, schema_name) == 0

    asyncio.run(run())
    assert any("SQL tool logging failed" in message for message in entry_warnings)


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.regression
def test_entry_after_its_table_was_dropped_is_still_written(
    telemetry_schema: tuple[str, str],
) -> None:
    dsn, schema_name = telemetry_schema

    async def run() -> None:
        storage = await _ready_storage(dsn, schema_name)
        try:
            await _execute_once(dsn, f'DROP TABLE "{schema_name}".tool_calls;')
            await _write_entry(storage)
            assert await _entry_count(dsn, schema_name) == 1
        finally:
            await storage.close()

    asyncio.run(run())


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.regression
def test_entry_after_the_schema_was_dropped_builds_it_again_without_failing(
    telemetry_schema: tuple[str, str], entry_warnings: list[str]
) -> None:
    dsn, schema_name = telemetry_schema

    async def run() -> None:
        storage = await _ready_storage(dsn, schema_name)
        try:
            await _execute_once(dsn, f'DROP SCHEMA "{schema_name}" CASCADE;')
            # The session went with the schema, so this entry has no parent row.
            await _write_entry(storage)
            assert await _entry_count(dsn, schema_name) == 0
        finally:
            await storage.close()

    asyncio.run(run())
    assert any("SQL tool logging failed" in message for message in entry_warnings)


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.regression
def test_refused_entry_warns_and_does_not_bootstrap(
    telemetry_schema: tuple[str, str],
    bootstraps: list[str],
    entry_warnings: list[str],
) -> None:
    dsn, schema_name = telemetry_schema

    async def run() -> None:
        storage = await _ready_storage(dsn, schema_name)
        try:
            await _write_entry(storage, session_id="no-such-session")
            assert await _entry_count(dsn, schema_name) == 0
            assert bootstraps == []
        finally:
            await storage.close()

    asyncio.run(run())
    assert any("SQL tool logging failed" in message for message in entry_warnings)

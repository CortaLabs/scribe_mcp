from __future__ import annotations

import asyncio
import hashlib
import os
import uuid
from contextlib import asynccontextmanager
from dataclasses import FrozenInstanceError, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import get_type_hints
from unittest.mock import AsyncMock

import asyncpg
import httpx
import pytest
import pytest_asyncio
from starlette.applications import Starlette
from starlette.routing import Route

import scribe_mcp.server as server_module
import scribe_mcp.server_sse as sse_module
from integration.storage.conftest import _create_test_database, _drop_test_database, _replace_db_name
from scribe_mcp.storage.base import ConflictError
from scribe_mcp.storage.models import SessionBindingRecordV2
from scribe_mcp.storage.postgres import PostgresStorage
from scribe_mcp.storage.remote import RemoteStorageBackend
from scribe_mcp.storage.sqlite import SQLiteStorage


def _sid(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


@pytest.mark.core
@pytest.mark.regression
def test_session_binding_record_v2_contract() -> None:
    updated_at = datetime.now(timezone.utc)
    valid = {
        "caller_session_key_hash": "a" * 64,
        "project_key": "pk_example",
        "project_name": "example",
        "canonical_repo_root": "/tmp/example",
        "binding_generation": 1,
        "updated_at": updated_at,
    }

    record = SessionBindingRecordV2(**valid)

    assert tuple(field.name for field in fields(record)) == (
        "caller_session_key_hash",
        "project_key",
        "project_name",
        "canonical_repo_root",
        "binding_generation",
        "updated_at",
    )
    assert get_type_hints(SessionBindingRecordV2) == {
        "caller_session_key_hash": str,
        "project_key": str,
        "project_name": str,
        "canonical_repo_root": str,
        "binding_generation": int,
        "updated_at": datetime,
    }
    assert record.updated_at is updated_at
    with pytest.raises(FrozenInstanceError):
        setattr(record, "project_name", "other")

    for invalid_generation in (0, -1, True):
        with pytest.raises(ValueError, match="binding_generation must be a positive integer"):
            SessionBindingRecordV2(**{**valid, "binding_generation": invalid_generation})

    with pytest.raises(ValueError, match="updated_at must be timezone-aware"):
        SessionBindingRecordV2(**{**valid, "updated_at": datetime.now()})

    for field_name in ("project_key", "project_name", "canonical_repo_root"):
        for invalid_identity in ("", None, 123):
            with pytest.raises(ValueError, match=rf"{field_name} must be a non-empty string"):
                SessionBindingRecordV2(
                    **{**valid, field_name: invalid_identity}  # type: ignore[arg-type]
                )

    for malformed_digest in ("", "a" * 63, "a" * 65, "A" * 64, "z" * 64, None, 123):
        with pytest.raises((TypeError, ValueError)):
            SessionBindingRecordV2(
                **{**valid, "caller_session_key_hash": malformed_digest}  # type: ignore[arg-type]
            )


@pytest_asyncio.fixture
async def sqlite_storage(tmp_path: Path):
    storage = SQLiteStorage(tmp_path / "p31_storage.sqlite3")
    await storage.setup()
    try:
        yield storage
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_sqlite_session_linkage_invariants(sqlite_storage: SQLiteStorage, test_agent) -> None:
    session_primary = _sid("sqlite_p31_primary")
    session_collision = _sid("sqlite_p31_collision")
    transport = _sid("sqlite_transport")

    await sqlite_storage.upsert_session(
        session_id=session_primary,
        transport_session_id=transport,
        agent_id=test_agent,
        repo_root="/tmp/sqlite",
        mode="project",
    )

    target = await sqlite_storage.upsert_project(
        name=_sid("sqlite_target"), repo_root="/tmp/sqlite",
        progress_log_path="/tmp/sqlite/PROGRESS_LOG.md")
    with pytest.raises(ConflictError, match="unknown session_id"):
        await sqlite_storage.set_session_project(_sid("sqlite_missing"), target.project_key)
    assert callable(getattr(sqlite_storage, "clear_session_project", None)), (
        "Frozen contract absent: SQLiteStorage.clear_session_project")
    with pytest.raises(ConflictError, match="unknown session_id"):
        await sqlite_storage.clear_session_project(_sid("sqlite_missing"))

    with pytest.raises(ConflictError, match="transport_session_id collision"):
        await sqlite_storage.upsert_session(
            session_id=session_collision,
            transport_session_id=transport,
            agent_id=test_agent,
            repo_root="/tmp/sqlite",
            mode="project",
        )

    # get_session_by_transport only resolves sessions with a live
    # agent_sessions linkage (hardened contract), so create it first.
    await sqlite_storage.upsert_agent_session(test_agent, session_primary, None)

    resolved = await sqlite_storage.get_session_by_transport(transport)
    assert resolved is not None
    assert resolved["session_id"] == session_primary


@pytest_asyncio.fixture
async def postgres_storage():
    dsn = os.getenv("SCRIBE_TEST_POSTGRES_URL")
    if not dsn:
        pytest.skip("Set SCRIBE_TEST_POSTGRES_URL to run Postgres storage invariants")
    storage = PostgresStorage(dsn)
    await storage.setup()
    try:
        yield storage
    finally:
        await storage.close()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_postgres_session_linkage_invariants(postgres_storage: PostgresStorage, test_agent) -> None:
    session_primary = _sid("postgres_p31_primary")
    session_collision = _sid("postgres_p31_collision")
    transport = _sid("postgres_transport")

    await postgres_storage.upsert_session(
        session_id=session_primary,
        transport_session_id=transport,
        agent_id=test_agent,
        repo_root="/tmp/postgres",
        mode="project",
    )
    await postgres_storage._execute(
        "DELETE FROM agent_sessions WHERE session_id = $1;",
        session_primary,
    )
    assert await postgres_storage.fetch_agent_session(session_primary) is None

    target = await postgres_storage.upsert_project(
        name=_sid("postgres_target"), repo_root="/tmp/postgres",
        progress_log_path="/tmp/postgres/PROGRESS_LOG.md")
    with pytest.raises(ConflictError, match="unknown session_id"):
        await postgres_storage.set_session_project(_sid("postgres_missing"), target.project_key)
    assert callable(getattr(postgres_storage, "clear_session_project", None)), (
        "Frozen contract absent: PostgresStorage.clear_session_project")
    with pytest.raises(ConflictError, match="unknown session_id"):
        await postgres_storage.clear_session_project(_sid("postgres_missing"))

    with pytest.raises(ConflictError, match="transport_session_id collision"):
        await postgres_storage.upsert_session(
            session_id=session_collision,
            transport_session_id=transport,
            agent_id=test_agent,
            repo_root="/tmp/postgres",
            mode="project",
        )

    resolved = await postgres_storage.get_session_by_transport(transport)
    assert resolved is not None
    assert resolved["session_id"] == session_primary


# -- PostgreSQL session binding: set, get, clear --------------------------------
#
# Every test below runs in its own database, because several of them install
# triggers or hold table locks.


class _Bound:
    """A disposable database with one session and three projects."""

    def __init__(self, storage, dsn, agent, alpha, beta, twin):
        self.storage, self.dsn, self.agent = storage, dsn, agent
        self.alpha, self.beta = alpha, beta  # both in the session's root
        self.twin = twin  # alpha's name, another root
        self.sid = _sid("postgres_binding")

    async def add_session(self, session_id, repo_root=None):
        await self.storage.upsert_session(
            session_id=session_id, agent_id=self.agent,
            repo_root=repo_root or self.alpha.repo_root, mode="project")
        return session_id

    @asynccontextmanager
    async def connection(self):
        # The same search path as the storage's own pool: its tables are not in public.
        conn = await asyncpg.connect(
            self.dsn, server_settings={"search_path": f"{self.storage.schema_name},public"})
        try:
            yield conn
        finally:
            await conn.close()

    async def sql(self, statement, *params):
        async with self.connection() as conn:
            await conn.execute(statement, *params)

    async def row(self, session_id=None):
        async with self.connection() as conn:
            row = await conn.fetchrow(
                "SELECT xmin::text AS xmin, * FROM session_projects WHERE session_id = $1;",
                session_id or self.sid)
        return None if row is None else dict(row)

    async def snapshot(self, skip=()):
        """All rows of all tables; xmin and ctid also expose same-value writes."""
        async with self.connection() as conn:
            tables = await conn.fetch(
                "SELECT tablename FROM pg_tables WHERE schemaname = $1;", self.storage._schema_name)
            result = {}
            for table in (entry["tablename"] for entry in tables):
                if table not in skip:
                    rows = await conn.fetch(
                        f'SELECT xmin::text, ctid::text, to_jsonb(t)::text FROM "{table}" AS t;')
                    result[table] = sorted(tuple(row) for row in rows)
        return result

    async def assert_refused(self, call, session_id=None):
        """The call raises ConflictError, changes nothing and keeps the id private."""
        before = await self.snapshot()
        with pytest.raises(ConflictError) as refused:
            await call
        assert (session_id or self.sid) not in str(refused.value)
        assert await self.snapshot() == before

    @asynccontextmanager
    async def trigger(self, name, body, event="INSERT OR UPDATE"):
        """A test-owned BEFORE trigger; triggers fire in the order of their names."""
        await self.sql(
            f"CREATE FUNCTION test_binding_fault() RETURNS trigger LANGUAGE plpgsql "
            f"AS $$ BEGIN {body} RETURN NEW; END $$;")
        await self.sql(
            f'CREATE TRIGGER "{name}" BEFORE {event} ON session_projects '
            "FOR EACH ROW EXECUTE FUNCTION test_binding_fault();")
        try:
            yield
        finally:
            await self.sql(f'DROP TRIGGER "{name}" ON session_projects;')
            await self.sql("DROP FUNCTION test_binding_fault();")


@pytest_asyncio.fixture
async def bound(tmp_path: Path, test_agent):
    base_dsn = os.getenv("SCRIBE_TEST_POSTGRES_URL")
    if not base_dsn:
        pytest.skip("Set SCRIBE_TEST_POSTGRES_URL to run Postgres storage invariants")
    admin_dsn = os.getenv("SCRIBE_TEST_POSTGRES_ADMIN_URL", _replace_db_name(base_dsn, "postgres"))
    database = f"scribe_binding_{uuid.uuid4().hex[:12]}"
    dsn = await _create_test_database(base_dsn, admin_dsn, database)
    storage = PostgresStorage(dsn)
    try:
        await storage.setup()
        projects = []
        for root, name in (("root_a", "alpha"), ("root_a", "beta"), ("root_b", "alpha")):
            path = tmp_path / root
            path.mkdir(exist_ok=True)
            projects.append(await storage.upsert_project(
                name=name, repo_root=str(path), progress_log_path=str(path / f"{name}.md")))
        context = _Bound(storage, dsn, test_agent, *projects)
        await context.add_session(context.sid)
        yield context
    finally:
        await storage.close()
        await _drop_test_database(admin_dsn, database)


def _assert_tombstone(row, generation):
    assert (row["project_name"], row["project_key"]) == (None, None)
    assert (row["binding_state"], row["binding_state_reason"]) == ("unresolved", "project_name_absent")
    assert row["binding_generation"] == generation


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.asyncio
async def test_postgres_binding_first_bind_noop_and_change(bound: _Bound) -> None:
    store, sid = bound.storage, bound.sid

    first = await store.set_session_project(sid, bound.alpha.project_key)
    row = await bound.row()
    assert first == SessionBindingRecordV2(
        caller_session_key_hash=hashlib.sha256(sid.encode()).hexdigest(),
        project_key=bound.alpha.project_key,
        project_name="alpha",
        canonical_repo_root=bound.alpha.repo_root,
        binding_generation=1,
        updated_at=row["updated_at"],
    )
    assert await store.get_session_project(sid) == first

    before = await bound.snapshot()
    for expected in (None, 1):
        assert await store.set_session_project(sid, bound.alpha.project_key, expected) == first
        assert await bound.snapshot() == before

    changed = await store.set_session_project(sid, bound.beta.project_key, 1)
    assert (changed.project_key, changed.project_name, changed.binding_generation) == (
        bound.beta.project_key, "beta", 2)
    assert changed.updated_at > first.updated_at
    assert await store.get_session_project(sid) == changed

    # Same agent, another session: isolated by session id, and expectation 0 binds first.
    sibling = await bound.add_session(_sid("postgres_sibling"))
    other = await store.set_session_project(sibling, bound.alpha.project_key, 0)
    assert other.binding_generation == 1
    assert await store.get_session_project(sid) == changed
    assert await store.get_session_project(sibling) == other


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.asyncio
async def test_postgres_binding_expectation_is_checked_before_writes_and_noops(bound: _Bound) -> None:
    store, sid = bound.storage, bound.sid

    for expected in (1, -1):
        await bound.assert_refused(store.set_session_project(sid, bound.alpha.project_key, expected))
        await bound.assert_refused(store.clear_session_project(sid, expected))
    before = await bound.snapshot()
    for expected in (None, 0):
        assert await store.clear_session_project(sid, expected) is None
    assert await bound.snapshot() == before

    await store.set_session_project(sid, bound.alpha.project_key)
    for expected in (0, -1, 2):
        # The same target would be a no-op, the other one a write.
        for target in (bound.alpha, bound.beta):
            await bound.assert_refused(store.set_session_project(sid, target.project_key, expected))
        await bound.assert_refused(store.clear_session_project(sid, expected))

    # A session that is deleted and created again starts a new row at generation 1.
    await bound.sql("DELETE FROM scribe_sessions WHERE session_id = $1;", sid)
    await bound.add_session(sid)
    assert (await store.set_session_project(sid, bound.alpha.project_key)).binding_generation == 1


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.asyncio
async def test_postgres_binding_rebind_leaves_other_sessions_rows_alone(bound: _Bound) -> None:
    store, sid = bound.storage, bound.sid
    sibling = await bound.add_session(_sid("postgres_sibling"))
    await store.set_session_project(sibling, bound.alpha.project_key)
    await store.set_session_project(sid, bound.alpha.project_key)
    sibling_row = await bound.row(sibling)

    await store.set_session_project(sid, bound.beta.project_key)

    assert await bound.row(sibling) == sibling_row


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.asyncio
async def test_postgres_binding_clear_without_expectation_clears_a_live_binding(bound: _Bound) -> None:
    store, sid = bound.storage, bound.sid
    await store.set_session_project(sid, bound.alpha.project_key)

    assert await store.clear_session_project(sid) is None

    _assert_tombstone(await bound.row(), 2)


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.asyncio
async def test_postgres_binding_clear_keeps_tombstone_and_touches_nothing_else(bound: _Bound) -> None:
    store, sid = bound.storage, bound.sid
    sibling = await bound.add_session(_sid("postgres_sibling"))
    await store.set_session_project(sibling, bound.alpha.project_key)
    first = await store.set_session_project(sid, bound.alpha.project_key)
    sibling_row = await bound.row(sibling)
    others = await bound.snapshot(skip=("session_projects",))

    assert await store.clear_session_project(sid, 1) is None

    tombstone = await bound.row()
    _assert_tombstone(tombstone, 2)
    assert tombstone["updated_at"] > first.updated_at
    assert await store.get_session_project(sid) is None
    assert await bound.row(sibling) == sibling_row
    assert await bound.snapshot(skip=("session_projects",)) == others

    before = await bound.snapshot()
    for expected in (None, 2):
        assert await store.clear_session_project(sid, expected) is None
        assert await bound.snapshot() == before
    for expected in (0, 1, -1):
        await bound.assert_refused(store.clear_session_project(sid, expected))
    for expected in (0, 1):
        await bound.assert_refused(store.set_session_project(sid, bound.alpha.project_key, expected))

    rebound = await store.set_session_project(sid, bound.alpha.project_key, 2)
    assert rebound.binding_generation == 3
    await bound.assert_refused(store.clear_session_project(sid, 1))


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.asyncio
async def test_postgres_binding_unresolved_row_counts_for_the_expectation(bound: _Bound) -> None:
    store, sid = bound.storage, bound.sid
    insert = "INSERT INTO session_projects (session_id, project_name) VALUES ($1, 'missing');"
    await bound.sql(insert, sid)
    assert await store.get_session_project(sid) is None
    await bound.assert_refused(store.set_session_project(sid, bound.alpha.project_key, 0))
    await bound.assert_refused(store.clear_session_project(sid, 0))

    assert await store.clear_session_project(sid, 1) is None
    _assert_tombstone(await bound.row(), 2)

    other = await bound.add_session(_sid("postgres_unresolved"))
    await bound.sql(insert, other)
    assert (await store.set_session_project(other, bound.alpha.project_key, 1)).binding_generation == 2


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.asyncio
async def test_postgres_binding_key_selects_same_named_project_after_root_change(bound: _Bound) -> None:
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


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.asyncio
@pytest.mark.parametrize("elsewhere", [False, True], ids=["same_root", "other_root"])
async def test_postgres_binding_new_spelling_of_the_project_is_the_same_target(
    bound: _Bound, elsewhere
) -> None:
    store, sid, key = bound.storage, bound.sid, bound.alpha.project_key
    if elsewhere:
        await bound.add_session(sid, repo_root=bound.twin.repo_root)
    first = await store.set_session_project(sid, key)

    # The key is built from the normalized name, so only the stored spelling changes.
    renamed = await store.upsert_project(
        name="Alpha", repo_root=bound.alpha.repo_root,
        progress_log_path=bound.alpha.progress_log_path)
    assert (renamed.project_key, renamed.name) == (key, "Alpha")

    before = await bound.snapshot()
    for expected in (None, 1):
        assert await store.set_session_project(sid, key, expected) == first
        assert await bound.snapshot() == before
    assert await store.get_session_project(sid) == first

    await store.clear_session_project(sid, 1)
    rebound = await store.set_session_project(sid, key, 2)
    assert (rebound.project_name, rebound.binding_generation) == ("Alpha", 3)
    assert await store.get_session_project(sid) == rebound


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.asyncio
async def test_postgres_binding_refuses_unknown_session_and_key(bound: _Bound) -> None:
    store, sid = bound.storage, bound.sid
    missing = _sid("postgres_missing")
    await bound.assert_refused(store.set_session_project(missing, bound.alpha.project_key), missing)
    await bound.assert_refused(store.clear_session_project(missing), missing)
    await bound.assert_refused(store.clear_session_project(missing, 0), missing)

    for key in (None, "", "missing-project-key", "alpha"):
        await bound.assert_refused(store.set_session_project(sid, key))
    await store.set_session_project(sid, bound.alpha.project_key)
    for key in (None, "", "missing-project-key", "beta"):
        await bound.assert_refused(store.set_session_project(sid, key, 1))


# Trigger names starting with "000" run before the classifier, "zzz" after it.
_READBACK_FAULTS = {
    "unresolved": ("000_fault", "NEW.project_key := 'missing-project-key';"),
    "another_key": ("000_fault", "SELECT name, project_key INTO NEW.project_name, NEW.project_key "
                                 "FROM scribe_projects WHERE name = 'beta';"),
    # Only the key differs: the other project carries the requested name.
    "another_key_same_name": ("000_fault", "SELECT project_key INTO NEW.project_key FROM scribe_projects "
                                           "WHERE name = NEW.project_name AND project_key <> NEW.project_key;"),
    "another_name": ("zzz_fault", "NEW.project_name := 'beta';"),
}


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.asyncio
@pytest.mark.parametrize("existing", [False, True], ids=["first_bind", "rebind"])
@pytest.mark.parametrize("fault", sorted(_READBACK_FAULTS))
async def test_postgres_binding_refused_readback_rolls_back(bound: _Bound, fault, existing) -> None:
    store, sid = bound.storage, bound.sid
    if existing:
        await store.set_session_project(sid, bound.alpha.project_key)

    async with bound.trigger(*_READBACK_FAULTS[fault]):
        await bound.assert_refused(store.set_session_project(sid, bound.twin.project_key))

    record = await store.set_session_project(sid, bound.twin.project_key)
    assert record.binding_generation == (2 if existing else 1)


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [
    "NEW.binding_state_reason := 'something_else';",
    "NEW.project_name := 'alpha';",
], ids=["another_reason", "name_put_back"])
async def test_postgres_binding_clear_refuses_a_row_that_is_not_the_tombstone(
    bound: _Bound, fault
) -> None:
    store, sid = bound.storage, bound.sid
    record = await store.set_session_project(sid, bound.alpha.project_key)

    async with bound.trigger("zzz_fault", fault):
        await bound.assert_refused(store.clear_session_project(sid))

    assert await store.get_session_project(sid) == record


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.asyncio
async def test_postgres_binding_rebind_does_not_take_values_from_a_proposed_insert(bound: _Bound) -> None:
    store, sid = bound.storage, bound.sid
    await store.set_session_project(sid, bound.alpha.project_key)

    # An insert trigger shapes EXCLUDED; a rebind must write its own key all the same.
    async with bound.trigger("000_fault", "NEW.project_key := NULL;", event="INSERT"):
        record = await store.set_session_project(sid, bound.twin.project_key, 1)

    assert (record.project_key, record.binding_generation) == (bound.twin.project_key, 2)


async def _wait_for_blocked(conn, count, calls):
    """Wait until that many backends of this database are waiting for a lock."""
    for _ in range(500):
        blocked = await conn.fetchval(
            "SELECT count(*) FROM pg_stat_activity "
            "WHERE datname = current_database() AND wait_event_type = 'Lock';")
        if blocked >= count:
            return
        assert not any(call.done() for call in calls), "a call finished instead of waiting"
        await asyncio.sleep(0.02)
    pytest.fail("the calls never waited for the lock")


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.asyncio
@pytest.mark.parametrize("existing", [False, True], ids=["no_row_yet", "existing_row"])
async def test_postgres_binding_same_expectation_at_once_succeeds_once(bound: _Bound, existing) -> None:
    store, sid = bound.storage, bound.sid
    expected = 0
    if existing:
        expected = (await store.set_session_project(sid, bound.twin.project_key)).binding_generation

    async with bound.connection() as holder, bound.connection() as probe:
        async with holder.transaction():
            # Lets both calls read, then stops whichever tries to write.
            await holder.execute("LOCK TABLE session_projects IN SHARE MODE;")
            calls = [
                asyncio.create_task(store.set_session_project(sid, target.project_key, expected))
                for target in (bound.alpha, bound.beta)
            ]
            await _wait_for_blocked(probe, 2, calls)

            # The writer holds the session row and its target project row.
            for query, param in (
                ("SELECT 1 FROM scribe_sessions WHERE session_id = $1 FOR SHARE NOWAIT;", sid),
                ("SELECT 1 FROM scribe_projects WHERE project_key = ANY($1) FOR NO KEY UPDATE NOWAIT;",
                 [bound.alpha.project_key, bound.beta.project_key]),
            ):
                with pytest.raises(asyncpg.LockNotAvailableError):
                    await probe.fetch(query, param)
        results = await asyncio.gather(*calls, return_exceptions=True)

    winners = [result for result in results if isinstance(result, SessionBindingRecordV2)]
    losers = [result for result in results if isinstance(result, ConflictError)]
    assert (len(winners), len(losers)) == (1, 1), results
    assert sid not in str(losers[0])
    assert winners[0].binding_generation == expected + 1
    assert await store.get_session_project(sid) == winners[0]


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["set", "clear"])
async def test_postgres_binding_waits_for_a_writer_of_the_binding_row(bound: _Bound, operation) -> None:
    """Writers such as project deletion change the row without locking the session."""
    store, sid = bound.storage, bound.sid
    await store.set_session_project(sid, bound.alpha.project_key)

    async with bound.connection() as writer, bound.connection() as probe:
        async with writer.transaction():
            await writer.execute(
                "UPDATE session_projects SET project_name = NULL WHERE session_id = $1;", sid)
            call = asyncio.create_task(
                store.set_session_project(sid, bound.beta.project_key, 1) if operation == "set"
                else store.clear_session_project(sid, 1))
            await _wait_for_blocked(probe, 1, [call])
        with pytest.raises(ConflictError):
            await call

    _assert_tombstone(await bound.row(), 2)


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.asyncio
async def test_postgres_binding_waits_for_a_deletion_of_the_target(bound: _Bound) -> None:
    store, sid = bound.storage, bound.sid

    async with bound.connection() as deleter, bound.connection() as probe:
        async with deleter.transaction():
            await deleter.execute(
                "DELETE FROM scribe_projects WHERE project_key = $1;", bound.beta.project_key)
            call = asyncio.create_task(store.set_session_project(sid, bound.beta.project_key))
            await _wait_for_blocked(probe, 1, [call])
        with pytest.raises(ConflictError):
            await call

    assert await bound.row() is None


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.asyncio
async def test_postgres_binding_repeated_bind_can_deadlock_with_deletion_of_the_target(
    bound: _Bound,
) -> None:
    """Known limit of the lock order: PostgreSQL aborts one of the two sides."""
    store, sid = bound.storage, bound.sid
    record = await store.set_session_project(sid, bound.alpha.project_key)

    async with bound.connection() as deleter, bound.connection() as probe:
        transaction = deleter.transaction()
        await transaction.start()
        await deleter.execute(
            "DELETE FROM scribe_projects WHERE project_key = $1;", bound.alpha.project_key)
        call = asyncio.create_task(store.set_session_project(sid, bound.alpha.project_key, 1))
        await _wait_for_blocked(probe, 1, [call])
        try:
            # What project deletion does next: change the rows bound to the project.
            await deleter.execute(
                "UPDATE session_projects SET project_name = NULL WHERE session_id = $1;", sid)
        except asyncpg.DeadlockDetectedError:
            await transaction.rollback()
            deleted = False
        else:
            await transaction.commit()
            deleted = True
        (outcome,) = await asyncio.gather(call, return_exceptions=True)

    if deleted:  # the bind was aborted: the caller sees the raw PostgreSQL error
        assert isinstance(outcome, asyncpg.DeadlockDetectedError), outcome
        assert sid not in str(outcome)
        _assert_tombstone(await bound.row(), 2)
    else:  # the deletion was aborted: the repeated bind stays a no-op
        assert outcome == record


@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.asyncio
async def test_postgres_binding_remote_shape_works_through_the_rest_route(
    bound: _Bound, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, sid = bound.storage, bound.sid
    monkeypatch.setattr(server_module, "storage_backend", store)
    monkeypatch.setattr(server_module, "begin_transport_operation", AsyncMock(return_value="running"))
    monkeypatch.setattr(server_module, "end_transport_operation", AsyncMock())
    monkeypatch.setattr(sse_module, "_is_public_release_transport", lambda: False)
    app = Starlette(routes=[Route(
        "/api/v1/backend/{operation}", sse_module.handle_backend_operation, methods=["POST"])])

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://scribe.test"
    ) as client:

        async def call(operation, **body):
            return await client.post(f"/api/v1/backend/{operation}", json={"session_id": sid, **body})

        response = await call(
            "set_session_project", project_key=bound.alpha.project_key, expected_generation=None)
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

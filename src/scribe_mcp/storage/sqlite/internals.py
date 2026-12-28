"""Low-level SQLite connection/pool operations for SQLiteStorage."""

from __future__ import annotations

import asyncio
import logging
import os
import random
import re
import sqlite3
import threading
import time
from contextlib import asynccontextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, List, Optional, TypeVar

from scribe_mcp.storage.pool import SQLiteConnectionPool


def _normalise_sqlite_param(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return value


def _normalise_sqlite_params(params: tuple[Any, ...] | tuple) -> tuple[Any, ...]:
    return tuple(_normalise_sqlite_param(value) for value in params)

def _float_env(name: str, default: float, minimum: float) -> float:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return max(minimum, float(raw))
    except ValueError:
        return default


def _int_env(name: str, default: int, minimum: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


# Interactive defaults: prioritize responsiveness under contention while still retrying.
SQLITE_TIMEOUT_SECONDS = _float_env("SCRIBE_SQLITE_TIMEOUT_SECONDS", 5.0, 0.1)
SQLITE_BUSY_TIMEOUT_MS = _int_env("SCRIBE_SQLITE_BUSY_TIMEOUT_MS", 1000, 10)
SQLITE_LOCK_RETRIES = _int_env("SCRIBE_SQLITE_LOCK_RETRIES", 4, 0)
SQLITE_LOCK_RETRY_BASE_SECONDS = _float_env("SCRIBE_SQLITE_LOCK_RETRY_BASE_SECONDS", 0.02, 0.001)
SQLITE_LOCK_RETRY_MAX_SECONDS = _float_env("SCRIBE_SQLITE_LOCK_RETRY_MAX_SECONDS", 0.25, SQLITE_LOCK_RETRY_BASE_SECONDS)
SQLITE_JOURNAL_MODE = os.environ.get("SCRIBE_SQLITE_JOURNAL_MODE", "WAL")
SQLITE_SYNCHRONOUS = os.environ.get("SCRIBE_SQLITE_SYNCHRONOUS", "NORMAL")
SQLITE_TEMP_STORE = os.environ.get("SCRIBE_SQLITE_TEMP_STORE", "MEMORY")

logger = logging.getLogger(__name__)
T = TypeVar("T")

_SQL_LEADING_COMMENTS_RE = re.compile(r"^\s*(?:(?:--[^\n]*\n)|(?:/\*.*?\*/\s*))*", re.DOTALL)
_WRITE_SQL_KEYWORDS = {
    "INSERT",
    "UPDATE",
    "DELETE",
    "REPLACE",
    "CREATE",
    "ALTER",
    "DROP",
    "VACUUM",
    "REINDEX",
    "ANALYZE",
    "ATTACH",
    "DETACH",
    "PRAGMA",
    "BEGIN",
    "COMMIT",
    "ROLLBACK",
    "SAVEPOINT",
    "RELEASE",
}


def set_journal_mode(conn: sqlite3.Connection, mode: str, *, limit_seconds: float) -> None:
    """Set the journal mode, waiting out another connection that is writing.

    SQLite refuses the switch to WAL at once, without running the busy handler,
    while another connection holds the write lock, which happens when several
    processes start on a new file. busy_timeout cannot cover that, so the caller
    names the limit: the time it opens a connection with. A busy timeout is not
    that limit, because it may be set very low and is not consulted for this
    refusal.

    A file already in the mode does not wait, unless another program holds it
    exclusively. Then each attempt waits the busy timeout first and the lock
    error is retried up to limit_seconds, so the whole wait can run one busy
    wait past the limit.
    """
    deadline = time.monotonic() + limit_seconds
    delay = SQLITE_LOCK_RETRY_BASE_SECONDS
    while True:
        try:
            conn.execute(f"PRAGMA journal_mode = {mode};")
            return
        except sqlite3.OperationalError as exc:
            if not SQLiteInternals._is_locked_error(exc) or time.monotonic() >= deadline:
                raise
        # Jitter keeps processes that were refused together from retrying together.
        time.sleep(delay * random.uniform(0.5, 1.5))
        delay = min(SQLITE_LOCK_RETRY_MAX_SECONDS, delay * 2)


class SQLiteInternals:
    """Encapsulate low-level DB access helpers shared by SQLiteStorage."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path).expanduser()
        self.pool: Optional[SQLiteConnectionPool] = None
        # Serialize writers across all async threads to avoid SQLite write lock fights.
        self._write_gate = threading.Lock()

    @staticmethod
    async def _drain_bootstrap_io(task: asyncio.Task[T]) -> T:
        """Finish resource ownership transfer even after repeated cancellation."""
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
        return task.result()

    def _open_bootstrap_connection(self) -> sqlite3.Connection:
        conn = self.connect()
        try:
            # Opening a handle and setting journal_mode do not attach it to WAL.
            # Finish a schema read so this idle keeper prevents helper teardown.
            cursor = conn.execute("SELECT COUNT(*) FROM sqlite_master;")
            try:
                cursor.fetchone()
            except BaseException:
                try:
                    cursor.close()
                except BaseException:
                    logger.warning(
                        "Failed to close SQLite cursor after bootstrap activation failure",
                        exc_info=True,
                    )
                raise
            else:
                cursor.close()
        except BaseException:
            try:
                conn.close()
            except BaseException:
                logger.warning(
                    "Failed to close SQLite connection after bootstrap activation failure",
                    exc_info=True,
                )
            raise
        return conn

    @asynccontextmanager
    async def bootstrap_connection(self) -> AsyncIterator[None]:
        """Keep WAL open across bootstrap's otherwise independent connections.

        Helpers retain their own transactions and commits. Keeping one idle
        connection alive avoids last-connection teardown after every helper.
        It owns no transaction and is closed before initialization is ready.
        """
        opening = asyncio.create_task(asyncio.to_thread(self._open_bootstrap_connection))
        try:
            conn = await asyncio.shield(opening)
        except asyncio.CancelledError:
            try:
                conn = await self._drain_bootstrap_io(opening)
            except BaseException:
                pass  # Preserve cancellation if the interrupted open also failed.
            else:
                await self._drain_bootstrap_io(
                    asyncio.create_task(asyncio.to_thread(conn.close))
                )
            raise
        try:
            yield
        finally:
            closing = asyncio.create_task(asyncio.to_thread(conn.close))
            try:
                await asyncio.shield(closing)
            except asyncio.CancelledError:
                await self._drain_bootstrap_io(closing)
                raise

    async def setup(self, initialise_fn: Callable[[], Awaitable[None]]) -> None:
        await initialise_fn()
        self.pool = SQLiteConnectionPool(self.db_path, min_size=1, max_size=3)

    async def close(self) -> None:
        if self.pool:
            self.pool.close_all()
            self.pool = None

    async def execute(self, query: str, params: tuple[Any, ...]) -> None:
        await asyncio.to_thread(self.execute_sync, query, params)

    def execute_sync(self, query: str, params: tuple[Any, ...]) -> None:
        def _op() -> None:
            with self._write_gate:
                self._run_with_connection(
                    lambda conn: self._execute_write(conn, query, params)
                )

        self._with_lock_retry(_op, query=query, is_write=True)

    async def _run_transaction(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """Run a write transaction while retaining worker ownership on cancellation."""
        def _transaction(conn: sqlite3.Connection) -> T:
            try:
                conn.execute("BEGIN IMMEDIATE")
                result = fn(conn)
                conn.commit()
                return result
            except BaseException:
                conn.rollback()
                raise

        def _op() -> T:
            with self._write_gate:
                return self._run_with_connection(_transaction)

        worker = asyncio.create_task(asyncio.to_thread(
            self._with_lock_retry, _op, query="BEGIN IMMEDIATE", is_write=True,
        ))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            try:
                await self._drain_bootstrap_io(worker)
            except BaseException:
                pass  # Cleanup failure must not replace the caller's cancellation.
            raise

    async def execute_many(self, statements: List[str]) -> None:
        await asyncio.to_thread(self.execute_many_sync, statements)

    def execute_many_sync(self, statements: List[str]) -> None:
        def _op() -> None:
            with self._write_gate:
                self._run_with_connection(
                    lambda conn: self._execute_many_writes(conn, statements)
                )

        self._with_lock_retry(_op, query="; ".join(statements), is_write=True)

    async def fetchone(self, query: str, params: tuple[Any, ...]) -> Optional[sqlite3.Row]:
        return await asyncio.to_thread(self.fetchone_sync, query, params)

    def fetchone_sync(self, query: str, params: tuple[Any, ...]) -> Optional[sqlite3.Row]:
        is_write = self._is_write_query(query)

        def _op() -> Optional[sqlite3.Row]:
            if is_write:
                with self._write_gate:
                    return self._run_with_connection(
                        lambda conn: self._fetchone_write(conn, query, params)
                    )
            return self._run_with_connection(
                lambda conn: self._fetchone_read(conn, query, params)
            )

        return self._with_lock_retry(_op, query=query, is_write=is_write)

    async def fetchall(self, query: str, params: tuple[Any, ...] | tuple = ()) -> List[sqlite3.Row]:
        return await asyncio.to_thread(self.fetchall_sync, query, params)

    def fetchall_sync(self, query: str, params: tuple[Any, ...] | tuple = ()) -> List[sqlite3.Row]:
        is_write = self._is_write_query(query)

        def _op() -> List[sqlite3.Row]:
            if is_write:
                with self._write_gate:
                    return self._run_with_connection(
                        lambda conn: self._fetchall_write(conn, query, params)
                    )
            return self._run_with_connection(
                lambda conn: self._fetchall_read(conn, query, params)
            )

        return self._with_lock_retry(_op, query=query, is_write=is_write)

    def _run_with_connection(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        if self.pool:
            conn = self.pool.acquire()
            try:
                return fn(conn)
            except BaseException:
                # Constraint/statement failures can leave the transaction open.
                # Roll back before reuse so an idle pooled handle cannot retain
                # a writer lock or commit a failed batch on a later operation.
                try:
                    conn.rollback()
                except BaseException:
                    logger.warning("Failed to roll back pooled SQLite connection", exc_info=True)
                    try:
                        conn.close()  # Pool validation will discard this handle.
                    except BaseException:
                        logger.warning("Failed to close pooled SQLite connection", exc_info=True)
                raise
            finally:
                self.pool.release(conn)

        conn = self.connect()
        try:
            return fn(conn)
        finally:
            conn.close()

    def _execute_write(
        self,
        conn: sqlite3.Connection,
        query: str,
        params: tuple[Any, ...],
    ) -> None:
        conn.execute(query, _normalise_sqlite_params(params))
        conn.commit()

    def _execute_many_writes(self, conn: sqlite3.Connection, statements: List[str]) -> None:
        for statement in statements:
            conn.execute(statement)
        conn.commit()

    def _fetchone_read(
        self,
        conn: sqlite3.Connection,
        query: str,
        params: tuple[Any, ...],
    ) -> Optional[sqlite3.Row]:
        cursor = conn.execute(query, _normalise_sqlite_params(params))
        return cursor.fetchone()

    def _fetchall_read(
        self,
        conn: sqlite3.Connection,
        query: str,
        params: tuple[Any, ...] | tuple,
    ) -> List[sqlite3.Row]:
        cursor = conn.execute(query, _normalise_sqlite_params(params))
        return cursor.fetchall()

    def _fetchone_write(
        self,
        conn: sqlite3.Connection,
        query: str,
        params: tuple[Any, ...],
    ) -> Optional[sqlite3.Row]:
        cursor = conn.execute(query, _normalise_sqlite_params(params))
        row = cursor.fetchone()
        if conn.in_transaction:
            conn.commit()
        return row

    def _fetchall_write(
        self,
        conn: sqlite3.Connection,
        query: str,
        params: tuple[Any, ...] | tuple,
    ) -> List[sqlite3.Row]:
        cursor = conn.execute(query, _normalise_sqlite_params(params))
        rows = cursor.fetchall()
        if conn.in_transaction:
            conn.commit()
        return rows

    def _with_lock_retry(
        self,
        fn: Callable[[], T],
        *,
        query: str,
        is_write: bool,
    ) -> T:
        for attempt in range(SQLITE_LOCK_RETRIES + 1):
            try:
                return fn()
            except sqlite3.OperationalError as exc:
                if not self._is_locked_error(exc) or attempt >= SQLITE_LOCK_RETRIES:
                    raise
                delay = min(
                    SQLITE_LOCK_RETRY_MAX_SECONDS,
                    SQLITE_LOCK_RETRY_BASE_SECONDS * (2**attempt),
                )
                logger.warning(
                    "SQLite lock contention on %s query (retry %d/%d in %.3fs): %s",
                    "write" if is_write else "read",
                    attempt + 1,
                    SQLITE_LOCK_RETRIES,
                    delay,
                    self._query_preview(query),
                )
                time.sleep(delay)

        # Unreachable: loop always returns or raises.
        raise RuntimeError("SQLite retry loop exhausted unexpectedly")

    @staticmethod
    def _is_locked_error(exc: sqlite3.OperationalError) -> bool:
        msg = str(exc).lower()
        return "database is locked" in msg or "database table is locked" in msg or "database schema is locked" in msg

    @staticmethod
    def _query_preview(query: str, max_len: int = 120) -> str:
        compact = " ".join(query.strip().split())
        if len(compact) <= max_len:
            return compact
        return compact[: max_len - 3] + "..."

    @classmethod
    def _is_write_query(cls, query: str) -> bool:
        stripped = _SQL_LEADING_COMMENTS_RE.sub("", query or "").lstrip()
        if not stripped:
            return False

        upper = stripped.upper()
        first = upper.split(None, 1)[0]

        if first == "WITH":
            return bool(re.search(r"\b(INSERT|UPDATE|DELETE|REPLACE)\b", upper))

        return first in _WRITE_SQL_KEYWORDS

    def connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            self.db_path,
            detect_types=sqlite3.PARSE_DECLTYPES,
            timeout=SQLITE_TIMEOUT_SECONDS,
            check_same_thread=False,
        )
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS};")
            # Enable WAL and moderate sync level for better concurrent read/write behavior.
            set_journal_mode(conn, SQLITE_JOURNAL_MODE, limit_seconds=SQLITE_TIMEOUT_SECONDS)
            conn.execute(f"PRAGMA synchronous = {SQLITE_SYNCHRONOUS};")
            conn.execute(f"PRAGMA temp_store = {SQLITE_TEMP_STORE};")
        except BaseException:
            try:
                conn.close()
            except BaseException:
                logger.warning(
                    "Failed to close SQLite connection after configuration failure",
                    exc_info=True,
                )
            raise
        return conn

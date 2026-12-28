"""PostgreSQL storage backend."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

import asyncpg

from scribe_mcp.storage.base import ConflictError, StorageBackend
from scribe_mcp.storage.affected_row_referential_inventory import (
    AffectedRowReferentialInventoryReport,
    build_affected_row_referential_inventory_report,
)
from scribe_mcp.storage.models import (
    APPLY_PREVIEW_RESULT_CODES,
    ApplyPreviewClaimResult,
    ApplyPreviewReceiptRecord,
    SessionBindingRecordV2,
    BenchmarkRecord,
    CaseRegistryRecord,
    DevPlanRecord,
    PerformanceMetricsRecord,
    PhaseRecord,
    ProjectRecord,
    RepoScopeGrantRecord,
    compute_legacy_project_key,
    compute_project_key,
    compute_repo_id,
    normalize_repo_root,
)
from scribe_mcp.storage.project_identity_preflight import (
    ProjectIdentityPreflightReport,
    build_project_identity_preflight_report,
)
from scribe_mcp.utils.search import (
    message_matches,
    message_predicate_pushable,
    postgres_message_clause,
)
from scribe_mcp.utils.slug import normalize_project_input
from scribe_mcp.utils.time import format_utc, utcnow
from . import documents as document_ops
from .internals import COMMAND_TIMEOUT_SECONDS, PostgresInternals, PostgresPoolConfig
from .schema import SCHEMA_PATH, ensure_schema, ensure_schema_on_connection
from . import migrations as pg_migrations

SLOW_QUERY_THRESHOLD_MS = 25.0

LOGGER = logging.getLogger(__name__)


def _to_iso(value: Any) -> Any:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat()
    return value


def _parse_time_filter(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = f"{raw[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                parsed = datetime.strptime(raw, fmt)
                break
            except ValueError:
                parsed = None
        if parsed is None:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _coerce_json(value: Any) -> Dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            return {}
    return {}


def _json_text(value: Any) -> Optional[str]:
    """Return stable JSON text for asyncpg JSON/JSONB codec variants."""
    if value is None:
        return None
    if isinstance(value, str):
        value = json.loads(value)
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _validate_token_sha256(token_sha256: str) -> None:
    if (
        not isinstance(token_sha256, str)
        or len(token_sha256) != 64
        or any(character not in "0123456789abcdef" for character in token_sha256)
    ):
        raise ValueError(
            "token_sha256 must be exactly 64 lowercase hexadecimal characters"
        )


def _is_legacy_project_name_unique_violation(exc: asyncpg.UniqueViolationError) -> bool:
    constraint_name = getattr(exc, "constraint_name", None)
    if constraint_name == "scribe_projects_name_key":
        return True
    return "scribe_projects_name_key" in str(exc)


def _coerce_json_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item) for item in value]
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            if isinstance(parsed, list):
                return [str(item) for item in parsed]
        except Exception:
            return []
    return []


def _append_values(params: List[Any], values: Sequence[Any]) -> str:
    start_idx = len(params) + 1
    params.extend(values)
    return ", ".join(f"${idx}" for idx in range(start_idx, start_idx + len(values)))


# Upper bound on rows scanned when a message predicate cannot be pushed into SQL
# (regex mode only). substring/exact are exhaustive via SQL and never hit this.
# Shared by the page fetch and the count path so their regex windows are
# identical (F5 parity).
_MESSAGE_POSTFILTER_SCAN_CAP = 10000


def _command_count(tag: str) -> int:
    if not tag:
        return 0
    parts = tag.split()
    if not parts:
        return 0
    try:
        return int(parts[-1])
    except (ValueError, TypeError):
        return 0


def _is_asyncpg_shutdown_future(context: Dict[str, Any]) -> bool:
    message = str(context.get("message") or "")
    exception = context.get("exception")
    return (
        "Future exception was never retrieved" in message
        and exception is not None
        and exception.__class__.__module__.startswith("asyncpg.")
        and exception.__class__.__name__ == "ConnectionDoesNotExistError"
        and "closed in the middle of operation" in str(exception)
    )


class PostgresStorage(StorageBackend):
    """asyncpg-backed persistence."""

    def __init__(
        self,
        dsn: str,
        *,
        schema_name: str = "scribe",
        pool_min_size: int = 2,
        pool_max_size: int = 20,
        command_timeout_seconds: float = COMMAND_TIMEOUT_SECONDS,
        connect_timeout_seconds: float = 10.0,
        max_inactive_connection_lifetime_seconds: float = 300.0,
        connect_retries: int = 3,
        connect_retry_backoff_seconds: float = 1.0,
    ) -> None:
        self._dsn = dsn
        pool_config = PostgresPoolConfig(
            min_size=pool_min_size,
            max_size=pool_max_size,
            command_timeout_seconds=command_timeout_seconds,
            connect_timeout_seconds=connect_timeout_seconds,
            max_inactive_connection_lifetime_seconds=max_inactive_connection_lifetime_seconds,
            connect_retries=connect_retries,
            connect_retry_backoff_seconds=connect_retry_backoff_seconds,
            schema_name=schema_name,
        ).normalized()
        self._schema_name = pool_config.schema_name
        self._internals = PostgresInternals(dsn, config=pool_config)
        self._schema_lock = asyncio.Lock()
        self._schema_ready = False
        self._project_identity_lock = asyncio.Lock()
        self._project_identity_ready = False
        self._completed_migrations: set[str] = set()

    @property
    def schema_name(self) -> str:
        return self._schema_name

    async def setup(self) -> None:
        await self._ensure_schema()
        await self._ensure_repo_scoped_project_identity()

    async def close(self) -> None:
        async with self._project_identity_lock:
            await self._internals.close()
            self._schema_ready = False
            self._project_identity_ready = False
            self._completed_migrations.clear()

    async def issue_apply_preview_receipt(
        self, record: ApplyPreviewReceiptRecord
    ) -> ApplyPreviewReceiptRecord:
        row = await self._fetchrow(
            """
            INSERT INTO apply_preview_receipts (
                token_sha256, receipt_version, state, principal_id, session_id, run_id,
                project_key, repo_id, action, normalized_intent_json, target_binding_json,
                precondition_json, predicted_after_json, issued_at, expires_at, fence,
                apply_lease_expires_at, terminal_result_code, terminal_result_json,
                terminal_at, audit_correlation_id, updated_at
            )
            VALUES (
                $1, $2, $3, $4, $5, $6, $7, $8, $9, $10::jsonb, $11::jsonb,
                $12::jsonb, $13::jsonb, $14, $15, $16, $17, $18, $19::jsonb,
                $20, $21, $22
            )
            RETURNING *;
            """,
            record.token_sha256,
            record.receipt_version,
            record.state,
            record.principal_id,
            record.session_id,
            record.run_id,
            record.project_key,
            record.repo_id,
            record.action,
            record.normalized_intent_json,
            record.target_binding_json,
            record.precondition_json,
            record.predicted_after_json,
            record.issued_at,
            record.expires_at,
            record.fence,
            record.apply_lease_expires_at,
            record.terminal_result_code,
            record.terminal_result_json,
            record.terminal_at,
            record.audit_correlation_id,
            record.updated_at,
        )
        assert row is not None
        return self._apply_preview_receipt_from_row(row)

    async def fetch_apply_preview_receipt(
        self, token_sha256: str
    ) -> ApplyPreviewReceiptRecord | None:
        _validate_token_sha256(token_sha256)
        row = await self._fetchrow(
            "SELECT * FROM apply_preview_receipts WHERE token_sha256 = $1 LIMIT 1;",
            token_sha256,
        )
        return self._apply_preview_receipt_from_row(row) if row else None

    async def claim_apply_preview_receipt(
        self, token_sha256: str, *, lease_seconds: int
    ) -> ApplyPreviewClaimResult:
        _validate_token_sha256(token_sha256)
        if (
            not isinstance(lease_seconds, int)
            or isinstance(lease_seconds, bool)
            or lease_seconds <= 0
        ):
            raise ValueError("lease_seconds must be a positive integer")

        row = await self._fetchrow(
            """
            UPDATE apply_preview_receipts
            SET state = 'applying',
                fence = fence + 1,
                apply_lease_expires_at = NOW() + ($2 * INTERVAL '1 second'),
                updated_at = NOW()
            WHERE token_sha256 = $1
              AND expires_at > NOW()
              AND (
                  state = 'issued'
                  OR (state = 'applying' AND apply_lease_expires_at <= NOW())
              )
            RETURNING *;
            """,
            token_sha256,
            lease_seconds,
        )
        if row:
            record = self._apply_preview_receipt_from_row(row)
            status = "claimed" if record.fence == 1 else "recovery"
            return ApplyPreviewClaimResult(status=status, record=record)

        current = await self._fetchrow(
            """
            SELECT *,
                   CASE
                       WHEN state IN ('applied', 'failed_terminal') THEN 'terminal'
                       WHEN expires_at <= NOW() THEN 'expired'
                       WHEN state = 'applying' AND apply_lease_expires_at > NOW() THEN 'busy'
                       ELSE 'not_found'
                   END AS claim_status
            FROM apply_preview_receipts
            WHERE token_sha256 = $1
            LIMIT 1;
            """,
            token_sha256,
        )
        if not current:
            return ApplyPreviewClaimResult(status="not_found")

        record = self._apply_preview_receipt_from_row(current)
        status = current.get("claim_status")
        if status is None:
            if record.state in {"applied", "failed_terminal"}:
                status = "terminal"
            elif record.expires_at <= datetime.now(timezone.utc):
                status = "expired"
            elif record.state == "applying":
                status = "busy"
            else:
                status = "not_found"
        return ApplyPreviewClaimResult(status=status, record=record)

    async def finalize_apply_preview_receipt(
        self,
        token_sha256: str,
        *,
        fence: int,
        terminal_state: str,
        result_code: str,
        result_json: str,
    ) -> ApplyPreviewReceiptRecord:
        _validate_token_sha256(token_sha256)
        if terminal_state not in {"applied", "failed_terminal"}:
            raise ValueError("terminal_state must be applied or failed_terminal")
        if result_code not in APPLY_PREVIEW_RESULT_CODES:
            raise ValueError("result_code is not a supported apply-preview result code")
        if not isinstance(fence, int) or isinstance(fence, bool) or fence < 1:
            raise ValueError("fence must be a positive integer")
        if not isinstance(result_json, str) or not result_json:
            raise ValueError("result_json must be a non-empty string")

        row = await self._fetchrow(
            """
            UPDATE apply_preview_receipts
            SET state = $3,
                apply_lease_expires_at = NULL,
                terminal_result_code = $4,
                terminal_result_json = $5::jsonb,
                terminal_at = NOW(),
                updated_at = NOW()
            WHERE token_sha256 = $1
              AND fence = $2
              AND state = 'applying'
            RETURNING *;
            """,
            token_sha256,
            fence,
            terminal_state,
            result_code,
            result_json,
        )
        if not row:
            raise LookupError("apply-preview receipt has no active fenced claim")
        return self._apply_preview_receipt_from_row(row)

    async def cleanup_apply_preview_receipts(self) -> int:
        deleted = await self._fetchval(
            """
            WITH deleted AS (
                DELETE FROM apply_preview_receipts
                WHERE token_sha256 IN (
                    SELECT token_sha256
                    FROM apply_preview_receipts
                    WHERE expires_at <= NOW()
                      AND state <> 'applying'
                    ORDER BY expires_at, token_sha256
                    LIMIT 100
                )
                RETURNING 1
            )
            SELECT COUNT(*) FROM deleted;
            """
        )
        return int(deleted or 0)

    async def upsert_project(
        self,
        *,
        name: str,
        repo_root: str,
        progress_log_path: str,
        docs_json: Optional[str] = None,
        bridge_id: Optional[str] = None,
        bridge_managed: bool = False,
    ) -> ProjectRecord:
        await self._ensure_repo_scoped_project_identity()
        normalized_root = normalize_repo_root(repo_root)
        repo_id = compute_repo_id(normalized_root)
        project_key = compute_project_key(repo_root=normalized_root, project_name=name)
        try:
            row = await self._fetchrow(
                """
                INSERT INTO scribe_projects
                    (name, repo_root, repo_id, project_key, progress_log_path, docs_json, bridge_id, bridge_managed, updated_at)
                VALUES
                    ($1, $2, $3, $4, $5, $6, $7, $8, NOW())
                ON CONFLICT(project_key) DO UPDATE SET
                    name = EXCLUDED.name,
                    repo_root = EXCLUDED.repo_root,
                    repo_id = EXCLUDED.repo_id,
                    progress_log_path = EXCLUDED.progress_log_path,
                    docs_json = COALESCE(EXCLUDED.docs_json, scribe_projects.docs_json),
                    bridge_id = EXCLUDED.bridge_id,
                    bridge_managed = EXCLUDED.bridge_managed,
                    updated_at = NOW()
                RETURNING id, name, repo_root, repo_id, project_key, progress_log_path, docs_json, created_at, updated_at, bridge_id, bridge_managed;
                """,
                name,
                normalized_root,
                repo_id,
                project_key,
                progress_log_path,
                docs_json,
                bridge_id,
                bridge_managed,
            )
        except asyncpg.UniqueViolationError as exc:
            if not _is_legacy_project_name_unique_violation(exc):
                raise
            self._project_identity_ready = False
            await self._ensure_repo_scoped_project_identity()
            raise RuntimeError(
                "Postgres project identity setup did not remove the legacy "
                "global project-name uniqueness constraint; refusing to "
                "change an existing project's repo_root during upsert."
            ) from exc
        assert row is not None
        return self._project_from_row(row)

    async def fetch_project(
        self,
        name: str,
        *,
        repo_root: Optional[str] = None,
        project_key: Optional[str] = None,
    ) -> Optional[ProjectRecord]:
        await self._ensure_repo_scoped_project_identity()
        row = await self._fetch_project_row(name, repo_root=repo_root, project_key=project_key)
        if not row:
            return None
        return self._project_from_row(row)

    def fetch_project_sync(self, name: str) -> Optional[ProjectRecord]:
        async def _fetch() -> Optional[ProjectRecord]:
            await self._ensure_schema()
            row = await self._fetch_project_row(name)
            if not row:
                return None
            return self._project_from_row(row)

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(_fetch())

        with ThreadPoolExecutor(max_workers=1) as executor:
            return executor.submit(lambda: asyncio.run(_fetch())).result(timeout=COMMAND_TIMEOUT_SECONDS * 2)

    async def list_projects(self) -> List[ProjectRecord]:
        rows = await self._fetch(
            """
            SELECT id, name, repo_root, repo_id, project_key, progress_log_path, docs_json, created_at, updated_at, bridge_id, bridge_managed
            FROM scribe_projects
            ORDER BY name;
            """
        )
        return [self._project_from_row(row) for row in rows]

    async def list_projects_by_repo(self, repo_root: str) -> List[ProjectRecord]:
        normalized_root = normalize_repo_root(repo_root)
        rows = await self._fetch(
            """
            SELECT id, name, repo_root, repo_id, project_key, progress_log_path, docs_json, created_at, updated_at, bridge_id, bridge_managed
            FROM scribe_projects
            WHERE repo_root = $1
            ORDER BY name;
            """,
            normalized_root,
        )
        return [self._project_from_row(row) for row in rows]

    async def preflight_project_identity_repair(self) -> ProjectIdentityPreflightReport:
        schema = self._schema_name
        projects_table = f"{schema}.scribe_projects"
        pool = await self._ensure_pool()
        async with pool.acquire() as conn:
            legacy_constraint_present = bool(
                await conn.fetchval(
                    """
                    SELECT EXISTS (
                        SELECT 1
                        FROM information_schema.table_constraints
                        WHERE table_schema = $1
                          AND table_name = 'scribe_projects'
                          AND constraint_name = 'scribe_projects_name_key'
                    );
                    """,
                    schema,
                )
            )
            legacy_index_present = bool(
                await conn.fetchval(
                    """
                    SELECT EXISTS (
                        SELECT 1
                        FROM pg_indexes
                        WHERE schemaname = $1
                          AND indexname = 'scribe_projects_name_key'
                    );
                    """,
                    schema,
                )
            )
            project_rows = await conn.fetch(
                f"""
                SELECT id, name, repo_root, repo_id, project_key
                FROM {projects_table}
                ORDER BY id;
                """
            )
            dependent_reference_rows = 0
            for table_name in ("session_projects", "agent_projects", "agent_recent_projects"):
                table_present = bool(
                    await conn.fetchval(
                        """
                        SELECT EXISTS (
                            SELECT 1
                            FROM information_schema.tables
                            WHERE table_schema = $1
                              AND table_name = $2
                        );
                        """,
                        schema,
                        table_name,
                    )
                )
                if not table_present:
                    continue
                count = await conn.fetchval(f"SELECT COUNT(*) FROM {schema}.{table_name};")
                dependent_reference_rows += int(count or 0)

        return build_project_identity_preflight_report(
            project_rows=project_rows,
            legacy_name_constraint_present=legacy_constraint_present,
            legacy_name_index_present=legacy_index_present,
            dependent_reference_rows=dependent_reference_rows,
        )

    async def affected_row_referential_inventory_readonly(
        self,
        *,
        target_binding_status_label: str,
        selected_context_readback_status_label: str,
    ) -> AffectedRowReferentialInventoryReport:
        schema = self._schema_name
        projects_table = f"{schema}.scribe_projects"
        pool = await self._ensure_pool()
        async with pool.acquire() as conn:
            project_rows = await conn.fetch(
                f"""
                SELECT repo_id, project_key
                FROM {projects_table}
                WHERE repo_id IS NULL
                   OR repo_id = ''
                   OR project_key IS NULL
                   OR project_key = ''
                ORDER BY id;
                """
            )
            reference_counts: dict[str, int] = {}
            for table_name in ("session_projects", "agent_projects", "agent_recent_projects"):
                table_present = bool(
                    await conn.fetchval(
                        """
                        SELECT EXISTS (
                            SELECT 1
                            FROM information_schema.tables
                            WHERE table_schema = $1
                              AND table_name = $2
                        );
                        """,
                        schema,
                        table_name,
                    )
                )
                if not table_present:
                    reference_counts[table_name] = 0
                    continue
                count = await conn.fetchval(f"SELECT COUNT(*) FROM {schema}.{table_name};")
                reference_counts[table_name] = int(count or 0)

        return build_affected_row_referential_inventory_report(
            project_rows=project_rows,
            reference_counts=reference_counts,
            target_binding_status_label=target_binding_status_label,
            selected_context_readback_status_label=selected_context_readback_status_label,
        )

    async def delete_project(self, name: str) -> bool:
        project = await self.fetch_project(name)
        if not project:
            return False

        schema = self._schema_name  # Validated by PostgresPoolConfig.
        pool = await self._ensure_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                # A row lock cannot exclude a newly inserted same-name project.
                # Serialize project writes, then recheck the lookup's canonical
                # identity against a fresh READ COMMITTED statement snapshot.
                await conn.execute(
                    f'LOCK TABLE "{schema}".scribe_projects IN SHARE ROW EXCLUSIVE MODE;'
                )
                deleted = await conn.fetchrow(
                    f"""
                    DELETE FROM "{schema}".scribe_projects
                    WHERE id = $1 AND project_key = $2 AND name = $3 AND repo_root = $4
                      AND (SELECT COUNT(*) FROM "{schema}".scribe_projects WHERE name = $3) = 1
                    RETURNING id, project_key, name, repo_root;
                    """,
                    project.id, project.project_key, project.name, project.repo_root,
                )
                if deleted is None:
                    return False

                inconsistent_binding = await conn.fetchval(
                    f"""
                    SELECT EXISTS(SELECT 1 FROM "{schema}".session_projects
                                  WHERE project_name = $1 AND project_key IS NOT NULL
                                    AND project_key <> $2);
                    """,
                    deleted["name"], deleted["project_key"],
                )
                if inconsistent_binding:
                    raise ConflictError("Refusing project deletion with an inconsistent session binding")

                sibling_exists = await conn.fetchval(
                    f'SELECT EXISTS(SELECT 1 FROM "{schema}".scribe_projects WHERE name = $1);',
                    deleted["name"],
                )
                # UPDATE invokes the existing classifier and advances each
                # changed binding's generation exactly once. Never clear an
                # unrelated non-NULL key merely because its label matches.
                await conn.execute(
                    f"""
                    UPDATE "{schema}".session_projects
                    SET project_name = CASE WHEN $3::boolean THEN project_name ELSE NULL END,
                        updated_at = NOW()
                    WHERE project_name = $1
                      AND (project_key = $2 OR (NOT $3::boolean AND project_key IS NULL));
                    """,
                    deleted["name"], deleted["project_key"], sibling_exists,
                )
                await conn.execute(
                    f"""
                    UPDATE "{schema}".agent_projects AS a
                    SET project_name = NULL, version = a.version + 1, updated_at = NOW()
                    WHERE a.project_name = $1
                      AND (NOT $3::boolean OR EXISTS (
                          SELECT 1 FROM "{schema}".scribe_sessions AS s
                          WHERE s.session_id = a.session_id AND s.repo_root = $2
                      ));
                    """,
                    deleted["name"], deleted["repo_root"], sibling_exists,
                )
                if not sibling_exists:
                    await conn.execute(
                        f'DELETE FROM "{schema}".agent_recent_projects WHERE project_name = $1;',
                        deleted["name"],
                    )
                return True

    async def update_project_docs(
        self,
        name: str,
        docs_json: str,
        *,
        repo_root: Optional[str] = None,
    ) -> bool:
        if repo_root:
            project_key = compute_project_key(repo_root=normalize_repo_root(repo_root), project_name=name)
            tag = await self._execute(
                "UPDATE scribe_projects SET docs_json = $1, updated_at = NOW() WHERE project_key = $2;",
                docs_json,
                project_key,
            )
        else:
            tag = await self._execute(
                "UPDATE scribe_projects SET docs_json = $1, updated_at = NOW() WHERE name = $2;",
                docs_json,
                name,
            )
        return _command_count(tag) > 0

    async def create_repo_scope_grant(
        self,
        *,
        authoritative_session_key: str,
        repo_root: str,
        reason: str,
        ttl_minutes: int = 30,
    ) -> RepoScopeGrantRecord:
        await self._ensure_repo_scope_grants_schema()
        grant_id = uuid.uuid4().hex
        normalized_root = normalize_repo_root(repo_root)
        repo_id = compute_repo_id(normalized_root)
        row = await self._fetchrow(
            """
            INSERT INTO repo_scope_grants
                (grant_id, authoritative_session_key, repo_root, repo_id, reason, expires_at, created_at, updated_at)
            VALUES
                ($1, $2, $3, $4, $5, NOW() + ($6::INT * INTERVAL '1 minute'), NOW(), NOW())
            RETURNING grant_id, authoritative_session_key, repo_root, repo_id, reason, expires_at, created_at, updated_at;
            """,
            grant_id,
            authoritative_session_key,
            normalized_root,
            repo_id,
            reason,
            ttl_minutes,
        )
        assert row is not None
        return RepoScopeGrantRecord(
            grant_id=str(row["grant_id"]),
            authoritative_session_key=str(row["authoritative_session_key"]),
            repo_root=str(row["repo_root"]),
            repo_id=str(row["repo_id"]),
            reason=str(row["reason"]),
            expires_at=row["expires_at"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    async def fetch_repo_scope_grant(self, grant_id: str) -> Optional[RepoScopeGrantRecord]:
        await self._ensure_repo_scope_grants_schema()
        row = await self._fetchrow(
            """
            SELECT grant_id, authoritative_session_key, repo_root, repo_id, reason, expires_at, created_at, updated_at
            FROM repo_scope_grants
            WHERE grant_id = $1
              AND expires_at > NOW();
            """,
            grant_id,
        )
        if not row:
            return None
        return RepoScopeGrantRecord(
            grant_id=str(row["grant_id"]),
            authoritative_session_key=str(row["authoritative_session_key"]),
            repo_root=str(row["repo_root"]),
            repo_id=str(row["repo_id"]),
            reason=str(row["reason"]),
            expires_at=row["expires_at"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    async def upsert_case_registry_record(
        self,
        *,
        case_id: str,
        case_type: str,
        project_name: str,
        repo_root: str,
        doc_type: str,
        doc_name: str,
        doc_path: str,
        title: Optional[str] = None,
        status: Optional[str] = None,
        severity: Optional[str] = None,
        source_tool: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> CaseRegistryRecord:
        await self._ensure_case_registry_schema()
        normalized_root = normalize_repo_root(repo_root)
        repo_id = compute_repo_id(normalized_root)
        project_key = compute_project_key(repo_root=normalized_root, project_name=project_name)
        row = await self._fetchrow(
            """
            INSERT INTO case_registry (
                case_id, case_type, project_name, repo_root, repo_id, project_key,
                doc_type, doc_name, doc_path, title, status, severity, source_tool, metadata, updated_at
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14::jsonb, NOW())
            ON CONFLICT(project_key, case_id) DO UPDATE SET
                case_type = EXCLUDED.case_type,
                project_name = EXCLUDED.project_name,
                repo_root = EXCLUDED.repo_root,
                repo_id = EXCLUDED.repo_id,
                project_key = EXCLUDED.project_key,
                doc_type = EXCLUDED.doc_type,
                doc_name = EXCLUDED.doc_name,
                doc_path = EXCLUDED.doc_path,
                title = EXCLUDED.title,
                status = EXCLUDED.status,
                severity = EXCLUDED.severity,
                source_tool = EXCLUDED.source_tool,
                metadata = EXCLUDED.metadata,
                updated_at = NOW()
            RETURNING case_id, case_type, project_name, repo_root, repo_id, project_key,
                      doc_type, doc_name, doc_path, title, status, severity, source_tool,
                      metadata, created_at, updated_at;
            """,
            case_id,
            case_type,
            project_name,
            normalized_root,
            repo_id,
            project_key,
            doc_type,
            doc_name,
            doc_path,
            title,
            status,
            severity,
            source_tool,
            json.dumps(metadata or {}, sort_keys=True),
        )
        assert row is not None
        return self._case_registry_from_row(row)

    async def fetch_case_registry_record(
        self,
        case_id: str,
        *,
        repo_root: Optional[str] = None,
        project_name: Optional[str] = None,
    ) -> Optional[CaseRegistryRecord]:
        await self._ensure_case_registry_schema()
        clauses = ["case_id = $1"]
        params: List[Any] = [case_id]
        if repo_root:
            params.append(normalize_repo_root(repo_root))
            clauses.append(f"repo_root = ${len(params)}")
        if project_name:
            params.append(project_name)
            clauses.append(f"project_name = ${len(params)}")

        row = await self._fetchrow(
            f"""
            SELECT case_id, case_type, project_name, repo_root, repo_id, project_key,
                   doc_type, doc_name, doc_path, title, status, severity, source_tool,
                   metadata, created_at, updated_at
            FROM case_registry
            WHERE {' AND '.join(clauses)}
            LIMIT 1;
            """,
            *params,
        )
        if not row:
            return None
        return self._case_registry_from_row(row)

    async def query_case_registry_records(
        self,
        *,
        repo_root: Optional[str] = None,
        project_name: Optional[str] = None,
        case_type: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
    ) -> List[CaseRegistryRecord]:
        await self._ensure_case_registry_schema()
        clauses = ["1=1"]
        params: List[Any] = []
        if repo_root:
            params.append(normalize_repo_root(repo_root))
            clauses.append(f"repo_root = ${len(params)}")
        if project_name:
            params.append(project_name)
            clauses.append(f"project_name = ${len(params)}")
        if case_type:
            params.append(case_type)
            clauses.append(f"case_type = ${len(params)}")
        params.extend([limit, offset])

        rows = await self._fetch(
            f"""
            SELECT case_id, case_type, project_name, repo_root, repo_id, project_key,
                   doc_type, doc_name, doc_path, title, status, severity, source_tool,
                   metadata, created_at, updated_at
            FROM case_registry
            WHERE {' AND '.join(clauses)}
            ORDER BY updated_at DESC, case_id ASC
            LIMIT ${len(params) - 1} OFFSET ${len(params)};
            """,
            *params,
        )
        return [self._case_registry_from_row(row) for row in rows]

    async def insert_entry(
        self,
        *,
        entry_id: str,
        project: ProjectRecord,
        ts: datetime,
        emoji: str,
        agent: Optional[str],
        message: str,
        meta: Optional[Dict[str, Any]],
        raw_line: str,
        sha256: str,
        priority: Optional[str] = None,
        category: Optional[str] = None,
        tags: Optional[str] = None,
        confidence: Optional[float] = None,
        log_type: Optional[str] = None,
    ) -> None:
        meta_obj: Dict[str, Any] = dict(meta or {})
        priority_value = priority if priority is not None else str(meta_obj.get("priority", "medium"))
        category_value = category if category is not None else meta_obj.get("category")
        tags_value = tags if tags is not None else meta_obj.get("tags")
        confidence_value = confidence if confidence is not None else float(meta_obj.get("confidence", 1.0))
        log_type_value = log_type if log_type is not None else str(meta_obj.get("log_type", "progress"))

        if log_type_value == "tool_logs":
            return

        await self._execute(
            """
            WITH inserted AS (
                INSERT INTO scribe_entries
                (id, project_id, ts, ts_iso, emoji, agent, message, meta, raw_line, sha256, priority, category, tags, confidence, log_type)
                VALUES
                ($1, $2, $3, $3, $4, $5, $6, $7::jsonb, $8, $9, $10, $11, $12, $13, $14)
                ON CONFLICT(id) DO NOTHING
                RETURNING project_id, emoji
            )
            INSERT INTO scribe_metrics (project_id, total_entries, success_count, warn_count, error_count, last_update)
            SELECT project_id, 1,
                   CASE WHEN emoji = '✅' THEN 1 ELSE 0 END,
                   CASE WHEN emoji = '⚠️' THEN 1 ELSE 0 END,
                   CASE WHEN emoji = '❌' THEN 1 ELSE 0 END,
                   NOW()
            FROM inserted
            WHERE TRUE
            ON CONFLICT(project_id) DO UPDATE SET
                total_entries = scribe_metrics.total_entries + 1,
                success_count = scribe_metrics.success_count + EXCLUDED.success_count,
                warn_count = scribe_metrics.warn_count + EXCLUDED.warn_count,
                error_count = scribe_metrics.error_count + EXCLUDED.error_count,
                last_update = NOW();
            """,
            entry_id,
            project.id,
            ts,
            emoji,
            agent,
            message,
            json.dumps(meta_obj, sort_keys=True),
            raw_line,
            sha256,
            priority_value,
            category_value,
            tags_value,
            confidence_value,
            log_type_value,
        )

    async def update_entry_meta(
        self,
        *,
        entry_id: str,
        project: ProjectRecord,
        meta: Dict[str, Any],
    ) -> bool:
        result = await self._execute(
            """
            UPDATE scribe_entries
            SET meta = $1::jsonb
            WHERE id = $2 AND project_id = $3;
            """,
            json.dumps(meta or {}, sort_keys=True),
            entry_id,
            project.id,
        )
        return str(result).upper().endswith(" 1")

    async def record_doc_change(
        self,
        project: ProjectRecord,
        *,
        doc: str,
        section: Optional[str],
        action: str,
        agent: Optional[str],
        metadata: Optional[Dict[str, Any]],
        sha_before: str,
        sha_after: str,
    ) -> None:
        await self._execute(
            """
            INSERT INTO doc_changes
                (project_id, doc_name, section, action, agent, metadata, sha_before, sha_after)
            VALUES
                ($1, $2, $3, $4, $5, $6::jsonb, $7, $8);
            """,
            project.id,
            doc,
            section,
            action,
            agent,
            json.dumps(metadata or {}, sort_keys=True),
            sha_before,
            sha_after,
        )
        await self._execute(
            """
            DELETE FROM doc_changes
            WHERE id IN (
                SELECT id
                FROM doc_changes
                WHERE project_id = $1
                ORDER BY created_at DESC
                OFFSET 500
            );
            """,
            project.id,
        )

    async def upsert_document_section(
        self,
        *,
        project_id: Optional[int],
        project_root: Optional[str],
        document_type: str,
        section_id: str,
        file_path: str,
        relative_path: Optional[str],
        content: str,
        file_hash: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        await document_ops.upsert_document_section(
            execute_fn=self._execute,
            project_id=project_id,
            project_root=project_root,
            document_type=document_type,
            section_id=section_id,
            file_path=file_path,
            relative_path=relative_path,
            content=content,
            file_hash=file_hash,
            metadata=metadata,
        )

    async def get_document_section(
        self,
        *,
        project_id: Optional[int],
        document_type: str,
        section_id: str,
    ) -> Optional[Dict[str, Any]]:
        return await document_ops.get_document_section(
            fetchrow_fn=self._fetchrow,
            project_id=project_id,
            document_type=document_type,
            section_id=section_id,
        )

    async def search_document_sections(
        self,
        *,
        query: str,
        project_id: Optional[int] = None,
        document_type: Optional[str] = None,
        threshold: float = 0.3,
        limit: int = 20,
    ) -> List[Dict[str, Any]]:
        return await document_ops.search_document_sections(
            fetch_fn=self._fetch,
            query=query,
            project_id=project_id,
            document_type=document_type,
            threshold=threshold,
            limit=limit,
        )

    async def record_document_change(
        self,
        *,
        project_id: Optional[int],
        project_root: Optional[str],
        file_path: str,
        change_type: str,
        old_content_hash: Optional[str] = None,
        new_content_hash: Optional[str] = None,
        change_summary: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        await document_ops.record_document_change(
            execute_fn=self._execute,
            project_id=project_id,
            project_root=project_root,
            file_path=file_path,
            change_type=change_type,
            old_content_hash=old_content_hash,
            new_content_hash=new_content_hash,
            change_summary=change_summary,
            metadata=metadata,
        )

    async def record_agent_report_card(
        self,
        project: ProjectRecord,
        *,
        file_path: str,
        agent_name: str,
        stage: Optional[str],
        overall_grade: Optional[float],
        performance_level: Optional[str],
        metadata: Optional[Dict[str, Any]],
    ) -> None:
        await self._execute(
            """
            INSERT INTO agent_report_cards
                (project_id, file_path, agent_name, stage, overall_grade, performance_level, metadata, updated_at)
            VALUES
                ($1, $2, $3, $4, $5, $6, $7::jsonb, NOW())
            ON CONFLICT(project_id, file_path) DO UPDATE SET
                agent_name = EXCLUDED.agent_name,
                stage = EXCLUDED.stage,
                overall_grade = EXCLUDED.overall_grade,
                performance_level = EXCLUDED.performance_level,
                metadata = EXCLUDED.metadata,
                updated_at = NOW();
            """,
            project.id,
            file_path,
            agent_name,
            stage,
            overall_grade,
            performance_level,
            json.dumps(metadata or {}, sort_keys=True),
        )

    async def fetch_recent_entries(
        self,
        *,
        project: ProjectRecord,
        limit: int,
        filters: Optional[Dict[str, Any]] = None,
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        filters = filters or {}
        clauses, params = self._build_recent_filter_clauses(project.id, filters)
        where_clause = " AND ".join(clauses)

        priority_sort = bool(filters.get("priority_sort", False))
        if priority_sort:
            order_by = """
                ORDER BY
                    CASE priority
                        WHEN 'critical' THEN 0
                        WHEN 'high' THEN 1
                        WHEN 'medium' THEN 2
                        WHEN 'low' THEN 3
                        ELSE 4
                    END ASC,
                    ts_iso DESC
            """
        else:
            order_by = "ORDER BY ts_iso DESC"

        rows = await self._fetch(
            f"""
            SELECT id, ts, emoji, agent, message, meta, raw_line, priority, category, confidence
            FROM scribe_entries
            WHERE {where_clause}
            {order_by}
            LIMIT ${len(params) + 1} OFFSET ${len(params) + 2};
            """,
            *params,
            limit,
            offset,
        )

        results: List[Dict[str, Any]] = []
        for row in rows:
            results.append(
                {
                    "id": row["id"],
                    "ts": self._format_ts(row["ts"]),
                    "emoji": row["emoji"],
                    "agent": row["agent"],
                    "message": row["message"],
                    "meta": _coerce_json(row["meta"]),
                    "raw_line": row["raw_line"],
                    "priority": row.get("priority", "medium"),
                    "category": row.get("category"),
                    "confidence": row.get("confidence", 1.0),
                }
            )
        return results

    async def fetch_entry_by_id(
        self,
        *,
        entry_id: str,
        repo_id: Optional[str] = None,
        project_name: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        clauses = ["e.id = $1"]
        params: List[Any] = [entry_id]
        if repo_id:
            params.append(repo_id)
            clauses.append(f"p.repo_id = ${len(params)}")
        if project_name:
            params.append(project_name)
            clauses.append(f"p.name = ${len(params)}")

        row = await self._fetchrow(
            f"""
            SELECT e.id AS entry_id, p.name AS project_name, p.repo_id, e.ts, e.agent, e.log_type
            FROM scribe_entries e
            JOIN scribe_projects p ON p.id = e.project_id
            WHERE {' AND '.join(clauses)}
            LIMIT 1;
            """,
            *params,
        )
        if not row:
            return None
        return {
            "entry_id": row["entry_id"],
            "project_name": row["project_name"],
            "repo_id": row["repo_id"],
            "timestamp": self._format_ts(row["ts"]),
            "agent": row["agent"],
            "log_type": row["log_type"],
        }

    async def query_entries(
        self,
        *,
        project: ProjectRecord,
        limit: int,
        start: Optional[str] = None,
        end: Optional[str] = None,
        agents: Optional[List[str]] = None,
        emojis: Optional[List[str]] = None,
        message: Optional[str] = None,
        message_mode: str = "substring",
        case_sensitive: bool = False,
        meta_filters: Optional[Dict[str, str]] = None,
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        safe_limit = max(1, min(limit, 500))

        clauses = ["project_id = $1"]
        params: List[Any] = [project.id]

        start_dt = _parse_time_filter(start)
        end_dt = _parse_time_filter(end)
        if start_dt is not None:
            params.append(start_dt)
            clauses.append(f"ts_iso >= ${len(params)}")
        if end_dt is not None:
            params.append(end_dt)
            clauses.append(f"ts_iso <= ${len(params)}")

        if agents:
            placeholders = _append_values(params, [agent for agent in agents if agent])
            if placeholders:
                clauses.append(f"agent IN ({placeholders})")

        if emojis:
            placeholders = _append_values(params, [emoji for emoji in emojis if emoji])
            if placeholders:
                clauses.append(f"emoji IN ({placeholders})")

        if meta_filters:
            for key, value in sorted(meta_filters.items()):
                params.append(json.dumps({key: value}, sort_keys=True))
                clauses.append(f"meta @> ${len(params)}::jsonb")

        # F1/F5 fix: push substring/exact message predicate INTO SQL so the match
        # is exhaustive (not limited to a recent ~1000-row window) and the page
        # fetch shares the SAME predicate + ordering as count_query_entries.
        # ``regex`` is not portably expressible in SQL → bounded Python post-filter.
        pushable = message_predicate_pushable(message, message_mode)
        if pushable:
            params.append(message)
            clause, _ = postgres_message_clause(
                message,
                f"${len(params)}",
                mode=message_mode,
                case_sensitive=case_sensitive,
            )
            clauses.append(clause)

        where_clause = " AND ".join(clauses)

        if pushable or not message:
            # SQL is authoritative: apply the real limit/offset directly. No
            # window, no Python re-filter — exact and exhaustive over all rows.
            rows = await self._fetch(
                f"""
                SELECT id, ts, ts_iso, emoji, agent, message, meta, raw_line, priority, category, confidence
                FROM scribe_entries
                WHERE {where_clause}
                ORDER BY ts_iso DESC
                LIMIT ${len(params) + 1} OFFSET ${len(params) + 2};
                """,
                *params,
                safe_limit,
                offset,
            )
            return [self._row_to_entry(row) for row in rows]

        # regex post-filter path: stream newest-first within a bounded scan cap,
        # apply offset/limit AFTER the Python match so the page is consistent
        # with count_query_entries' regex path.
        rows = await self._fetch(
            f"""
            SELECT id, ts, ts_iso, emoji, agent, message, meta, raw_line, priority, category, confidence
            FROM scribe_entries
            WHERE {where_clause}
            ORDER BY ts_iso DESC
            LIMIT ${len(params) + 1};
            """,
            *params,
            _MESSAGE_POSTFILTER_SCAN_CAP,
        )

        results: List[Dict[str, Any]] = []
        skipped = 0
        for row in rows:
            if not message_matches(
                row["message"],
                message,
                mode=message_mode,
                case_sensitive=case_sensitive,
            ):
                continue
            if skipped < offset:
                skipped += 1
                continue
            results.append(self._row_to_entry(row))
            if len(results) >= safe_limit:
                break
        return results

    def _row_to_entry(self, row: Any) -> Dict[str, Any]:
        return {
            "id": row["id"],
            "ts": self._format_ts(row["ts"]),
            "emoji": row["emoji"],
            "agent": row["agent"],
            "message": row["message"],
            "meta": _coerce_json(row["meta"]),
            "raw_line": row["raw_line"],
            "priority": row.get("priority", "medium"),
            "category": row.get("category"),
            "confidence": row.get("confidence", 1.0),
        }

    @staticmethod
    def _metrics_counter_for_filters(filters: Optional[Dict[str, Any]]) -> Optional[str]:
        """Return the scribe_metrics column name that satisfies *filters*, or None.

        Only the empty/None filter case maps to ``total_entries``.  All other
        filters are not tracked in scribe_metrics and must use COUNT(*).

        Q1 resolution: success_count/warn_count/error_count are maintained by
        emoji (✅/⚠️/❌), not by the status/log_type fields used in
        _build_recent_filter_clauses, so no status→column mapping is safe.
        """
        if not filters:
            return "total_entries"
        return None

    async def count_entries(
        self,
        project: Union[ProjectRecord, str],
        filters: Optional[Dict[str, Any]] = None,
    ) -> int:
        project_record = await self._resolve_project_record(project)
        if project_record is None:
            return 0

        # Fast path: O(1) read from scribe_metrics when no filters are applied.
        # Falls through to COUNT(*) when (a) filters are present, or (b) no
        # metrics row exists yet for this project.
        metric_col = self._metrics_counter_for_filters(filters)
        if metric_col is not None:
            metrics_value = await self._fetchval(
                f"SELECT {metric_col} FROM scribe_metrics WHERE project_id = $1;",
                project_record.id,
            )
            if metrics_value is not None:
                return int(metrics_value or 0)
            # No metrics row yet — fall through to COUNT(*)

        clauses, params = self._build_recent_filter_clauses(project_record.id, filters or {})
        where_clause = " AND ".join(clauses)
        value = await self._fetchval(
            f"""
            SELECT COUNT(*)
            FROM scribe_entries
            WHERE {where_clause};
            """,
            *params,
        )
        return int(value or 0)

    async def count_query_entries(
        self,
        *,
        project: ProjectRecord,
        start: Optional[str] = None,
        end: Optional[str] = None,
        agents: Optional[List[str]] = None,
        emojis: Optional[List[str]] = None,
        message: Optional[str] = None,
        message_mode: str = "substring",
        case_sensitive: bool = False,
        meta_filters: Optional[Dict[str, str]] = None,
    ) -> int:
        clauses = ["project_id = $1"]
        params: List[Any] = [project.id]

        start_dt = _parse_time_filter(start)
        end_dt = _parse_time_filter(end)
        if start_dt is not None:
            params.append(start_dt)
            clauses.append(f"ts_iso >= ${len(params)}")
        if end_dt is not None:
            params.append(end_dt)
            clauses.append(f"ts_iso <= ${len(params)}")

        if agents:
            placeholders = _append_values(params, [agent for agent in agents if agent])
            if placeholders:
                clauses.append(f"agent IN ({placeholders})")

        if emojis:
            placeholders = _append_values(params, [emoji for emoji in emojis if emoji])
            if placeholders:
                clauses.append(f"emoji IN ({placeholders})")

        if meta_filters:
            for key, value in sorted(meta_filters.items()):
                params.append(json.dumps({key: value}, sort_keys=True))
                clauses.append(f"meta @> ${len(params)}::jsonb")

        # F5 fix: count shares the EXACT same predicate + ordering as
        # query_entries. substring/exact push the message clause into COUNT(*)
        # so the total is exhaustive and matches what pagination can surface;
        # ``regex`` uses the same bounded, newest-first scan window as the fetch.
        pushable = message_predicate_pushable(message, message_mode)
        if pushable:
            params.append(message)
            clause, _ = postgres_message_clause(
                message,
                f"${len(params)}",
                mode=message_mode,
                case_sensitive=case_sensitive,
            )
            clauses.append(clause)

        where_clause = " AND ".join(clauses)

        if pushable or not message:
            value = await self._fetchval(
                f"""
                SELECT COUNT(*)
                FROM scribe_entries
                WHERE {where_clause};
                """,
                *params,
            )
            return int(value or 0)

        # regex post-filter path: same scan cap + ordering as query_entries so
        # the count agrees with what pagination can actually surface.
        rows = await self._fetch(
            f"""
            SELECT message
            FROM scribe_entries
            WHERE {where_clause}
            ORDER BY ts_iso DESC
            LIMIT ${len(params) + 1};
            """,
            *params,
            _MESSAGE_POSTFILTER_SCAN_CAP,
        )
        matching_count = 0
        for row in rows:
            if message_matches(
                row["message"],
                message,
                mode=message_mode,
                case_sensitive=case_sensitive,
            ):
                matching_count += 1
        return matching_count

    async def upsert_dev_plan(
        self,
        *,
        project_id: int,
        project_name: str,
        plan_type: str,
        file_path: str,
        version: str = "1.0",
        metadata: Optional[Dict[str, Any]] = None,
    ) -> DevPlanRecord:
        row = await self._fetchrow(
            """
            INSERT INTO dev_plans (project_id, project_name, plan_type, file_path, version, metadata, updated_at)
            VALUES ($1, $2, $3, $4, $5, $6::jsonb, NOW())
            ON CONFLICT(project_id, plan_type) DO UPDATE SET
                file_path = EXCLUDED.file_path,
                version = EXCLUDED.version,
                metadata = EXCLUDED.metadata,
                updated_at = NOW()
            RETURNING id, project_id, project_name, plan_type, file_path, version, created_at, updated_at, metadata;
            """,
            project_id,
            project_name,
            plan_type,
            file_path,
            version,
            json.dumps(metadata or {}, sort_keys=True),
        )
        assert row is not None
        return DevPlanRecord(
            id=row["id"],
            project_id=row["project_id"],
            project_name=row["project_name"],
            plan_type=row["plan_type"],
            file_path=row["file_path"],
            version=row["version"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            metadata=_coerce_json(row["metadata"]) if row["metadata"] is not None else None,
        )

    async def upsert_phase(
        self,
        *,
        project_id: int,
        dev_plan_id: int,
        phase_number: int,
        phase_name: str,
        status: str = "planned",
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        deliverables_count: int = 0,
        deliverables_completed: int = 0,
        confidence_score: float = 0.0,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> PhaseRecord:
        row = await self._fetchrow(
            """
            INSERT INTO phases (
                project_id, dev_plan_id, phase_number, phase_name, status,
                start_date, end_date, deliverables_count, deliverables_completed,
                confidence_score, metadata
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11::jsonb)
            ON CONFLICT(project_id, phase_number) DO UPDATE SET
                phase_name = EXCLUDED.phase_name,
                status = EXCLUDED.status,
                start_date = EXCLUDED.start_date,
                end_date = EXCLUDED.end_date,
                deliverables_count = EXCLUDED.deliverables_count,
                deliverables_completed = EXCLUDED.deliverables_completed,
                confidence_score = EXCLUDED.confidence_score,
                metadata = EXCLUDED.metadata
            RETURNING id, project_id, dev_plan_id, phase_number, phase_name, status,
                      start_date, end_date, deliverables_count, deliverables_completed,
                      confidence_score, metadata;
            """,
            project_id,
            dev_plan_id,
            phase_number,
            phase_name,
            status,
            _parse_time_filter(start_date),
            _parse_time_filter(end_date),
            deliverables_count,
            deliverables_completed,
            confidence_score,
            json.dumps(metadata or {}, sort_keys=True),
        )
        assert row is not None
        return PhaseRecord(
            id=row["id"],
            project_id=row["project_id"],
            dev_plan_id=row["dev_plan_id"],
            phase_number=row["phase_number"],
            phase_name=row["phase_name"],
            status=row["status"],
            start_date=row["start_date"],
            end_date=row["end_date"],
            deliverables_count=row["deliverables_count"],
            deliverables_completed=row["deliverables_completed"],
            confidence_score=row["confidence_score"],
            metadata=_coerce_json(row["metadata"]) if row["metadata"] is not None else None,
        )

    async def store_benchmark(
        self,
        *,
        project_id: int,
        benchmark_type: str,
        test_name: str,
        metric_name: str,
        metric_value: float,
        metric_unit: str,
        test_parameters: Optional[Dict[str, Any]] = None,
        environment_info: Optional[Dict[str, Any]] = None,
        requirement_target: Optional[float] = None,
    ) -> BenchmarkRecord:
        requirement_met = (
            requirement_target is not None
            and (
                (benchmark_type in ["throughput", "hash_performance"] and metric_value >= requirement_target)
                or (benchmark_type in ["latency", "time"] and metric_value <= requirement_target)
                or (requirement_target > 0 and metric_value <= requirement_target)
                or (requirement_target < 0 and metric_value >= requirement_target)
            )
        )
        row = await self._fetchrow(
            """
            INSERT INTO benchmarks (
                project_id, benchmark_type, test_name, metric_name, metric_value, metric_unit,
                test_parameters, environment_info, requirement_target, requirement_met
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, $8::jsonb, $9, $10)
            RETURNING id, project_id, benchmark_type, test_name, metric_name, metric_value,
                      metric_unit, test_parameters, environment_info, test_timestamp,
                      requirement_target, requirement_met;
            """,
            project_id,
            benchmark_type,
            test_name,
            metric_name,
            metric_value,
            metric_unit,
            json.dumps(test_parameters or {}, sort_keys=True),
            json.dumps(environment_info or {}, sort_keys=True),
            requirement_target,
            requirement_met,
        )
        assert row is not None
        return BenchmarkRecord(
            id=row["id"],
            project_id=row["project_id"],
            benchmark_type=row["benchmark_type"],
            test_name=row["test_name"],
            metric_name=row["metric_name"],
            metric_value=row["metric_value"],
            metric_unit=row["metric_unit"],
            test_parameters=_coerce_json(row["test_parameters"]) if row["test_parameters"] is not None else None,
            environment_info=_coerce_json(row["environment_info"]) if row["environment_info"] is not None else None,
            test_timestamp=row["test_timestamp"],
            requirement_target=row["requirement_target"],
            requirement_met=bool(row["requirement_met"]),
        )

    async def get_project_benchmarks(
        self,
        *,
        project_id: int,
        benchmark_type: Optional[str] = None,
        limit: int = 100,
    ) -> List[BenchmarkRecord]:
        params: List[Any] = [project_id]
        query = """
            SELECT id, project_id, benchmark_type, test_name, metric_name, metric_value,
                   metric_unit, test_parameters, environment_info, test_timestamp,
                   requirement_target, requirement_met
            FROM benchmarks
            WHERE project_id = $1
        """
        if benchmark_type:
            params.append(benchmark_type)
            query += f" AND benchmark_type = ${len(params)}"
        params.append(limit)
        query += f" ORDER BY test_timestamp DESC LIMIT ${len(params)}"

        rows = await self._fetch(query, *params)
        return [
            BenchmarkRecord(
                id=row["id"],
                project_id=row["project_id"],
                benchmark_type=row["benchmark_type"],
                test_name=row["test_name"],
                metric_name=row["metric_name"],
                metric_value=row["metric_value"],
                metric_unit=row["metric_unit"],
                test_parameters=_coerce_json(row["test_parameters"]) if row["test_parameters"] is not None else None,
                environment_info=_coerce_json(row["environment_info"]) if row["environment_info"] is not None else None,
                test_timestamp=row["test_timestamp"],
                requirement_target=row["requirement_target"],
                requirement_met=bool(row["requirement_met"]),
            )
            for row in rows
        ]

    async def store_performance_metric(
        self,
        *,
        project_id: int,
        metric_category: str,
        metric_name: str,
        metric_value: float,
        metric_unit: str,
        baseline_value: Optional[float] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> PerformanceMetricsRecord:
        improvement_percentage = None
        if baseline_value is not None and baseline_value != 0:
            improvement_percentage = ((metric_value - baseline_value) / abs(baseline_value)) * 100

        row = await self._fetchrow(
            """
            INSERT INTO performance_metrics (
                project_id, metric_category, metric_name, metric_value, metric_unit,
                baseline_value, improvement_percentage, metadata
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb)
            RETURNING id, project_id, metric_category, metric_name, metric_value, metric_unit,
                      baseline_value, improvement_percentage, collection_timestamp, metadata;
            """,
            project_id,
            metric_category,
            metric_name,
            metric_value,
            metric_unit,
            baseline_value,
            improvement_percentage,
            json.dumps(metadata or {}, sort_keys=True),
        )
        assert row is not None
        return PerformanceMetricsRecord(
            id=row["id"],
            project_id=row["project_id"],
            metric_category=row["metric_category"],
            metric_name=row["metric_name"],
            metric_value=row["metric_value"],
            metric_unit=row["metric_unit"],
            baseline_value=row["baseline_value"],
            improvement_percentage=row["improvement_percentage"],
            collection_timestamp=row["collection_timestamp"],
            metadata=_coerce_json(row["metadata"]) if row["metadata"] is not None else None,
        )

    async def upsert_agent_session(
        self,
        agent_id: str,
        session_id: str,
        metadata: Optional[Dict[str, Any]],
    ) -> None:
        _ = metadata
        identity_string = f"{agent_id}:{session_id}:legacy"
        identity_key = hashlib.sha256(identity_string.encode("utf-8")).hexdigest()
        await self._execute(
            """
            INSERT INTO agent_sessions (
                session_id, identity_key, agent_name, agent_key, repo_root, mode, scope_key, created_at, last_active_at
            )
            VALUES ($1, $2, $3, $4, 'legacy', 'project', 'legacy', NOW(), NOW())
            ON CONFLICT(session_id) DO UPDATE SET
                last_active_at = NOW();
            """,
            session_id,
            identity_key,
            agent_id,
            agent_id,
        )

    async def fetch_agent_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        row = await self._fetchrow(
            """
            SELECT
                session_id, identity_key, agent_name, agent_key, repo_root,
                mode, scope_key, created_at, last_active_at, expires_at,
                recent_tools, session_started_at, last_activity_at
            FROM agent_sessions
            WHERE session_id = $1
            LIMIT 1;
            """,
            session_id,
        )
        if not row:
            return None

        return {
            "session_id": row["session_id"],
            "identity_key": row["identity_key"],
            "agent_name": row["agent_name"],
            "agent_key": row["agent_key"],
            "repo_root": row["repo_root"],
            "mode": row["mode"],
            "scope_key": row["scope_key"],
            "created_at": _to_iso(row["created_at"]),
            "last_active_at": _to_iso(row["last_active_at"]),
            "expires_at": _to_iso(row["expires_at"]),
            "recent_tools": _coerce_json_list(row["recent_tools"]),
            "session_started_at": _to_iso(row["session_started_at"]),
            "last_activity_at": _to_iso(row["last_activity_at"]),
        }

    async def upsert_session(
        self,
        *,
        session_id: str,
        transport_session_id: Optional[str] = None,
        agent_id: Optional[str] = None,
        repo_root: Optional[str] = None,
        mode: Optional[str] = None,
    ) -> None:
        mode_value = mode if mode in ("sentinel", "project") else "sentinel"
        normalized_repo = normalize_repo_root(repo_root) if repo_root else None
        try:
            await self._execute(
                """
                INSERT INTO scribe_sessions (
                    session_id, transport_session_id, agent_id, repo_root, mode, started_at, last_active_at
                )
                VALUES ($1, $2, $3, $4, $5, NOW(), NOW())
                ON CONFLICT(session_id) DO UPDATE SET
                    transport_session_id = COALESCE(EXCLUDED.transport_session_id, scribe_sessions.transport_session_id),
                    agent_id = COALESCE(EXCLUDED.agent_id, scribe_sessions.agent_id),
                    repo_root = COALESCE(EXCLUDED.repo_root, scribe_sessions.repo_root),
                    mode = EXCLUDED.mode,
                    last_active_at = NOW();
                """,
                session_id,
                transport_session_id,
                agent_id,
                normalized_repo,
                mode_value,
            )
        except asyncpg.UniqueViolationError as exc:
            if "idx_scribe_sessions_transport" in str(exc) or "transport_session_id" in str(exc):
                raise ConflictError(
                    "transport_session_id collision detected; refusing ambiguous session binding"
                ) from exc
            raise

    async def set_session_mode(self, session_id: str, mode: str) -> None:
        if mode not in ("sentinel", "project"):
            return
        await self._execute(
            """
            UPDATE scribe_sessions
            SET mode = $1, last_active_at = NOW()
            WHERE session_id = $2;
            """,
            mode,
            session_id,
        )

    async def get_session_mode(self, session_id: str) -> Optional[str]:
        value = await self._fetchval(
            "SELECT mode FROM scribe_sessions WHERE session_id = $1;",
            session_id,
        )
        return str(value) if value else None

    async def set_session_project(
        self,
        session_id: str,
        project_key: str,
        expected_generation: int | None = None,
    ) -> SessionBindingRecordV2:
        await self._ensure_schema()
        await self._ensure_repo_scoped_project_identity()  # as every lookup by key
        schema = self._schema_name  # Validated by PostgresPoolConfig.
        pool = await self._ensure_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                current = await self._lock_session_binding(conn, session_id, expected_generation)
                targets = await conn.fetch(
                    f'SELECT name, repo_root FROM "{schema}".scribe_projects '
                    "WHERE project_key = $1 FOR SHARE;",
                    project_key,
                )
                if len(targets) != 1:
                    raise ConflictError("Cannot bind session: unknown project_key")
                target = targets[0]
                wanted = ("resolved", project_key, target["name"])

                # The key alone names the target. A stored older spelling of the
                # name stays: the trigger reads a new name under an unchanged key
                # as a stale key.
                if current is not None and self._binding_identity(current)[:2] == wanted[:2]:
                    return self._binding_record(session_id, current, target["repo_root"])

                # Own parameters in both statements, never EXCLUDED: the insert
                # trigger may already have rewritten the proposed row.
                if current is None:
                    write = (
                        f'INSERT INTO "{schema}".session_projects '
                        "(session_id, project_name, project_key, updated_at) "
                        "VALUES ($1, $2, $3, NOW());"
                    )
                else:
                    write = (
                        f'UPDATE "{schema}".session_projects '
                        "SET project_name = $2, project_key = $3, updated_at = NOW() "
                        "WHERE session_id = $1;"
                    )
                await conn.execute(write, session_id, target["name"], project_key)

                # The classifier trigger decides what is stored and owns the generation.
                stored = await self._read_session_binding(conn, session_id)
                if stored is None or self._binding_identity(stored) != wanted:
                    raise ConflictError("Cannot bind session: the requested project was not stored")
                return self._binding_record(session_id, stored, target["repo_root"])

    async def clear_session_project(
        self,
        session_id: str,
        expected_generation: int | None = None,
    ) -> None:
        await self._ensure_schema()
        schema = self._schema_name
        pool = await self._ensure_pool()
        cleared = ("unresolved", None, None)
        async with pool.acquire() as conn:
            async with conn.transaction():
                current = await self._lock_session_binding(conn, session_id, expected_generation)
                if current is None or (
                    self._binding_identity(current) == cleared
                    and current["binding_state_reason"] == "project_name_absent"
                ):
                    return
                await conn.execute(
                    f'UPDATE "{schema}".session_projects '
                    "SET project_name = NULL, project_key = NULL, updated_at = NOW() "
                    "WHERE session_id = $1;",
                    session_id,
                )
                stored = await self._read_session_binding(conn, session_id)
                if (
                    stored is None
                    or self._binding_identity(stored) != cleared
                    or stored["binding_state_reason"] != "project_name_absent"
                ):
                    raise ConflictError("Cannot clear session binding: the row was not cleared")

    async def _lock_session_binding(
        self,
        conn: asyncpg.Connection,
        session_id: str,
        expected_generation: int | None,
    ) -> Optional[asyncpg.Record]:
        """Lock the session row, then its binding row, and check the expectation.

        The session lock serializes writers while no binding row exists yet. An
        absent row compares as generation 0.
        """
        session = await conn.fetchval(
            f'SELECT 1 FROM "{self._schema_name}".scribe_sessions '
            "WHERE session_id = $1 FOR NO KEY UPDATE;",
            session_id,
        )
        if session is None:
            raise ConflictError("Cannot change the project binding: unknown session_id")
        current = await self._read_session_binding(conn, session_id, lock=True)
        generation = 0 if current is None else current["binding_generation"]
        if expected_generation is not None and expected_generation != generation:
            raise ConflictError("Cannot change the project binding: stale expected_generation")
        return current

    async def _read_session_binding(
        self, conn: asyncpg.Connection, session_id: str, *, lock: bool = False
    ) -> Optional[asyncpg.Record]:
        return await conn.fetchrow(
            "SELECT project_name, project_key, binding_generation, binding_state, "
            "binding_state_reason, updated_at "
            f'FROM "{self._schema_name}".session_projects WHERE session_id = $1'
            f"{' FOR UPDATE' if lock else ''};",
            session_id,
        )

    @staticmethod
    def _binding_identity(row: asyncpg.Record) -> Tuple[str, Optional[str], Optional[str]]:
        return row["binding_state"], row["project_key"], row["project_name"]

    @staticmethod
    def _binding_record(
        session_id: str, row: asyncpg.Record, repo_root: str
    ) -> SessionBindingRecordV2:
        return SessionBindingRecordV2(
            caller_session_key_hash=hashlib.sha256(session_id.encode()).hexdigest(),
            project_key=row["project_key"],
            project_name=row["project_name"],
            canonical_repo_root=repo_root,
            binding_generation=row["binding_generation"],
            updated_at=row["updated_at"],
        )

    async def get_session_project(self, session_id: str) -> Optional[SessionBindingRecordV2]:
        row = await self._fetchrow(
            """
            SELECT b.project_name, b.project_key, b.binding_generation, b.updated_at,
                   p.repo_root
            FROM session_projects AS b
            JOIN scribe_projects AS p ON p.project_key = b.project_key
            WHERE b.session_id = $1 AND b.binding_state = 'resolved';
            """,
            session_id,
        )
        if not row:
            return None
        return self._binding_record(session_id, row, row["repo_root"])

    async def get_session_by_transport(self, transport_session_id: str) -> Optional[Dict[str, Any]]:
        row = await self._fetchrow(
            """
            WITH matches AS (
                SELECT session_id, transport_session_id, agent_id, repo_root, mode
                FROM scribe_sessions
                WHERE transport_session_id = $1
                ORDER BY last_active_at DESC
                LIMIT 2
            )
            SELECT session_id, transport_session_id, agent_id, repo_root, mode
            FROM matches
            WHERE (SELECT COUNT(*) FROM matches) = 1
            LIMIT 1;
            """,
            transport_session_id,
        )
        if not row:
            return None
        return {
            "session_id": row["session_id"],
            "transport_session_id": row["transport_session_id"],
            "agent_id": row["agent_id"],
            "repo_root": row["repo_root"],
            "mode": row["mode"],
        }

    async def upsert_agent_recent_project(self, agent_id: str, project_name: str) -> None:
        await self._execute(
            """
            INSERT INTO agent_recent_projects (agent_id, project_name, last_access_at)
            VALUES ($1, $2, NOW())
            ON CONFLICT(agent_id, project_name) DO UPDATE SET
                last_access_at = NOW();
            """,
            agent_id,
            project_name,
        )

    async def heartbeat_session(self, session_id: str) -> None:
        await self._execute(
            """
            UPDATE agent_sessions
            SET last_active_at = NOW()
            WHERE session_id = $1;
            """,
            session_id,
        )

    async def end_session(self, session_id: str) -> None:
        await self._execute(
            """
            UPDATE agent_sessions
            SET expires_at = NOW(), last_active_at = NOW()
            WHERE session_id = $1;
            """,
            session_id,
        )
        await self._execute(
            """
            UPDATE scribe_sessions
            SET transport_session_id = NULL, last_active_at = NOW()
            WHERE session_id = $1;
            """,
            session_id,
        )

    async def get_agent_project(self, agent_id: str) -> Optional[Dict[str, Any]]:
        row = await self._fetchrow(
            """
            SELECT agent_id, project_name, version, updated_at, updated_by, session_id
            FROM agent_projects
            WHERE agent_id = $1;
            """,
            agent_id,
        )
        if not row:
            return None
        return {
            "agent_id": row["agent_id"],
            "project_name": row["project_name"],
            "version": row["version"],
            "updated_at": _to_iso(row["updated_at"]),
            "updated_by": row["updated_by"],
            "session_id": row["session_id"],
        }

    async def set_agent_project(
        self,
        agent_id: str,
        project_name: Optional[str],
        expected_version: Optional[int],
        updated_by: str,
        session_id: str,
    ) -> Dict[str, Any]:
        if expected_version is not None:
            row = await self._fetchrow(
                """
                UPDATE agent_projects
                SET project_name = $1,
                    version = version + 1,
                    updated_at = NOW(),
                    updated_by = $2,
                    session_id = $3
                WHERE agent_id = $4 AND version = $5
                RETURNING agent_id, project_name, version, updated_at, updated_by, session_id;
                """,
                project_name,
                updated_by,
                session_id,
                agent_id,
                expected_version,
            )
            if not row:
                raise ConflictError(
                    f"Version conflict for agent {agent_id}: expected version {expected_version}"
                )
        else:
            row = await self._fetchrow(
                """
                INSERT INTO agent_projects (agent_id, project_name, version, updated_at, updated_by, session_id)
                VALUES ($1, $2, 1, NOW(), $3, $4)
                ON CONFLICT(agent_id) DO UPDATE SET
                    project_name = EXCLUDED.project_name,
                    version = agent_projects.version + 1,
                    updated_at = NOW(),
                    updated_by = EXCLUDED.updated_by,
                    session_id = EXCLUDED.session_id
                RETURNING agent_id, project_name, version, updated_at, updated_by, session_id;
                """,
                agent_id,
                project_name,
                updated_by,
                session_id,
            )
        assert row is not None
        return {
            "agent_id": row["agent_id"],
            "project_name": row["project_name"],
            "version": row["version"],
            "updated_at": _to_iso(row["updated_at"]),
            "updated_by": row["updated_by"],
            "session_id": row["session_id"],
        }

    async def update_session_activity(
        self,
        session_id: str,
        tool_name: str,
        timestamp: str,
    ) -> None:
        row = await self._fetchrow(
            """
            SELECT recent_tools, session_started_at
            FROM agent_sessions
            WHERE session_id = $1;
            """,
            session_id,
        )
        if not row:
            return

        recent_tools = _coerce_json_list(row.get("recent_tools"))
        recent_tools.insert(0, tool_name)
        recent_tools = recent_tools[:10]

        parsed_ts = _parse_time_filter(timestamp) or utcnow()
        session_started = row["session_started_at"] or parsed_ts

        await self._execute(
            """
            UPDATE agent_sessions
            SET recent_tools = $1::jsonb,
                last_activity_at = $2,
                session_started_at = $3
            WHERE session_id = $4;
            """,
            json.dumps(recent_tools),
            parsed_ts,
            session_started,
            session_id,
        )

    async def get_session_activity(self, session_id: str) -> Optional[Dict[str, Any]]:
        row = await self._fetchrow(
            """
            SELECT recent_tools, session_started_at, last_activity_at
            FROM agent_sessions
            WHERE session_id = $1;
            """,
            session_id,
        )
        if not row:
            return None
        return {
            "recent_tools": _coerce_json_list(row.get("recent_tools")),
            "session_started_at": _to_iso(row.get("session_started_at")),
            "last_activity_at": _to_iso(row.get("last_activity_at")),
        }

    async def get_or_create_agent_session(
        self,
        identity_key: str,
        agent_name: str,
        agent_key: str,
        repo_root: str,
        mode: str,
        scope_key: str,
        ttl_hours: int = 24,
    ) -> str:
        expires_at = datetime.now(timezone.utc) + timedelta(hours=ttl_hours)

        existing = await self._fetchrow(
            """
            SELECT session_id
            FROM agent_sessions
            WHERE identity_key = $1;
            """,
            identity_key,
        )
        if existing and existing["session_id"]:
            await self._execute(
                """
                UPDATE agent_sessions
                SET last_active_at = NOW(),
                    expires_at = $1
                WHERE identity_key = $2;
                """,
                expires_at,
                identity_key,
            )
            return str(existing["session_id"])

        session_id = str(uuid.uuid4())
        row = await self._fetchrow(
            """
            INSERT INTO agent_sessions (
                session_id, identity_key, agent_name, agent_key, repo_root, mode, scope_key,
                created_at, last_active_at, expires_at
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, NOW(), NOW(), $8)
            ON CONFLICT(identity_key) DO UPDATE SET
                last_active_at = NOW(),
                expires_at = EXCLUDED.expires_at
            RETURNING session_id;
            """,
            session_id,
            identity_key,
            agent_name,
            agent_key,
            normalize_repo_root(repo_root),
            mode,
            scope_key,
            expires_at,
        )
        if row and row["session_id"]:
            return str(row["session_id"])

        recovery = await self._fetchrow(
            """
            SELECT session_id
            FROM agent_sessions
            WHERE agent_key = $1 AND repo_root = $2 AND mode = $3 AND scope_key = $4
            ORDER BY last_active_at DESC
            LIMIT 1;
            """,
            agent_key,
            normalize_repo_root(repo_root),
            mode,
            scope_key,
        )
        if recovery and recovery["session_id"]:
            return str(recovery["session_id"])

        raise RuntimeError(
            f"Failed to retrieve session for identity_key: {identity_key} "
            f"(agent_key={agent_key}, mode={mode}, scope_key={scope_key})"
        )

    async def cleanup_expired_sessions(self, batch_size: int = 100) -> int:
        row = await self._fetchrow(
            """
            WITH to_delete AS (
                SELECT session_id
                FROM agent_sessions
                WHERE expires_at IS NOT NULL AND expires_at < NOW()
                LIMIT $1
            ),
            deleted AS (
                DELETE FROM agent_sessions
                WHERE session_id IN (SELECT session_id FROM to_delete)
                RETURNING 1
            )
            SELECT COUNT(*)::int AS count
            FROM deleted;
            """,
            batch_size,
        )
        return int(row["count"]) if row else 0

    async def record_reminder_shown(
        self,
        session_id: str,
        reminder_hash: str,
        project_root: Optional[str] = None,
        agent_id: Optional[str] = None,
        tool_name: Optional[str] = None,
        reminder_key: Optional[str] = None,
        operation_status: str = "neutral",
        context_metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        start_time = asyncio.get_running_loop().time()
        await self._execute(
            """
            INSERT INTO reminder_history (
                session_id, reminder_hash, project_root, agent_id, tool_name,
                reminder_key, shown_at, operation_status, context_metadata
            )
            VALUES ($1, $2, $3, $4, $5, $6, NOW(), $7, $8::jsonb);
            """,
            session_id,
            reminder_hash,
            project_root,
            agent_id,
            tool_name,
            reminder_key,
            operation_status,
            json.dumps(context_metadata or {}, sort_keys=True),
        )
        elapsed_ms = (asyncio.get_running_loop().time() - start_time) * 1000
        if elapsed_ms > SLOW_QUERY_THRESHOLD_MS:
            LOGGER.warning(
                "Slow reminder query: record_reminder_shown took %.2fms (threshold: %.2fms) [session=%s...]",
                elapsed_ms,
                SLOW_QUERY_THRESHOLD_MS,
                session_id[:16],
            )

    async def check_reminder_cooldown(
        self,
        session_id: str,
        reminder_hash: str,
        cooldown_minutes: int = 15,
    ) -> bool:
        start_time = asyncio.get_running_loop().time()
        value = await self._fetchval(
            """
            SELECT COUNT(*)
            FROM reminder_history
            WHERE session_id = $1
              AND reminder_hash = $2
              AND shown_at > NOW() - ($3 * INTERVAL '1 minute');
            """,
            session_id,
            reminder_hash,
            max(int(cooldown_minutes), 0),
        )
        elapsed_ms = (asyncio.get_running_loop().time() - start_time) * 1000
        if elapsed_ms > SLOW_QUERY_THRESHOLD_MS:
            LOGGER.warning(
                "Slow reminder query: check_reminder_cooldown took %.2fms (threshold: %.2fms) [session=%s...]",
                elapsed_ms,
                SLOW_QUERY_THRESHOLD_MS,
                session_id[:16],
            )
        return int(value or 0) > 0

    async def get_reminder_history(
        self,
        *,
        project_root: Optional[str] = None,
        agent_id: Optional[str] = None,
        category: Optional[str] = None,
        limit: int = 20,
    ) -> List[Dict[str, Any]]:
        predicates: List[str] = []
        params: List[Any] = []

        if project_root:
            params.append(project_root)
            predicates.append(f"project_root = ${len(params)}")
        if agent_id:
            params.append(agent_id)
            predicates.append(f"agent_id = ${len(params)}")
        if category:
            params.append(f"{category}.%")
            predicates.append(f"reminder_key LIKE ${len(params)}")

        params.append(max(1, min(int(limit), 200)))
        where_sql = " AND ".join(predicates) if predicates else "TRUE"
        limit_placeholder = f"${len(params)}"

        rows = await self._fetch(
            f"""
            SELECT id, session_id, reminder_hash, project_root, agent_id, tool_name,
                   reminder_key, shown_at, operation_status, context_metadata
            FROM reminder_history
            WHERE {where_sql}
            ORDER BY shown_at DESC
            LIMIT {limit_placeholder};
            """,
            *params,
        )

        history: List[Dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            raw_context = item.get("context_metadata")
            if isinstance(raw_context, str) and raw_context:
                try:
                    item["context_metadata"] = json.loads(raw_context)
                except json.JSONDecodeError:
                    pass
            history.append(item)
        return history

    async def clear_reminder_history(
        self,
        *,
        project_root: Optional[str] = None,
        agent_id: Optional[str] = None,
    ) -> int:
        predicates: List[str] = []
        params: List[Any] = []

        if project_root:
            params.append(project_root)
            predicates.append(f"project_root = ${len(params)}")
        if agent_id:
            params.append(agent_id)
            predicates.append(f"agent_id = ${len(params)}")

        where_sql = " AND ".join(predicates) if predicates else "TRUE"
        row = await self._fetchrow(
            f"""
            WITH deleted AS (
                DELETE FROM reminder_history
                WHERE {where_sql}
                RETURNING 1
            )
            SELECT COUNT(*)::int AS count
            FROM deleted;
            """,
            *params,
        )
        return int(row["count"]) if row else 0

    async def cleanup_reminder_history(self, cutoff_hours: int = 168) -> int:
        start_time = asyncio.get_running_loop().time()
        row = await self._fetchrow(
            """
            WITH deleted AS (
                DELETE FROM reminder_history
                WHERE shown_at < NOW() - ($1 * INTERVAL '1 hour')
                RETURNING 1
            )
            SELECT COUNT(*)::int AS count
            FROM deleted;
            """,
            max(int(cutoff_hours), 0),
        )
        deleted = int(row["count"]) if row else 0
        elapsed_ms = (asyncio.get_running_loop().time() - start_time) * 1000
        if elapsed_ms > 100.0:
            LOGGER.warning(
                "Slow reminder query: cleanup_reminder_history took %.2fms (threshold: 100.00ms) [deleted=%d records]",
                elapsed_ms,
                deleted,
            )
        return deleted

    async def record_tool_call(
        self,
        session_id: str,
        tool_name: str,
        duration_ms: Optional[float] = None,
        status: str = "success",
        format_requested: Optional[str] = None,
        project_name: Optional[str] = None,
        agent_id: Optional[str] = None,
        error_message: Optional[str] = None,
        response_size_bytes: Optional[int] = None,
        repo_root: Optional[str] = None,
        correlation_id: Optional[str] = None,
        measurement_scope: Optional[str] = None,
    ) -> None:
        try:
            await self._execute(
                """
                INSERT INTO tool_calls (
                    session_id, tool_name, timestamp, duration_ms, status,
                    format_requested, project_name, agent_id, error_message, response_size_bytes,
                    repo_root, correlation_id, measurement_scope
                )
                VALUES ($1, $2, NOW(), $3, $4, $5, $6, $7, $8, $9, $10, $11, $12);
                """,
                session_id,
                tool_name,
                duration_ms,
                status,
                format_requested,
                project_name,
                agent_id,
                error_message,
                response_size_bytes,
                normalize_repo_root(repo_root) if repo_root else None,
                correlation_id,
                measurement_scope,
            )
        except Exception as exc:
            LOGGER.error("Failed to record tool call: %s", exc)

    def record_tool_call_sync(
        self,
        *,
        session_id: str,
        tool_name: str,
        duration_ms: Optional[float] = None,
        status: str = "success",
        format_requested: Optional[str] = None,
        project_name: Optional[str] = None,
        agent_id: Optional[str] = None,
        error_message: Optional[str] = None,
        response_size_bytes: Optional[int] = None,
        repo_root: Optional[str] = None,
        correlation_id: Optional[str] = None,
        measurement_scope: Optional[str] = None,
    ) -> None:
        async def _write() -> None:
            loop = asyncio.get_running_loop()
            previous_handler = loop.get_exception_handler()

            def _handle_asyncpg_shutdown_future(
                active_loop: asyncio.AbstractEventLoop,
                context: Dict[str, Any],
            ) -> None:
                if _is_asyncpg_shutdown_future(context):
                    return
                if previous_handler is not None:
                    previous_handler(active_loop, context)
                else:
                    active_loop.default_exception_handler(context)

            loop.set_exception_handler(_handle_asyncpg_shutdown_future)
            conn = await asyncpg.connect(
                self._dsn,
                timeout=COMMAND_TIMEOUT_SECONDS,
                command_timeout=COMMAND_TIMEOUT_SECONDS,
                server_settings={"search_path": f"{self._schema_name},public"},
            )

            async def _bootstrap() -> None:
                await ensure_schema_on_connection(
                    conn=conn,
                    schema_name=self._schema_name,
                    schema_path=SCHEMA_PATH,
                )
                # Same DDL as _ensure_schema, whose lock and pool belong to the
                # main loop and cannot be used from this thread's loop.
                self._schema_ready = True

            async def _insert() -> None:
                await conn.execute(
                    """
                    INSERT INTO tool_calls (
                        session_id, tool_name, timestamp, duration_ms, status,
                        format_requested, project_name, agent_id, error_message, response_size_bytes,
                        repo_root, correlation_id, measurement_scope
                    )
                    VALUES ($1, $2, NOW(), $3, $4, $5, $6, $7, $8, $9, $10, $11, $12);
                    """,
                    session_id,
                    tool_name,
                    duration_ms,
                    status,
                    format_requested,
                    project_name,
                    agent_id,
                    error_message,
                    response_size_bytes,
                    normalize_repo_root(repo_root) if repo_root else None,
                    correlation_id,
                    measurement_scope,
                )

            try:
                # The bootstrap takes the schema's lock and replaces a trigger,
                # so an entry runs it only while this storage has no schema yet.
                if not self._schema_ready:
                    await _bootstrap()
                try:
                    await _insert()
                except asyncpg.UndefinedTableError:
                    # The schema or the table was dropped since. Not ready
                    # until the rebuild succeeds, or a failed one would stick.
                    self._schema_ready = False
                    await _bootstrap()
                    await _insert()
            finally:
                await conn.close()

        try:
            asyncio.run(_write())
        except Exception as exc:
            LOGGER.warning("SQL tool logging failed in background thread: %s", exc)

    async def get_session_tool_calls(
        self,
        session_id: str,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        params: List[Any] = [session_id]
        query = """
            SELECT id, tool_name, timestamp, duration_ms, status,
                   format_requested, project_name, agent_id, error_message, response_size_bytes,
                   repo_root, correlation_id, measurement_scope
            FROM tool_calls
            WHERE session_id = $1
            ORDER BY timestamp DESC
        """
        if limit is not None:
            params.append(int(limit))
            query += f" LIMIT ${len(params)}"
        rows = await self._fetch(query, *params)
        return [
            {
                "id": row["id"],
                "tool_name": row["tool_name"],
                "timestamp": _to_iso(row["timestamp"]),
                "duration_ms": row["duration_ms"],
                "status": row["status"],
                "format_requested": row["format_requested"],
                "project_name": row["project_name"],
                "agent_id": row["agent_id"],
                "error_message": row["error_message"],
                "response_size_bytes": row["response_size_bytes"],
                "repo_root": row["repo_root"],
                "correlation_id": row["correlation_id"],
                "measurement_scope": row["measurement_scope"],
            }
            for row in rows
        ]

    async def get_tool_metrics(
        self,
        tool_name: Optional[str] = None,
        project_name: Optional[str] = None,
        time_range_hours: Optional[int] = 24,
    ) -> Dict[str, Any]:
        clauses: List[str] = []
        params: List[Any] = []

        if tool_name:
            params.append(tool_name)
            clauses.append(f"tool_name = ${len(params)}")
        if project_name:
            params.append(project_name)
            clauses.append(f"project_name = ${len(params)}")
        if time_range_hours:
            params.append(max(int(time_range_hours), 0))
            clauses.append(f"timestamp >= NOW() - (${len(params)} * INTERVAL '1 hour')")

        where_sql = " AND ".join(clauses) if clauses else "TRUE"
        row = await self._fetchrow(
            f"""
            SELECT
                COUNT(*)::int AS total_calls,
                COALESCE(SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END), 0)::int AS success_count,
                COALESCE(SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END), 0)::int AS error_count,
                AVG(duration_ms) AS avg_duration_ms,
                SUM(response_size_bytes)::bigint AS total_response_bytes,
                percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms)
                    FILTER (WHERE duration_ms IS NOT NULL) AS p95_duration_ms
            FROM tool_calls
            WHERE {where_sql};
            """,
            *params,
        )

        if not row:
            return {
                "total_calls": 0,
                "success_count": 0,
                "error_count": 0,
                "avg_duration_ms": None,
                "total_response_bytes": None,
                "p95_duration_ms": None,
            }

        return {
            "total_calls": int(row["total_calls"] or 0),
            "success_count": int(row["success_count"] or 0),
            "error_count": int(row["error_count"] or 0),
            "avg_duration_ms": float(row["avg_duration_ms"]) if row["avg_duration_ms"] is not None else None,
            "total_response_bytes": int(row["total_response_bytes"]) if row["total_response_bytes"] is not None else None,
            "p95_duration_ms": float(row["p95_duration_ms"]) if row["p95_duration_ms"] is not None else None,
        }

    async def insert_bridge(
        self,
        bridge_id: str,
        name: str,
        version: str,
        manifest_json: str,
        state: str,
    ) -> None:
        await self._execute(
            """
            INSERT INTO scribe_bridges (bridge_id, name, version, manifest_json, state)
            VALUES ($1, $2, $3, $4::jsonb, $5)
            ON CONFLICT(bridge_id) DO UPDATE SET
                name = EXCLUDED.name,
                version = EXCLUDED.version,
                manifest_json = EXCLUDED.manifest_json,
                state = EXCLUDED.state;
            """,
            bridge_id,
            name,
            version,
            manifest_json,
            state,
        )

    async def update_bridge_state(self, bridge_id: str, state: str) -> None:
        await self._execute(
            """
            UPDATE scribe_bridges
            SET state = $1
            WHERE bridge_id = $2;
            """,
            state,
            bridge_id,
        )

    async def update_bridge_health(
        self,
        bridge_id: str,
        health_json: str,
        error: Optional[str] = None,
    ) -> None:
        await self._execute(
            """
            UPDATE scribe_bridges
            SET health_json = $1::jsonb,
                last_health_check = NOW(),
                last_error = $2
            WHERE bridge_id = $3;
            """,
            health_json,
            error,
            bridge_id,
        )

    async def fetch_bridge(self, bridge_id: str) -> Optional[Dict[str, Any]]:
        row = await self._fetchrow(
            """
            SELECT bridge_id, name, version, manifest_json, state,
                   health_json, registered_at, last_health_check, last_error
            FROM scribe_bridges
            WHERE bridge_id = $1;
            """,
            bridge_id,
        )
        if not row:
            return None
        return {
            "bridge_id": row["bridge_id"],
            "name": row["name"],
            "version": row["version"],
            "manifest_json": row["manifest_json"],
            "state": row["state"],
            "health_json": row["health_json"],
            "registered_at": _to_iso(row["registered_at"]),
            "last_health_check": _to_iso(row["last_health_check"]),
            "last_error": row["last_error"],
        }

    async def list_bridges(self, state: Optional[str] = None) -> List[Dict[str, Any]]:
        if state:
            rows = await self._fetch(
                """
                SELECT bridge_id, name, version, manifest_json, state,
                       health_json, registered_at, last_health_check, last_error
                FROM scribe_bridges
                WHERE state = $1
                ORDER BY registered_at DESC;
                """,
                state,
            )
        else:
            rows = await self._fetch(
                """
                SELECT bridge_id, name, version, manifest_json, state,
                       health_json, registered_at, last_health_check, last_error
                FROM scribe_bridges
                ORDER BY registered_at DESC;
                """
            )
        return [
            {
                "bridge_id": row["bridge_id"],
                "name": row["name"],
                "version": row["version"],
                "manifest_json": row["manifest_json"],
                "state": row["state"],
                "health_json": row["health_json"],
                "registered_at": _to_iso(row["registered_at"]),
                "last_health_check": _to_iso(row["last_health_check"]),
                "last_error": row["last_error"],
            }
            for row in rows
        ]

    async def delete_bridge(self, bridge_id: str) -> None:
        await self._execute(
            """
            DELETE FROM scribe_bridges
            WHERE bridge_id = $1;
            """,
            bridge_id,
        )

    async def archive_entries(
        self,
        project_id: Optional[int] = None,
        retention_days: int = 90,
    ) -> int:
        cutoff_date = datetime.now(timezone.utc) - timedelta(days=retention_days)
        clauses = ["ts_iso < $1"]
        params: List[Any] = [cutoff_date]
        if project_id is not None:
            params.append(project_id)
            clauses.append(f"project_id = ${len(params)}")
        where_clause = " AND ".join(clauses)

        count_value = await self._fetchval(
            f"""
            SELECT COUNT(*)
            FROM scribe_entries
            WHERE {where_clause};
            """,
            *params,
        )
        await self._execute(
            f"""
            INSERT INTO scribe_entries_archive (
                id, project_id, ts, ts_iso, emoji, agent, message, meta,
                raw_line, sha256, log_type, priority, category, confidence
            )
            SELECT
                id, project_id, ts, ts_iso, emoji, agent, message, meta,
                raw_line, sha256, log_type, priority, category, confidence
            FROM scribe_entries
            WHERE {where_clause}
            ON CONFLICT (id) DO NOTHING;
            """,
            *params,
        )
        return int(count_value or 0)

    async def cleanup_old_entries(
        self,
        project_id: Optional[int] = None,
        retention_days: int = 90,
        archive: bool = True,
    ) -> int:
        cutoff_date = datetime.now(timezone.utc) - timedelta(days=retention_days)
        clauses = ["ts_iso < $1"]
        params: List[Any] = [cutoff_date]
        if project_id is not None:
            params.append(project_id)
            clauses.append(f"project_id = ${len(params)}")
        where_clause = " AND ".join(clauses)

        if archive:
            await self._execute(
                f"""
                INSERT INTO scribe_entries_archive (
                    id, project_id, ts, ts_iso, emoji, agent, message, meta,
                    raw_line, sha256, log_type, priority, category, confidence
                )
                SELECT
                    id, project_id, ts, ts_iso, emoji, agent, message, meta,
                    raw_line, sha256, log_type, priority, category, confidence
                FROM scribe_entries
                WHERE {where_clause}
                ON CONFLICT (id) DO NOTHING;
                """,
                *params,
            )

        count_value = await self._fetchval(
            f"""
            SELECT COUNT(*)
            FROM scribe_entries
            WHERE {where_clause};
            """,
            *params,
        )
        await self._execute(
            f"""
            DELETE FROM scribe_entries
            WHERE {where_clause};
            """,
            *params,
        )
        return int(count_value or 0)

    async def migrate_add_docs_json_column(self) -> bool:
        return await pg_migrations.migrate_add_docs_json_column(
            execute_fn=self._execute,
        )

    async def backfill_docs_json_from_state(self, state_path: Path) -> int:
        return await pg_migrations.backfill_docs_json_from_state(
            execute_fn=self._execute,
            state_path=state_path,
            logger=LOGGER,
        )

    async def _ensure_column(self, table: str, column: str, definition: str) -> None:
        await pg_migrations.ensure_column(
            fetchval_fn=self._fetchval,
            execute_fn=self._execute,
            table=table,
            column=column,
            definition=definition,
            schema_name=self._schema_name,
        )

    async def _migration_completed(self, name: str) -> bool:
        if name in self._completed_migrations:
            return True
        completed = await pg_migrations.migration_completed(self._fetchval, name)
        if completed:
            self._completed_migrations.add(name)
        return completed

    async def _mark_migration_complete(self, name: str) -> None:
        await pg_migrations.mark_migration_complete(self._execute, name)
        self._completed_migrations.add(name)

    async def _run_migration(self, name: str, coro) -> bool:
        return await pg_migrations.run_migration(
            name=name,
            migration_coro=coro,
            fetchval_fn=self._fetchval,
            execute_fn=self._execute,
            logger=LOGGER,
        )

    async def _ensure_pool(self) -> asyncpg.Pool:
        return await self._internals.ensure_pool()

    async def _ensure_schema(self) -> None:
        self._schema_ready = await ensure_schema(
            pool_provider=self._ensure_pool,
            schema_lock=self._schema_lock,
            schema_ready=self._schema_ready,
            schema_name=self._schema_name,
            schema_path=SCHEMA_PATH,
        )

    async def _ensure_repo_scoped_project_identity(self) -> None:
        if self._project_identity_ready:
            return
        async with self._project_identity_lock:
            if self._project_identity_ready:
                return
            await self._initialize_repo_scoped_project_identity()
            # Publish only after every DDL, backfill and index step succeeds.
            self._project_identity_ready = True

    async def _initialize_repo_scoped_project_identity(self) -> None:
        await self._ensure_column("scribe_projects", "repo_id", "TEXT")
        await self._ensure_column("scribe_projects", "project_key", "TEXT")
        await self._execute(
            "ALTER TABLE agent_projects DROP CONSTRAINT IF EXISTS agent_projects_project_name_fkey;"
        )
        await self._execute(
            "ALTER TABLE session_projects DROP CONSTRAINT IF EXISTS session_projects_project_name_fkey;"
        )
        await self._execute(
            "ALTER TABLE agent_recent_projects DROP CONSTRAINT IF EXISTS agent_recent_projects_project_name_fkey;"
        )
        await self._execute(
            "ALTER TABLE scribe_projects DROP CONSTRAINT IF EXISTS scribe_projects_name_key;"
        )
        await self._execute("DROP INDEX IF EXISTS scribe_projects_name_key;")
        await self._backfill_missing_repo_scoped_project_identity()
        await self._execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_scribe_projects_project_key_unique ON scribe_projects(project_key);"
        )
        await self._execute(
            "CREATE INDEX IF NOT EXISTS idx_scribe_projects_name_repo_id ON scribe_projects(name, repo_id);"
        )

    async def _backfill_missing_repo_scoped_project_identity(self) -> None:
        assigned_rows = await self._fetch(
            """
            SELECT project_key
            FROM scribe_projects
            WHERE project_key IS NOT NULL
              AND project_key != '';
            """
        )
        rows = await self._fetch(
            """
            SELECT id, name, repo_root
            FROM scribe_projects
            WHERE (repo_id IS NULL OR project_key IS NULL)
              AND repo_root IS NOT NULL
            ORDER BY id;
            """
        )
        assigned_project_keys: set[str] = {
            str(row["project_key"])
            for row in assigned_rows
            if row.get("project_key")
        }
        for row in rows:
            normalized_root = normalize_repo_root(str(row["repo_root"]))
            project_key = compute_project_key(
                repo_root=normalized_root,
                project_name=str(row["name"]),
            )
            if project_key in assigned_project_keys:
                project_key = compute_legacy_project_key(
                    repo_root=normalized_root,
                    project_name=str(row["name"]),
                    row_id=int(row["id"]),
                )
            assigned_project_keys.add(project_key)
            await self._backfill_repo_scoped_project_identity_for_row(
                row_id=int(row["id"]),
                name=str(row["name"]),
                repo_root=str(row["repo_root"]),
                project_key=project_key,
            )

    async def _backfill_repo_scoped_project_identity_for_row(
        self,
        *,
        row_id: int,
        name: str,
        repo_root: str,
        project_key: Optional[str] = None,
    ) -> None:
        normalized_root = normalize_repo_root(repo_root)
        effective_project_key = project_key or compute_project_key(
            repo_root=normalized_root,
            project_name=name,
        )
        await self._execute(
            """
            UPDATE scribe_projects
            SET repo_root = $1, repo_id = $2, project_key = $3, updated_at = NOW()
            WHERE id = $4;
            """,
            normalized_root,
            compute_repo_id(normalized_root),
            effective_project_key,
            row_id,
        )

    async def _ensure_repo_scope_grants_schema(self) -> None:
        await self._execute(
            """
            CREATE TABLE IF NOT EXISTS repo_scope_grants (
                grant_id TEXT PRIMARY KEY,
                authoritative_session_key TEXT NOT NULL,
                repo_root TEXT NOT NULL,
                repo_id TEXT NOT NULL,
                reason TEXT NOT NULL,
                expires_at TIMESTAMPTZ NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """
        )
        await self._execute(
            """
            CREATE INDEX IF NOT EXISTS idx_repo_scope_grants_expires_at
            ON repo_scope_grants(expires_at);
            """
        )

    async def _ensure_case_registry_schema(self) -> None:
        await self._execute(
            """
            CREATE TABLE IF NOT EXISTS case_registry (
                case_id TEXT NOT NULL,
                case_type TEXT NOT NULL,
                project_name TEXT NOT NULL,
                repo_root TEXT NOT NULL,
                repo_id TEXT NOT NULL,
                project_key TEXT NOT NULL,
                doc_type TEXT NOT NULL,
                doc_name TEXT NOT NULL,
                doc_path TEXT NOT NULL,
                title TEXT,
                status TEXT,
                severity TEXT,
                source_tool TEXT,
                metadata JSONB,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (project_key, case_id)
            );
            """
        )
        await self._execute(
            "ALTER TABLE case_registry DROP CONSTRAINT IF EXISTS case_registry_pkey;"
        )
        await self._execute(
            """
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1
                    FROM pg_constraint
                    WHERE conname = 'case_registry_project_key_case_id_key'
                ) THEN
                    ALTER TABLE case_registry
                    ADD CONSTRAINT case_registry_project_key_case_id_key UNIQUE(project_key, case_id);
                END IF;
            END
            $$;
            """
        )
        await self._execute(
            "CREATE INDEX IF NOT EXISTS idx_case_registry_repo_project ON case_registry(repo_id, project_name);"
        )
        await self._execute(
            "CREATE INDEX IF NOT EXISTS idx_case_registry_case_type ON case_registry(case_type);"
        )
        await self._execute(
            "CREATE INDEX IF NOT EXISTS idx_case_registry_project_key ON case_registry(project_key);"
        )

    async def _execute(self, query: str, *params: Any) -> str:
        await self._ensure_schema()
        pool = await self._ensure_pool()
        async with pool.acquire() as conn:
            return await conn.execute(query, *params)

    async def _fetchrow(self, query: str, *params: Any) -> Optional[asyncpg.Record]:
        await self._ensure_schema()
        pool = await self._ensure_pool()
        async with pool.acquire() as conn:
            return await conn.fetchrow(query, *params)

    async def _fetch(self, query: str, *params: Any) -> List[asyncpg.Record]:
        await self._ensure_schema()
        pool = await self._ensure_pool()
        async with pool.acquire() as conn:
            return await conn.fetch(query, *params)

    async def _fetchval(self, query: str, *params: Any) -> Any:
        await self._ensure_schema()
        pool = await self._ensure_pool()
        async with pool.acquire() as conn:
            return await conn.fetchval(query, *params)

    async def _fetch_project_row(
        self,
        name: str,
        *,
        repo_root: Optional[str] = None,
        project_key: Optional[str] = None,
    ) -> Optional[asyncpg.Record]:
        await self._ensure_repo_scoped_project_identity()
        if project_key:
            return await self._fetchrow(
                """
                SELECT id, name, repo_root, repo_id, project_key, progress_log_path, docs_json, created_at, updated_at, bridge_id, bridge_managed
                FROM scribe_projects
                WHERE project_key = $1;
                """,
                project_key,
            )
        if repo_root:
            scoped_key = compute_project_key(
                repo_root=normalize_repo_root(repo_root),
                project_name=name,
            )
            return await self._fetchrow(
                """
                SELECT id, name, repo_root, repo_id, project_key, progress_log_path, docs_json, created_at, updated_at, bridge_id, bridge_managed
                FROM scribe_projects
                WHERE project_key = $1;
                """,
                scoped_key,
            )

        count = await self._fetchval("SELECT COUNT(*) FROM scribe_projects WHERE name = $1;", name)
        if int(count or 0) > 1:
            return None
        row = await self._fetchrow(
            """
            SELECT id, name, repo_root, repo_id, project_key, progress_log_path, docs_json, created_at, updated_at, bridge_id, bridge_managed
            FROM scribe_projects
            WHERE name = $1;
            """,
            name,
        )
        if row and (not row.get("repo_id") or not row.get("project_key")):
            await self._backfill_repo_scoped_project_identity_for_row(
                row_id=int(row["id"]),
                name=str(row["name"]),
                repo_root=str(row["repo_root"]),
            )
            row = await self._fetchrow(
                """
                SELECT id, name, repo_root, repo_id, project_key, progress_log_path, docs_json, created_at, updated_at, bridge_id, bridge_managed
                FROM scribe_projects
                WHERE id = $1;
                """,
                int(row["id"]),
            )
        if row:
            return row

        canonical = normalize_project_input(name)
        if canonical and canonical != name:
            canonical_count = await self._fetchval(
                "SELECT COUNT(*) FROM scribe_projects WHERE name = $1;",
                canonical,
            )
            canonical_count_int = int(canonical_count or 0)
            if canonical_count_int > 1:
                return None
            if canonical_count_int == 1:
                row = await self._fetchrow(
                    """
                    SELECT id, name, repo_root, repo_id, project_key, progress_log_path, docs_json, created_at, updated_at, bridge_id, bridge_managed
                    FROM scribe_projects
                    WHERE name = $1;
                    """,
                    canonical,
                )
                if row and (not row.get("repo_id") or not row.get("project_key")):
                    await self._backfill_repo_scoped_project_identity_for_row(
                        row_id=int(row["id"]),
                        name=str(row["name"]),
                        repo_root=str(row["repo_root"]),
                    )
                    row = await self._fetchrow(
                        """
                        SELECT id, name, repo_root, repo_id, project_key, progress_log_path, docs_json, created_at, updated_at, bridge_id, bridge_managed
                        FROM scribe_projects
                        WHERE id = $1;
                        """,
                        int(row["id"]),
                    )
                if row:
                    return row

        if "_" in name:
            denormalized = name.replace("_", "-")
            if denormalized != name:
                denormalized_count = await self._fetchval(
                    "SELECT COUNT(*) FROM scribe_projects WHERE name = $1;",
                    denormalized,
                )
                if int(denormalized_count or 0) > 1:
                    return None
                row = await self._fetchrow(
                    """
                    SELECT id, name, repo_root, repo_id, project_key, progress_log_path, docs_json, created_at, updated_at, bridge_id, bridge_managed
                    FROM scribe_projects
                    WHERE name = $1;
                    """,
                    denormalized,
                )
                if row and (not row.get("repo_id") or not row.get("project_key")):
                    await self._backfill_repo_scoped_project_identity_for_row(
                        row_id=int(row["id"]),
                        name=str(row["name"]),
                        repo_root=str(row["repo_root"]),
                    )
                    row = await self._fetchrow(
                        """
                        SELECT id, name, repo_root, repo_id, project_key, progress_log_path, docs_json, created_at, updated_at, bridge_id, bridge_managed
                        FROM scribe_projects
                        WHERE id = $1;
                        """,
                        int(row["id"]),
                    )
        return row

    def _project_from_row(self, row: asyncpg.Record) -> ProjectRecord:
        return ProjectRecord(
            id=row["id"],
            name=row["name"],
            repo_root=row["repo_root"],
            repo_id=row.get("repo_id"),
            project_key=row.get("project_key"),
            progress_log_path=row["progress_log_path"],
            docs_json=row.get("docs_json"),
            created_at=row.get("created_at"),
            updated_at=row.get("updated_at"),
            bridge_id=row.get("bridge_id"),
            bridge_managed=bool(row.get("bridge_managed", False)),
        )

    def _case_registry_from_row(self, row: asyncpg.Record) -> CaseRegistryRecord:
        return CaseRegistryRecord(
            case_id=str(row["case_id"]),
            case_type=str(row["case_type"]),
            project_name=str(row["project_name"]),
            repo_root=str(row["repo_root"]),
            repo_id=str(row["repo_id"]),
            project_key=str(row["project_key"]),
            doc_type=str(row["doc_type"]),
            doc_name=str(row["doc_name"]),
            doc_path=str(row["doc_path"]),
            title=row.get("title"),
            status=row.get("status"),
            severity=row.get("severity"),
            source_tool=row.get("source_tool"),
            metadata=_coerce_json(row.get("metadata")) if row.get("metadata") is not None else None,
            created_at=row.get("created_at"),
            updated_at=row.get("updated_at"),
        )

    @staticmethod
    def _apply_preview_receipt_from_row(row: Any) -> ApplyPreviewReceiptRecord:
        return ApplyPreviewReceiptRecord(
            token_sha256=str(row["token_sha256"]),
            receipt_version=int(row["receipt_version"]),
            state=str(row["state"]),
            principal_id=str(row["principal_id"]),
            session_id=str(row["session_id"]),
            run_id=str(row["run_id"]),
            project_key=str(row["project_key"]),
            repo_id=str(row["repo_id"]),
            action=str(row["action"]),
            normalized_intent_json=_json_text(row["normalized_intent_json"]) or "",
            target_binding_json=_json_text(row["target_binding_json"]) or "",
            precondition_json=_json_text(row["precondition_json"]) or "",
            predicted_after_json=_json_text(row["predicted_after_json"]) or "",
            issued_at=row["issued_at"],
            expires_at=row["expires_at"],
            fence=int(row["fence"]),
            apply_lease_expires_at=row.get("apply_lease_expires_at"),
            terminal_result_code=row.get("terminal_result_code"),
            terminal_result_json=_json_text(row.get("terminal_result_json")),
            terminal_at=row.get("terminal_at"),
            audit_correlation_id=str(row["audit_correlation_id"]),
            updated_at=row["updated_at"],
        )

    async def _resolve_project_record(
        self,
        project: Union[ProjectRecord, str],
    ) -> Optional[ProjectRecord]:
        if isinstance(project, ProjectRecord):
            return project
        if isinstance(project, str):
            return await self.fetch_project(project)
        return None

    @staticmethod
    def _format_ts(value: Any) -> Any:
        if isinstance(value, datetime):
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            return format_utc(value.astimezone(timezone.utc))
        return value

    @staticmethod
    def _build_recent_filter_clauses(
        project_id: int,
        filters: Dict[str, Any],
    ) -> Tuple[List[str], List[Any]]:
        clauses = ["project_id = $1"]
        params: List[Any] = [project_id]

        agent = filters.get("agent")
        if agent:
            params.append(agent)
            clauses.append(f"agent = ${len(params)}")

        emoji = filters.get("emoji")
        if emoji:
            params.append(emoji)
            clauses.append(f"emoji = ${len(params)}")

        priority = filters.get("priority")
        if priority:
            values = [priority] if isinstance(priority, str) else [item for item in priority if item]
            if values:
                placeholders = _append_values(params, values)
                clauses.append(f"priority IN ({placeholders})")

        category = filters.get("category")
        if category:
            values = [category] if isinstance(category, str) else [item for item in category if item]
            if values:
                placeholders = _append_values(params, values)
                clauses.append(f"category IN ({placeholders})")

        min_confidence = filters.get("min_confidence")
        if min_confidence is not None:
            params.append(float(min_confidence))
            clauses.append(f"confidence >= ${len(params)}")

        log_type = filters.get("log_type")
        if log_type:
            values = [log_type] if isinstance(log_type, str) else [item for item in log_type if item]
            if values:
                placeholders = _append_values(params, values)
                clauses.append(f"log_type IN ({placeholders})")

        return clauses, params

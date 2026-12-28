"""Database-backed runtime state for the MCP server."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from scribe_mcp.config.settings import settings
from scribe_mcp.storage import create_storage_backend
from scribe_mcp.storage.models import SessionBindingRecordV2, normalize_repo_root
from scribe_mcp.storage.sqlite import SQLiteStorage
from scribe_mcp.shared.session_scope import ResolvedScope
from scribe_mcp.shared.execution_context import ProjectTargetV1, ResolvedRequestContextV1
from scribe_mcp.shared.session_utils import get_canonical_session_key
from scribe_mcp.utils.slug import normalize_project_input
from scribe_mcp.utils.time import utcnow

from .migration import migrate_legacy_state_file


logger = logging.getLogger(__name__)


def _float_env(name: str, default: float, minimum: float) -> float:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return max(minimum, float(raw))
    except ValueError:
        return default


TOOL_HISTORY_LIMIT = 10
_GLOBAL_AGENT_ID = "Scribe"
# Actor scope marker folded into the transport session id by
# ``tool_runtime._actor_scoped_transport_session_id`` (``<conn>::actor=<agent>``).
# Kept in sync with that canonical definition so the state layer can recover the
# calling actor for per-actor current-project resolution without importing the
# heavy tool_runtime module (which would create an import cycle).
_ACTOR_SCOPE_SEPARATOR = "::actor="
_PROJECT_CACHE_TTL_SECONDS = _float_env("SCRIBE_PROJECT_CACHE_TTL_SECONDS", 30.0, 1.0)


@dataclass
class State:
    current_project: Optional[str]
    projects: Dict[str, Dict[str, Any]]
    recent_projects: List[str]
    session_projects: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    session_modes: Dict[str, str] = field(default_factory=dict)
    recent_tools: List[Dict[str, str]] = field(default_factory=list)
    last_activity_at: Optional[str] = None
    session_started_at: Optional[str] = None
    version: int = 0
    last_updated_by: Optional[str] = None
    operation_timestamp: Optional[str] = None
    agent_state: Dict[str, Any] = field(default_factory=dict)

    def get_project(self, name: Optional[str]) -> Optional[Dict[str, Any]]:
        if not name:
            return None
        if name in self.projects:
            return self.projects[name]

        canonical = normalize_project_input(name)
        if canonical and canonical != name and canonical in self.projects:
            return self.projects[canonical]

        return None

    def get_session_project(self, session_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if not session_id:
            return None
        return self.session_projects.get(session_id)

    def get_session_mode(self, session_id: Optional[str]) -> Optional[str]:
        if not session_id:
            return None
        return self.session_modes.get(session_id)

    def with_project(self, name: Optional[str], data: Optional[Dict[str, Any]]) -> "State":
        projects = dict(self.projects)
        if name and data:
            projects[name] = data
        recent = list(self.recent_projects)
        if name:
            recent = [name] + [item for item in recent if item != name]
            recent = recent[: settings.recent_projects_limit]
        return State(
            current_project=name,
            projects=projects,
            recent_projects=recent,
            session_projects=dict(self.session_projects),
            session_modes=dict(self.session_modes),
            recent_tools=list(self.recent_tools),
            last_activity_at=self.last_activity_at,
            session_started_at=self.session_started_at,
            version=self.version,
            last_updated_by=self.last_updated_by,
            operation_timestamp=self.operation_timestamp,
            agent_state=dict(self.agent_state),
        )


class StateManager:
    """DB-backed state manager with one-time legacy file migration."""

    def __init__(
        self,
        path: Optional[Path] = None,
        storage_backend: Any = None,
    ) -> None:
        self._legacy_state_path = self._resolve_legacy_state_path(path)
        self._storage_backend = storage_backend or self._build_default_backend(path)
        self._lock = asyncio.Lock()
        self._backend_ready = False
        self._legacy_migration_checked = False

        # In-memory compatibility cache for low-risk legacy fields.
        self._agent_state_cache: Dict[str, Any] = {}
        self._session_projects_cache: Dict[str, Dict[str, Any]] = {}
        self._session_modes_cache: Dict[str, str] = {}
        self._recent_projects_cache: List[str] = []
        self._activity_cache: Dict[str, Any] = {
            "recent_tools": [],
            "last_activity_at": None,
            "session_started_at": None,
        }
        self._projects_cache: Dict[str, Dict[str, Any]] = {}
        self._projects_cache_at: float = 0.0

    async def load(self) -> State:
        """Read state snapshot from database and compatibility caches."""
        async with self._lock:
            return await self._load_locked()

    async def resolve_registered_project(
        self,
        *,
        project_key: str | None = None,
        project: str | None = None,
        repo_root: str | None = None,
        authorized_roots: frozenset[str] | None = None,
    ) -> tuple[dict[str, Any] | None, tuple[dict[str, str], ...]]:
        """Resolve a persisted project without consulting or mutating runtime state.

        Explicit selectors are evaluated against the backend's registered
        projects on every call. In particular, this deliberately bypasses the
        process project cache and does not run legacy migration or update recent,
        session, or global project state.
        """
        target = ProjectTargetV1(
            project_key=project_key,
            project=project,
            repo_root=repo_root,
        )
        project_key = target.project_key
        project = target.project
        repo_root = target.repo_root
        if project_key is None and project is None:
            return None, ()

        await self._ensure_backend_ready()
        records = await self._storage_backend.list_projects()
        project_records = [
            record for record in records
            if getattr(record, "name", None) and getattr(record, "repo_root", None)
        ]
        if authorized_roots is not None:
            authorized_records = []
            for record in project_records:
                stored_root = str(record.repo_root)
                try:
                    resolved_root = Path(stored_root).expanduser().resolve(strict=True)
                except FileNotFoundError:
                    continue
                if (
                    resolved_root.is_dir()
                    and stored_root == str(resolved_root)
                    and stored_root in authorized_roots
                ):
                    authorized_records.append(record)
            project_records = authorized_records

        selected: List[Any]
        if project_key:
            selected = [
                record for record in project_records
                if getattr(record, "project_key", None) == project_key
            ]
            if project and any(getattr(record, "name", None) != project for record in selected):
                return None, self._project_resolution_candidates(selected)
            if repo_root:
                canonical_root = normalize_repo_root(repo_root)
                if any(
                    normalize_repo_root(str(record.repo_root)) != canonical_root
                    for record in selected
                ):
                    return None, self._project_resolution_candidates(selected)
        elif repo_root:
            canonical_root = normalize_repo_root(repo_root)
            named_records = [
                record for record in project_records
                if getattr(record, "name", None) == project
            ]
            selected = [
                record for record in named_records
                if normalize_repo_root(str(record.repo_root)) == canonical_root
            ]
            if not selected and named_records:
                return None, self._project_resolution_candidates(named_records)
        else:
            selected = [
                record for record in project_records
                if getattr(record, "name", None) == project
            ]

        candidates = self._project_resolution_candidates(selected)
        if len(selected) != 1:
            return None, candidates
        return self._record_to_project_dict(selected[0]), ()

    @staticmethod
    def _project_resolution_candidates(records: List[Any]) -> Tuple[Dict[str, str], ...]:
        candidates = []
        for record in records:
            candidates.append(
                {
                    "project_key": str(getattr(record, "project_key", "") or ""),
                    "project_name": str(getattr(record, "name", "") or ""),
                    "canonical_repo_root": normalize_repo_root(str(record.repo_root)),
                }
            )
        return tuple(
            sorted(
                candidates,
                key=lambda item: (
                    item["canonical_repo_root"],
                    item["project_name"],
                    item["project_key"],
                ),
            )
        )

    async def accept_session_binding(
        self,
        *,
        caller_session_key: str,
        record: SessionBindingRecordV2,
        project_data: dict[str, Any],
    ) -> State:
        """Project a verified persisted binding into this manager's local cache."""
        expected_hash = hashlib.sha256(caller_session_key.encode("utf-8")).hexdigest()
        canonical_root = normalize_repo_root(record.canonical_repo_root)
        if (
            record.caller_session_key_hash != expected_hash
            or project_data.get("project_key") != record.project_key
            or project_data.get("name") != record.project_name
            or not project_data.get("root")
            or normalize_repo_root(str(project_data["root"])) != canonical_root
        ):
            raise ValueError("session binding does not match the verified caller and registered project")

        projection = dict(project_data)
        projection.update(
            project_key=record.project_key,
            name=record.project_name,
            root=canonical_root,
            binding_generation=record.binding_generation,
            caller_session_key_hash=record.caller_session_key_hash,
        )
        async with self._lock:
            self._session_projects_cache[caller_session_key] = projection
            projects = {
                name: dict(payload)
                for name, payload in self._projects_cache.items()
            }
            activity = self._activity_cache
            return State(
                current_project=record.project_name,
                projects=projects,
                recent_projects=list(self._recent_projects_cache),
                session_projects={caller_session_key: dict(projection)},
                session_modes=dict(self._session_modes_cache),
                recent_tools=_normalise_tool_history(activity.get("recent_tools", [])),
                last_activity_at=activity.get("last_activity_at"),
                session_started_at=activity.get("session_started_at"),
                last_updated_by=self._agent_state_cache.get("last_agent_id"),
                operation_timestamp=utcnow().strftime("%Y-%m-%d %H:%M:%S UTC"),
                agent_state=dict(self._agent_state_cache),
            )

    async def persist(self, state: State) -> None:
        """Persist cache-compatible state fields into database-backed storage.

        Project upsert loops have been intentionally removed.  All callers
        (set_project, append_entry, set_session_mode) already upsert the
        single project they touch at the time of the write.  Re-iterating
        every project in state.projects here was O(N) redundant work — the
        data is unchanged by the time persist() is called.

        For local backends: updates the global project pointer and session
        modes. Session project bindings are written by explicit selection,
        never replayed from this cached snapshot. For remote backends: skips
        all DB writes and only updates in-memory caches.
        """
        async with self._lock:
            from scribe_mcp.storage.remote import RemoteStorageBackend
            is_remote = isinstance(self._storage_backend, RemoteStorageBackend)

            if not is_remote:
                await self._ensure_backend_ready()
                await self._run_legacy_migration_once()

                await self._set_global_project(
                    project_name=state.current_project,
                    updated_by=state.last_updated_by or _GLOBAL_AGENT_ID,
                    session_id=None,
                )

                for session_id, mode in state.session_modes.items():
                    if mode not in {"project", "sentinel"}:
                        continue
                    if hasattr(self._storage_backend, "upsert_session"):
                        await self._storage_backend.upsert_session(session_id=session_id, mode=mode)
                    if hasattr(self._storage_backend, "set_session_mode"):
                        await self._storage_backend.set_session_mode(session_id, mode)

            # Always update in-memory caches regardless of backend type
            self._agent_state_cache = dict(state.agent_state or {})
            self._recent_projects_cache = list(state.recent_projects or [])
            self._session_projects_cache.update(dict(state.session_projects or {}))
            self._session_modes_cache.update(dict(state.session_modes or {}))
            self._activity_cache = {
                "recent_tools": list(state.recent_tools or []),
                "last_activity_at": state.last_activity_at,
                "session_started_at": state.session_started_at,
            }

    async def record_tool(self, tool_name: str) -> State:
        """Track recent tool activity in the session database state."""
        async with self._lock:
            await self._ensure_backend_ready()
            await self._run_legacy_migration_once()

            now_utc = utcnow()
            timestamp_iso = now_utc.isoformat()
            timestamp_display = now_utc.strftime("%Y-%m-%d %H:%M:%S UTC")
            session_id = self._resolve_session_id_from_context()

            if session_id and hasattr(self._storage_backend, "update_session_activity"):
                try:
                    await self._storage_backend.update_session_activity(
                        session_id=session_id,
                        tool_name=tool_name,
                        timestamp=timestamp_iso,
                    )
                except Exception as exc:
                    logger.warning("Failed to persist session activity for '%s': %s", session_id, exc)

            activity = await self._resolve_activity(session_id)
            if not activity.get("recent_tools"):
                recent_tools = _normalise_tool_history(self._activity_cache.get("recent_tools", []))
                recent_tools.insert(0, {"name": tool_name, "ts": timestamp_display})
                activity = {
                    "recent_tools": recent_tools,
                    "last_activity_at": timestamp_display,
                    "session_started_at": self._activity_cache.get("session_started_at") or timestamp_display,
                }

            self._activity_cache = {
                "recent_tools": list(activity.get("recent_tools", [])),
                "last_activity_at": activity.get("last_activity_at") or timestamp_display,
                "session_started_at": activity.get("session_started_at") or timestamp_display,
            }

            state = await self._load_locked()
            state.recent_tools = _normalise_tool_history(self._activity_cache["recent_tools"])
            state.last_activity_at = self._activity_cache["last_activity_at"]
            state.session_started_at = self._activity_cache["session_started_at"]
            return state

    async def set_current_project(
        self,
        name: Optional[str],
        project_data: Optional[Dict[str, Any]] = None,
        agent_id: Optional[str] = None,
        session_id: Optional[str] = None,
        resolved_scope: Optional[ResolvedScope] = None,
        mirror_global: bool = True,
        skip_upsert: bool = False,
    ) -> State:
        """Persist active project into DB-backed session/global state."""
        async with self._lock:
            await self._ensure_backend_ready()
            await self._run_legacy_migration_once()

            resolved_name = self._resolve_project_name(project_data) or name
            resolved_payload = dict(project_data or {})
            resolved_session_id = self._resolve_write_session_id(
                session_id=session_id,
                resolved_scope=resolved_scope,
            )
            if resolved_name:
                resolved_payload.setdefault("name", resolved_name)
                if not skip_upsert:
                    resolved_payload = await self._upsert_project(resolved_name, resolved_payload)
                else:
                    self._projects_cache[resolved_name] = dict(resolved_payload)
                    self._projects_cache_at = time.monotonic()

                if resolved_session_id and hasattr(self._storage_backend, "set_session_project"):
                    await self._storage_backend.set_session_project(resolved_session_id, resolved_name)
                    self._session_projects_cache[resolved_session_id] = dict(resolved_payload)

                if agent_id and hasattr(self._storage_backend, "upsert_agent_recent_project"):
                    await self._storage_backend.upsert_agent_recent_project(agent_id, resolved_name)

                self._remember_recent_project(resolved_name)

            if mirror_global:
                await self._set_global_project(
                    project_name=resolved_name,
                    updated_by=agent_id or _GLOBAL_AGENT_ID,
                    session_id=resolved_session_id,
                    actor_id=agent_id,
                )

            state = await self._load_locked()
            if resolved_session_id and resolved_name:
                state.session_projects[resolved_session_id] = (
                    state.get_project(resolved_name)
                    or {"name": resolved_name}
                )
            return state

    async def set_session_mode(self, session_id: Optional[str], mode: str) -> None:
        if not session_id or mode not in {"sentinel", "project"}:
            return
        async with self._lock:
            await self._ensure_backend_ready()
            await self._run_legacy_migration_once()

            if hasattr(self._storage_backend, "upsert_session"):
                await self._storage_backend.upsert_session(session_id=session_id, mode=mode)
            if hasattr(self._storage_backend, "set_session_mode"):
                await self._storage_backend.set_session_mode(session_id, mode)
            self._session_modes_cache[str(session_id)] = mode

    async def update_project_metadata(self, name: str, updates: Dict[str, Any]) -> State:
        """Merge metadata into a stored project entry."""
        async with self._lock:
            await self._ensure_backend_ready()
            await self._run_legacy_migration_once()

            lookup_repo_root = updates.get("root") or updates.get("repo_root")
            lookup_project_key = updates.get("project_key")

            if not lookup_repo_root or not lookup_project_key:
                session_id = self._resolve_session_id_from_context()
                session_payload = self._session_projects_cache.get(session_id or "")
                if self._resolve_project_name(session_payload) == name:
                    lookup_repo_root = lookup_repo_root or session_payload.get("root")
                    lookup_project_key = lookup_project_key or session_payload.get("project_key")

            current = await self._fetch_project(
                name,
                repo_root=str(lookup_repo_root) if lookup_repo_root else None,
                project_key=str(lookup_project_key) if lookup_project_key else None,
            ) or {"name": name}
            current.update(updates)
            await self._upsert_project(name, current)
            return await self._load_locked()

    async def _load_locked(self) -> State:
        """Read state snapshot; caller must hold ``self._lock``."""
        await self._ensure_backend_ready()
        await self._run_legacy_migration_once()

        projects = await self._load_projects()
        session_id = self._resolve_session_id_from_context()
        current_project, session_projects = await self._resolve_current_project(session_id, projects)
        session_modes = await self._resolve_session_modes(session_id)
        activity = await self._resolve_activity(session_id)
        recent_projects = self._build_recent_projects(current_project, projects)

        return State(
            current_project=current_project,
            projects=projects,
            recent_projects=recent_projects,
            session_projects=session_projects,
            session_modes=session_modes,
            recent_tools=_normalise_tool_history(activity.get("recent_tools", [])),
            last_activity_at=activity.get("last_activity_at"),
            session_started_at=activity.get("session_started_at"),
            last_updated_by=self._agent_state_cache.get("last_agent_id"),
            operation_timestamp=utcnow().strftime("%Y-%m-%d %H:%M:%S UTC"),
            agent_state=dict(self._agent_state_cache),
        )

    def _resolve_legacy_state_path(self, path: Optional[Path]) -> Optional[Path]:
        if path is None:
            return settings.default_state_path
        candidate = Path(path).expanduser()
        if candidate.suffix.lower() == ".db":
            return None
        return candidate

    def _build_default_backend(self, path: Optional[Path]) -> Any:
        if path is not None:
            candidate = Path(path).expanduser()
            db_path = candidate if candidate.suffix.lower() == ".db" else candidate.with_suffix(".db")
            return SQLiteStorage(db_path)

        backend = create_storage_backend()
        if backend is not None:
            return backend
        raise RuntimeError(
            "Failed to build default storage backend for StateManager. "
            "Server/public-release runtime requires valid Postgres configuration unless "
            "standalone SQLite is explicitly selected."
        )

    async def _ensure_backend_ready(self) -> None:
        if self._backend_ready:
            return
        setup_fn = getattr(self._storage_backend, "setup", None)
        if callable(setup_fn):
            await setup_fn()
        self._backend_ready = True

    async def _run_legacy_migration_once(self) -> None:
        if self._legacy_migration_checked:
            return
        self._legacy_migration_checked = True

        if not self._legacy_state_path or not self._legacy_state_path.exists():
            return

        try:
            result = await migrate_legacy_state_file(
                storage_backend=self._storage_backend,
                state_path=self._legacy_state_path,
                rename_source=True,
            )
            if result.migrated:
                self._projects_cache = {}
                self._projects_cache_at = 0.0
                logger.info(
                    "Migrated legacy state file to DB (%s projects, %s session bindings)",
                    result.projects_migrated,
                    result.session_projects_migrated,
                )
        except Exception as exc:
            logger.warning("Legacy state migration failed: %s", exc)

    async def _load_projects(self) -> Dict[str, Dict[str, Any]]:
        # Label-keyed caches are advisory, never a source of repository authority.
        project = await self._get_verified_project()
        if not project:
            return {}
        projects = {}
        try:
            records = await self._storage_backend.list_projects_by_repo(project["root"])
            for record in records:
                if str(Path(record.repo_root).resolve()) == project["root"]:
                    projects[record.name] = self._record_to_project_dict(record)
        except Exception:
            pass
        projects[project["name"]] = project
        return projects

    async def _get_verified_project(
        self, *, request_target: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Read a canonical project under the current immutable request authority.

        Recheck the stored binding even on warm reads. Neither a remembered
        selection nor an execution-context root can authorize another project.
        This deliberately does not call load(), which already holds the lock.
        """
        try:
            from scribe_mcp import server as server_module

            context = server_module.get_execution_context()
            request = getattr(context, "resolved_request_context", None)
            if not isinstance(request, ResolvedRequestContextV1):
                return None
            if not request.authorization_evidence.verified:
                return None
            session_id = get_canonical_session_key(context)
            if not session_id:
                return None
            binding = await self._storage_backend.get_session_project(session_id)
            if (
                not binding
                or binding.caller_session_key_hash != request.caller_session_key_hash
                or binding.binding_generation != request.default_binding_generation
            ):
                return None
            target = request.resolved_target
            if target.resolution_source == "caller_default" and (
                target.project_key != binding.project_key
                or target.project_name != binding.project_name
                or target.canonical_repo_root != binding.canonical_repo_root
            ):
                return None
            name = target.project_name if request_target else binding.project_name
            key = target.project_key if request_target else binding.project_key
            root = target.canonical_repo_root if request_target else binding.canonical_repo_root
            record = await self._storage_backend.fetch_project(
                name, repo_root=root, project_key=key,
            )
            if (
                not record
                or record.name != name
                or record.project_key != key
                or str(Path(record.repo_root).resolve()) != root
                or (request_target and record.repo_id != target.repository_id)
            ):
                return None
            project = self._record_to_project_dict(record)
            project.update(
                binding_generation=binding.binding_generation,
                caller_session_key_hash=binding.caller_session_key_hash,
                session_id=session_id,
            )
            return project
        except Exception:
            return None

    async def _resolve_current_project(
        self,
        session_id: Optional[str],
        projects: Dict[str, Dict[str, Any]],
    ) -> Tuple[Optional[str], Dict[str, Dict[str, Any]]]:
        session_projects: Dict[str, Dict[str, Any]] = {}
        current_project: Optional[str] = None

        project = await self._get_verified_project()
        if project and session_id == project["session_id"]:
            current_project = project["name"]
            projects[current_project] = dict(project)
            session_projects[session_id] = dict(project)

        return current_project, session_projects

    async def _resolve_session_modes(self, session_id: Optional[str]) -> Dict[str, str]:
        session_modes = dict(self._session_modes_cache)
        if not session_id:
            return session_modes

        if hasattr(self._storage_backend, "get_session_mode"):
            try:
                mode = await self._storage_backend.get_session_mode(session_id)
            except Exception:
                mode = None
            if mode in {"project", "sentinel"}:
                session_modes[session_id] = mode

        return session_modes

    async def _resolve_activity(self, session_id: Optional[str]) -> Dict[str, Any]:
        if session_id and hasattr(self._storage_backend, "get_session_activity"):
            try:
                activity = await self._storage_backend.get_session_activity(session_id)
            except Exception:
                activity = None
            if activity:
                normalized = {
                    "recent_tools": _normalise_tool_history(activity.get("recent_tools", [])),
                    "last_activity_at": activity.get("last_activity_at"),
                    "session_started_at": activity.get("session_started_at"),
                }
                self._activity_cache = dict(normalized)
                return normalized

        return dict(self._activity_cache)

    def _build_recent_projects(
        self,
        current_project: Optional[str],
        projects: Dict[str, Dict[str, Any]],
    ) -> List[str]:
        recent = list(self._recent_projects_cache)
        if current_project:
            recent = [current_project] + [name for name in recent if name != current_project]
        for name in projects:
            if name not in recent:
                recent.append(name)
        return recent[: settings.recent_projects_limit]

    async def _set_global_project(
        self,
        project_name: Optional[str],
        updated_by: str,
        session_id: Optional[str],
        actor_id: Optional[str] = None,
    ) -> None:
        if not hasattr(self._storage_backend, "set_agent_project"):
            return

        stable_session_id = session_id or self._resolve_session_id_from_context() or "__global__"
        actor = (actor_id or self._resolve_actor_id_from_context() or "").strip()

        # Per-actor current-project pointer: authoritative for THIS actor's
        # no-session status/HUD reads. Keying by the calling actor stops
        # concurrent lanes in one repo from clobbering a single shared row
        # (last-writer-wins), which is how one lane's HUD showed another lane's
        # project after that lane ran set_project.
        if actor and actor != _GLOBAL_AGENT_ID:
            try:
                await self._storage_backend.set_agent_project(
                    agent_id=actor,
                    project_name=project_name,
                    expected_version=None,
                    updated_by=updated_by,
                    session_id=stable_session_id,
                )
            except Exception as exc:
                logger.warning(
                    "Failed to set per-actor project '%s' for actor '%s': %s",
                    project_name,
                    actor,
                    exc,
                )

        # Legacy shared pointer: single-actor / actor-less fallback only. Written
        # under the "__global__" sentinel session so it stays readable as a
        # global default; identified actors read their own row above and never
        # this one.
        try:
            await self._storage_backend.set_agent_project(
                agent_id=_GLOBAL_AGENT_ID,
                project_name=project_name,
                expected_version=None,
                updated_by=updated_by,
                session_id="__global__",
            )
        except Exception as exc:
            logger.warning("Failed to set global project '%s': %s", project_name, exc)

    async def _upsert_project(self, project_name: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        if not project_name or not hasattr(self._storage_backend, "upsert_project"):
            return dict(payload)

        name = str(project_name)
        root_value = payload.get("root") or payload.get("repo_root")
        if root_value:
            repo_root = str(root_value)
        else:
            repo_root = str(settings.project_root)

        progress_log_value = payload.get("progress_log")
        if progress_log_value:
            progress_log = str(progress_log_value)
        else:
            progress_log = str(
                settings.project_root
                / settings.dev_plans_base
                / name
                / "PROGRESS_LOG.md"
            )

        docs_json = None
        docs = payload.get("docs")
        if isinstance(docs, dict):
            docs_json = json.dumps(docs)

        record = await self._storage_backend.upsert_project(
            name=name,
            repo_root=repo_root,
            progress_log_path=progress_log,
            docs_json=docs_json,
        )
        record_payload = self._record_to_project_dict(record)
        cache_payload = dict(payload)
        cache_payload["name"] = name
        cache_payload["root"] = record_payload.get("root", repo_root)
        cache_payload["progress_log"] = record_payload.get("progress_log", progress_log)
        if record_payload.get("repo_id"):
            cache_payload["repo_id"] = record_payload["repo_id"]
        if record_payload.get("project_key"):
            cache_payload["project_key"] = record_payload["project_key"]
        if "docs_dir" not in cache_payload:
            cache_payload["docs_dir"] = str(Path(progress_log).expanduser().resolve().parent)
        self._projects_cache[name] = cache_payload
        self._projects_cache_at = time.monotonic()
        return cache_payload

    async def _fetch_project(
        self,
        project_name: str,
        *,
        repo_root: Optional[str] = None,
        project_key: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        if not project_name:
            return None

        if not hasattr(self._storage_backend, "fetch_project"):
            return None

        try:
            record = await self._storage_backend.fetch_project(
                project_name,
                repo_root=repo_root,
                project_key=project_key,
            )
        except Exception:
            record = None

        if not record:
            return None
        return self._record_to_project_dict(record)

    def _record_to_project_dict(self, record: Any) -> Dict[str, Any]:
        progress_log_path = getattr(record, "progress_log_path", None)
        payload: Dict[str, Any] = {
            "name": getattr(record, "name", None),
            "root": getattr(record, "repo_root", None),
            "repo_id": getattr(record, "repo_id", None),
            "project_key": getattr(record, "project_key", None),
            "progress_log": progress_log_path,
        }
        if progress_log_path:
            payload["docs_dir"] = str(Path(progress_log_path).expanduser().resolve().parent)

        docs_json = getattr(record, "docs_json", None)
        if docs_json:
            try:
                docs = json.loads(docs_json)
            except (TypeError, json.JSONDecodeError):
                docs = None
            if isinstance(docs, dict):
                payload["docs"] = docs
                docs_progress = docs.get("progress_log")
                if docs_progress:
                    payload["docs_dir"] = str(Path(docs_progress).expanduser().resolve().parent)

        return payload

    def _resolve_project_name(self, payload: Optional[Dict[str, Any]]) -> Optional[str]:
        if not payload or not isinstance(payload, dict):
            return None
        name = payload.get("name")
        if name is None:
            return None
        candidate = str(name).strip()
        return candidate or None

    def _resolve_session_id_from_context(self) -> Optional[str]:
        try:
            from scribe_mcp import server as server_module

            router_ctx = getattr(server_module, "router_context_manager", None)
            if router_ctx is None:
                return None

            execution_context = router_ctx.get_current()
            if not execution_context:
                return None

            stable = getattr(execution_context, "stable_session_id", None)
            if stable:
                return str(stable)
            session_id = getattr(execution_context, "session_id", None)
            if session_id:
                return str(session_id)
            return None
        except Exception:
            return None

    def _resolve_actor_id_from_context(self) -> Optional[str]:
        """Recover the calling actor id (the ``agent`` argument) from the
        active runtime context.

        The transport session id is namespaced per actor as
        ``<conn>::actor=<agent>`` (see
        ``tool_runtime._actor_scoped_transport_session_id``). That suffix is the
        exact string used as ``agent_id`` when a project binding is written, so
        recovering it lets a no-session status read resolve the calling actor's
        own current-project pointer instead of a shared last-writer row.
        """
        try:
            from scribe_mcp import server as server_module

            router_ctx = getattr(server_module, "router_context_manager", None)
            if router_ctx is None:
                return None
            execution_context = router_ctx.get_current()
            if not execution_context:
                return None
            transport = getattr(execution_context, "transport_session_id", None)
            if transport and _ACTOR_SCOPE_SEPARATOR in str(transport):
                actor = str(transport).split(_ACTOR_SCOPE_SEPARATOR, 1)[1].strip()
                return actor or None
            return None
        except Exception:
            return None

    def _resolve_write_session_id(
        self,
        *,
        session_id: Optional[str],
        resolved_scope: Optional[ResolvedScope],
    ) -> Optional[str]:
        if session_id:
            return str(session_id)
        if resolved_scope:
            for candidate in (
                resolved_scope.stable_session_id,
                resolved_scope.agent_session_id,
                resolved_scope.transport_session_id,
            ):
                if candidate:
                    return str(candidate)
        return self._resolve_session_id_from_context()

    def _remember_recent_project(self, project_name: str) -> None:
        self._recent_projects_cache = [
            project_name,
            *[name for name in self._recent_projects_cache if name != project_name],
        ][: settings.recent_projects_limit]


def _normalise_tool_history(raw: Any) -> List[Dict[str, str]]:
    history: List[Dict[str, str]] = []
    if not isinstance(raw, list):
        return history
    for item in raw:
        if isinstance(item, dict) and "name" in item:
            name = str(item.get("name"))
            ts = str(item.get("ts") or "")
        else:
            name = str(item)
            ts = ""
        history.append({"name": name, "ts": ts})
    return history[:TOOL_HISTORY_LIMIT]

"""End-to-end manage-docs apply-preview and composite rehome evidence."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from scribe_mcp import server as server_module
from scribe_mcp.config.repo_config import RepoConfig
from scribe_mcp.doc_management import runtime
from scribe_mcp.doc_management.actions import create as create_actions
from scribe_mcp.doc_management.apply_preview import (
    ApplyPreviewBinding,
    ApplyPreviewService,
)
from scribe_mcp.doc_management.manager import MutationLockTarget
from scribe_mcp.doc_management.rehome_transaction import (
    RehomeCompositeBinding,
    capture_rehome_binding,
    execute_rehome_transaction,
    recover_rehome_transaction,
)
from scribe_mcp.shared.logging_utils import LoggingContext
from scribe_mcp.shared.execution_context import RouterContextManager
from scribe_mcp.shared.tool_runtime import execute_tool_call
from scribe_mcp.state import StateManager
from scribe_mcp.state.agent_manager import AgentContextManager
from scribe_mcp.storage.sqlite import SQLiteStorage
from scribe_mcp.template_engine import Jinja2TemplateEngine, TemplateEngineError
from scribe_mcp.tools.manage_docs import manage_docs


pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.regression]


@pytest.mark.parametrize(
    "projection",
    [
        "matching", "supplied_key", "different_target", "wrong_root", "wrong_name",
        "wrong_caller", "sibling_binding", "missing_binding", "dict_binding",
        "unresolved", "resolved_root", "resolved_name", "claimed_root",
        "claimed_name", "untyped_context",
    ],
)
async def test_receipt_scope_projects_only_matching_canonical_binding(
    tmp_path: Path, test_agent: str, projection: str,
) -> None:
    """Data projection from real SQLite/router producers, not MCP authorization proof."""
    project, _architecture = _project(tmp_path)
    root = str(project["root"])
    storage = SQLiteStorage(tmp_path / "projection.sqlite3")
    await storage.setup()
    try:
        await storage.upsert_project(
            name=str(project["name"]), repo_root=root,
            progress_log_path=str(project["progress_log"]),
        )
        record = await storage.fetch_project(str(project["name"]), repo_root=root)
        router = RouterContextManager(storage_backend=storage)
        session_key = "projection-session"
        await storage.upsert_session(
            session_id=session_key,
            transport_session_id=f"process:{router._process_instance_id}::actor={test_agent}",
            repo_root=root, mode="project",
        )
        await storage.upsert_agent_session(test_agent, session_key, {"source": "projection-regression"})
        await storage.set_session_project(session_key, str(project["name"]))
        binding = await storage.get_session_project(session_key)
        observed = []

        def capture_projection(**_arguments):
            observed.append(router.get_current())

        await execute_tool_call(
            name="capture_projection", arguments={"agent": test_agent}, kwargs={},
            registry={"capture_projection": capture_projection},
            app=SimpleNamespace(request_context=None), storage_backend=storage,
            settings=SimpleNamespace(project_root=Path(root)),
            state_manager=StateManager(tmp_path / "projection-state.json", storage_backend=storage),
            router_context_manager=router, sentinel_only=set(),
            sentinel_allowed={"capture_projection"}, log_scope_violation_cb=lambda *_a, **_k: None,
        )
        assert len(observed) == 1
        context = observed[0]
        assert context.session_binding == binding
        assert binding.project_key == record.project_key != project["name"]
        assert context.resolved_scope.project_name == record.name
        active_project = {"name": record.name, "root": record.repo_root}
        expected_key = record.name
        if projection == "matching":
            expected_key = record.project_key
        elif projection in {"supplied_key", "different_target"}:
            active_project["project_key"] = record.project_key
            if projection == "different_target":
                await storage.upsert_project(
                    name="explicit_target", repo_root=root,
                    progress_log_path=str(project["progress_log"]),
                )
                target = await storage.fetch_project("explicit_target", repo_root=root)
                active_project.update(name=target.name, project_key=target.project_key)
            expected_key = active_project["project_key"]
        elif projection == "wrong_root":
            active_project["root"] = str(tmp_path / "other-root")
        elif projection == "wrong_name":
            active_project["name"] = expected_key = "other_project"
        elif projection in {"wrong_caller", "sibling_binding"}:
            await storage.upsert_session(
                session_id="sibling-session", transport_session_id="sibling-transport",
                repo_root=root, mode="project",
            )
            await storage.set_session_project("sibling-session", str(project["name"]))
            sibling = await storage.get_session_project("sibling-session")
            if projection == "wrong_caller":
                context = replace(context, session_id="sibling-session", stable_session_id="sibling-session",
                                  authoritative_session_key="sibling-session", resolved_scope=replace(
                                      context.resolved_scope, authoritative_session_key="sibling-session"))
            else:
                context = replace(context, session_binding=sibling)
        elif projection == "missing_binding":
            context = replace(context, session_binding=None)
        elif projection == "dict_binding":
            context = replace(context, session_binding=dict(binding.__dict__))
        elif projection == "unresolved":
            context = replace(context, resolved_scope=None)
        elif projection in {"resolved_root", "resolved_name", "claimed_root", "claimed_name"}:
            scope = context.resolved_scope
            if projection == "resolved_root":
                scope = replace(scope, repo_root=str(tmp_path / "other-root"))
            elif projection == "resolved_name":
                scope = replace(scope, project_name="other_project")
            else:
                field = "repo_root" if projection == "claimed_root" else "project_name"
                scope = replace(scope, provenance=replace(scope.provenance, **{field: "claimed"}))
            context = replace(context, resolved_scope=scope)
        elif projection == "untyped_context":
            context = SimpleNamespace(**context.__dict__)

        before = dict(active_project)
        scope = runtime._receipt_scope(
            active_project=active_project, execution_context=context, agent_id=test_agent,
        )
        assert scope["project_key"] == expected_key
        assert scope["principal_id"] == test_agent
        expected_session = "sibling-session" if projection == "wrong_caller" else session_key
        assert scope["session_id"] == scope["run_id"] == expected_session
        assert scope["repo_root"] == str(Path(active_project["root"]).resolve())
        assert scope["repo_id"] == hashlib.sha256(scope["repo_root"].encode()).hexdigest()
        assert active_project == before
        assert await storage.get_session_project(session_key) == binding
    finally:
        await storage.close()


def _project(tmp_path: Path) -> tuple[dict[str, object], Path]:
    root = tmp_path / "lifecycle-repo"
    docs_dir = root / ".scribe" / "docs" / "dev_plans" / "lifecycle"
    docs_dir.mkdir(parents=True)
    architecture = docs_dir / "ARCHITECTURE_GUIDE.md"
    architecture.write_text("# Architecture\n\nbefore-value\n", encoding="utf-8")
    progress = docs_dir / "PROGRESS_LOG.md"
    progress.write_text("# Progress\n", encoding="utf-8")
    project: dict[str, object] = {
        "name": "lifecycle",
        "project_key": "lifecycle",
        "repo_id": "repo-lifecycle",
        "root": str(root),
        "docs_dir": str(docs_dir),
        "progress_log": str(progress),
        "docs": {
            "architecture": str(architecture),
            "progress_log": str(progress),
        },
    }
    return project, architecture


@contextmanager
def _isolated_runtime(
    state_manager: StateManager,
    storage: SQLiteStorage,
    project: dict[str, object],
    execution: dict[str, object],
):
    originals = {
        "state_manager": server_module.state_manager,
        "storage_backend": server_module.storage_backend,
        "get_execution_context": getattr(server_module, "get_execution_context", None),
        "get_agent_identity": getattr(server_module, "get_agent_identity", None),
    }
    from scribe_mcp.tools import manage_docs as manage_docs_module

    original_prepare_context = manage_docs_module._MANAGE_DOCS_HELPER.prepare_context
    server_module.state_manager = state_manager
    server_module.storage_backend = storage
    server_module.get_execution_context = lambda: SimpleNamespace(**execution)
    server_module.get_agent_identity = lambda: None
    root = Path(str(project["root"])).resolve()

    async def _prepare_context(**kwargs):
        return LoggingContext(
            tool_name=str(kwargs.get("tool_name") or "manage_docs"),
            project=project,
            recent_projects=[str(project["name"])],
            state_snapshot=kwargs.get("state_snapshot") or {},
            reminders=[],
            resolution_source="session_binding",
        )

    manage_docs_module._MANAGE_DOCS_HELPER.prepare_context = _prepare_context
    try:
        with patch(
            "scribe_mcp.config.repo_config.get_current_repo_config",
            return_value=(root, RepoConfig(repo_slug="test", repo_root=root)),
        ):
            yield
    finally:
        server_module.state_manager = originals["state_manager"]
        server_module.storage_backend = originals["storage_backend"]
        if originals["get_execution_context"] is not None:
            server_module.get_execution_context = originals["get_execution_context"]
        if originals["get_agent_identity"] is not None:
            server_module.get_agent_identity = originals["get_agent_identity"]
        manage_docs_module._MANAGE_DOCS_HELPER.prepare_context = (
            original_prepare_context
        )


async def _lifecycle_setup(tmp_path: Path):
    project, architecture = _project(tmp_path)
    storage = SQLiteStorage(tmp_path / "lifecycle.sqlite3")
    await storage.setup()
    await storage.upsert_project(
        name=str(project["name"]),
        repo_root=str(project["root"]),
        progress_log_path=str(project["progress_log"]),
    )
    await storage.update_project_docs(
        str(project["name"]),
        json.dumps(project["docs"]),
        repo_root=str(project["root"]),
    )
    state_manager = StateManager(path=tmp_path / "state.json", storage_backend=storage)
    agent_manager = AgentContextManager(storage, state_manager)
    await storage.upsert_session(
        session_id="session-lifecycle",
        transport_session_id="session-lifecycle",
        agent_id="test-agent",
        repo_root=str(project["root"]),
        mode="project",
    )
    await agent_manager.start_session("test-agent", session_id="session-lifecycle")
    await state_manager.set_current_project(
        str(project["name"]),
        project,
        agent_id="test-agent",
        session_id="session-lifecycle",
    )
    execution: dict[str, object] = {
        "mode": "project",
        "session_id": "session-lifecycle",
        "stable_session_id": "session-lifecycle",
        "run_id": "run-lifecycle",
        "repo_root": str(project["root"]),
    }
    return project, architecture, storage, state_manager, execution


async def _preview_replace(test_agent: str) -> dict[str, object]:
    return await manage_docs(
        action="replace_text",
        doc="architecture",
        metadata={
            "find": "before-value",
            "replace": "after-value-private-intent",
        },
        dry_run=True,
        agent=test_agent,
    )


async def _issue_retained_replace(
    *,
    storage: SQLiteStorage,
    project: dict[str, object],
    architecture: Path,
    execution: dict[str, object],
    test_agent: str,
):
    before_bytes = architecture.read_bytes()
    after_bytes = before_bytes.replace(b"before-value", b"after-value-private-intent")
    resolved = architecture.resolve()
    service = ApplyPreviewService(storage)
    return await service.issue(
        action="replace_text",
        normalized_intent={
            "action": "replace_text",
            "metadata": {
                "find": "before-value",
                "replace": "after-value-private-intent",
            },
            "doc_name": "architecture",
        },
        binding=ApplyPreviewBinding(
            principal_id=test_agent,
            session_id=str(execution["session_id"]),
            run_id=str(execution["run_id"]),
            project_key=str(project["project_key"]),
            repo_id=str(project["repo_id"]),
            repo_root=str(project["root"]),
            targets=(
                MutationLockTarget(repo_root=str(project["root"]), path=resolved),
            ),
            target_binding={"doc": "architecture"},
        ),
        precondition={
            "paths": [
                {
                    "path": str(resolved),
                    "exists": True,
                    "sha256": hashlib.sha256(before_bytes).hexdigest(),
                }
            ]
        },
        predicted_after={
            "paths": [
                {
                    "path": str(resolved),
                    "exists": True,
                    "sha256": hashlib.sha256(after_bytes).hexdigest(),
                }
            ]
        },
    )


async def test_public_preview_issues_exact_affordance_only_for_eligible_mutation(
    tmp_path: Path, test_agent: str
) -> None:
    project, architecture, storage, state_manager, execution = await _lifecycle_setup(
        tmp_path
    )
    try:
        with _isolated_runtime(state_manager, storage, project, execution):
            ineligible = await manage_docs(
                action="quality_check",
                doc="architecture",
                dry_run=True,
                agent=test_agent,
            )
            preview = await _preview_replace(test_agent)

            assert "apply" not in ineligible
            assert preview["ok"] is True
            assert "apply" in preview, preview.get("warnings")
            assert preview["apply"].keys() == {"action", "receipt", "expires_at"}
            assert preview["apply"]["action"] == "apply_preview"

        assert architecture.read_text(encoding="utf-8") == (
            "# Architecture\n\nbefore-value\n"
        )
    finally:
        await storage.close()


async def test_public_receipt_only_apply_replays_without_leaking_bearer_or_intent(
    tmp_path: Path,
    test_agent: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    project, architecture, storage, state_manager, execution = await _lifecycle_setup(
        tmp_path
    )
    caplog.set_level(logging.INFO)
    try:
        with _isolated_runtime(state_manager, storage, project, execution):
            affordance = await _issue_retained_replace(
                storage=storage,
                project=project,
                architecture=architecture,
                execution=execution,
                test_agent=test_agent,
            )
            receipt = affordance.receipt

            applied = await manage_docs(
                action="apply_preview",
                metadata={"receipt": receipt},
                agent=test_agent,
            )
            replayed = await manage_docs(
                action="apply_preview",
                metadata={"receipt": receipt},
                agent=test_agent,
            )

        assert architecture.read_text(encoding="utf-8") == (
            "# Architecture\n\nafter-value-private-intent\n"
        )
        assert applied["code"] == "APPLY_RECEIPT_APPLIED"
        assert applied["replayed"] is False
        assert replayed["code"] == "APPLY_RECEIPT_REPLAYED"
        assert replayed["replayed"] is True

        public_and_logs = (
            json.dumps([applied, replayed], sort_keys=True)
            + "\n"
            + "\n".join(record.getMessage() for record in caplog.records)
        )
        assert receipt not in public_and_logs
        assert "after-value-private-intent" not in public_and_logs
        assert str(architecture) not in public_and_logs
    finally:
        await storage.close()


async def test_public_lifecycle_fails_closed_for_scope_mismatch_and_target_drift(
    tmp_path: Path, test_agent: str
) -> None:
    project, architecture, storage, state_manager, execution = await _lifecycle_setup(
        tmp_path
    )
    try:
        with _isolated_runtime(state_manager, storage, project, execution):
            identity_affordance = await _issue_retained_replace(
                storage=storage,
                project=project,
                architecture=architecture,
                execution=execution,
                test_agent=test_agent,
            )
            identity_receipt = identity_affordance.receipt
            execution["run_id"] = "different-run"
            identity_denied = await manage_docs(
                action="apply_preview",
                metadata={"receipt": identity_receipt},
                agent=test_agent,
            )
            assert identity_denied["code"] == "APPLY_RECEIPT_SCOPE_MISMATCH"
            assert "before-value" in architecture.read_text(encoding="utf-8")

            execution["run_id"] = "run-lifecycle"
            drift_affordance = await _issue_retained_replace(
                storage=storage,
                project=project,
                architecture=architecture,
                execution=execution,
                test_agent=test_agent,
            )
            drift_receipt = drift_affordance.receipt
            architecture.write_text(
                "# Architecture\n\nintruder-change\n", encoding="utf-8"
            )
            drift_denied = await manage_docs(
                action="apply_preview",
                metadata={"receipt": drift_receipt},
                agent=test_agent,
            )

        assert drift_denied["code"] == "APPLY_RECEIPT_TARGET_DRIFT"
        assert architecture.read_text(encoding="utf-8") == (
            "# Architecture\n\nintruder-change\n"
        )
    finally:
        await storage.close()


async def test_public_rehome_receipt_applies_immutable_binding_once_and_replays(
    tmp_path: Path, test_agent: str
) -> None:
    project, architecture, storage, state_manager, execution = await _lifecycle_setup(
        tmp_path
    )
    target = Path(str(project["docs_dir"])) / "archive" / "ARCHITECTURE_GUIDE.md"
    try:
        with _isolated_runtime(state_manager, storage, project, execution):
            preview = await manage_docs(
                action="rehome_doc",
                doc="architecture",
                metadata={
                    "target_project": "lifecycle",
                    "target_relative_path": "archive/ARCHITECTURE_GUIDE.md",
                },
                dry_run=True,
                agent=test_agent,
            )
            receipt = preview["apply"]["receipt"]
            record = await storage.fetch_apply_preview_receipt(
                hashlib.sha256(receipt.encode("ascii")).hexdigest()
            )
            assert record is not None
            stored_binding = json.loads(record.target_binding_json)["target"]["rehome"]
            immutable_binding = RehomeCompositeBinding.from_storage_payload(
                stored_binding
            )
            source_record = await runtime._load_project_record(  # noqa: SLF001
                project_name=immutable_binding.source_project,
                server_module=server_module,
            )
            target_record = await runtime._load_project_record(  # noqa: SLF001
                project_name=immutable_binding.target_project,
                server_module=server_module,
            )
            initial_state = runtime.classify_rehome_transaction_state(  # noqa: SLF001
                immutable_binding,
                source_project=source_record,
                target_project=target_record,
            )
            assert initial_state == "BEFORE", {
                "source": {
                    key: source_record.get(key)
                    for key in ("name", "root", "docs_dir", "project_key", "repo_id")
                },
                "target": {
                    key: target_record.get(key)
                    for key in ("name", "root", "docs_dir", "project_key", "repo_id")
                },
            }
            applied = await manage_docs(
                action="apply_preview",
                metadata={"receipt": receipt},
                agent=test_agent,
            )
            replayed = await manage_docs(
                action="apply_preview",
                metadata={"receipt": receipt},
                agent=test_agent,
            )

        assert applied["code"] == "APPLY_RECEIPT_APPLIED"
        assert replayed["code"] == "APPLY_RECEIPT_REPLAYED"
        assert not architecture.exists()
        assert target.read_text(encoding="utf-8") == "# Architecture\n\nbefore-value\n"
    finally:
        await storage.close()


@pytest.mark.parametrize("docs_dir", [None, "different-docs"])
async def test_rehome_metadata_projection_does_not_relax_authority_digest(
    tmp_path: Path, docs_dir: str | None,
) -> None:
    """Data-level guard: missing or changed metadata still classifies as OTHER."""
    project, source = _project(tmp_path)
    target = Path(str(project["docs_dir"])) / "archive" / source.name
    binding = capture_rehome_binding(
        source_project=project, target_project=project,
        source_doc_keys=("architecture",), target_doc_key="architecture",
        source_path=source, target_path=target, move=True, overwrite=False,
    )
    before = source.read_bytes()
    assert runtime.classify_rehome_transaction_state(
        binding, source_project=project, target_project=project,
    ) == "BEFORE"
    drifted = {**project, "docs_dir": str(tmp_path / docs_dir) if docs_dir else None}
    assert runtime.classify_rehome_transaction_state(
        binding, source_project=drifted, target_project=project,
    ) == "OTHER"
    assert source.read_bytes() == before and not target.exists()


async def test_public_rehome_receipt_rejects_registry_and_index_drift_before_mutation(
    tmp_path: Path, test_agent: str
) -> None:
    project, architecture, storage, state_manager, execution = await _lifecycle_setup(
        tmp_path
    )
    docs_dir = Path(str(project["docs_dir"]))
    review_index = docs_dir / "REVIEW_INDEX.md"
    review_index.write_text("# Review Index\n", encoding="utf-8")

    async def _preview() -> str:
        preview = await manage_docs(
            action="rehome_doc",
            doc="architecture",
            metadata={
                "target_project": "lifecycle",
                "target_relative_path": "archive/ARCHITECTURE_GUIDE.md",
            },
            dry_run=True,
            agent=test_agent,
        )
        return str(preview["apply"]["receipt"])

    try:
        with _isolated_runtime(state_manager, storage, project, execution):
            registry_receipt = await _preview()
            drifted_docs = dict(project["docs"])
            drifted_docs["contradictory"] = str(docs_dir / "CONTRADICTORY.md")
            await storage.update_project_docs(
                "lifecycle",
                json.dumps(drifted_docs),
                repo_root=str(project["root"]),
            )
            registry_denied = await manage_docs(
                action="apply_preview",
                metadata={"receipt": registry_receipt},
                agent=test_agent,
            )

            await storage.update_project_docs(
                "lifecycle",
                json.dumps(project["docs"]),
                repo_root=str(project["root"]),
            )
            index_receipt = await _preview()
            review_index.write_text("attacker index drift\n", encoding="utf-8")
            index_denied = await manage_docs(
                action="apply_preview",
                metadata={"receipt": index_receipt},
                agent=test_agent,
            )

            review_index.write_text("# Review Index\n", encoding="utf-8")
            authority_receipt = await _preview()
            original_loader = runtime._load_project_record  # noqa: SLF001

            async def _contradictory_authority(**kwargs):
                record = await original_loader(**kwargs)
                return {**record, "root": str(tmp_path / "contradictory-root")}

            with patch.object(
                runtime, "_load_project_record", _contradictory_authority
            ):
                authority_denied = await manage_docs(
                    action="apply_preview",
                    metadata={"receipt": authority_receipt},
                    agent=test_agent,
                )

        assert registry_denied["code"] == "APPLY_RECEIPT_TARGET_DRIFT"
        assert index_denied["code"] == "APPLY_RECEIPT_TARGET_DRIFT"
        assert authority_denied["code"] == "APPLY_RECEIPT_TARGET_DRIFT"
        assert architecture.is_file()
        assert not (docs_dir / "archive" / "ARCHITECTURE_GUIDE.md").exists()
    finally:
        await storage.close()


async def test_public_rehome_receipt_recovers_partial_crash_exactly_once(
    tmp_path: Path, test_agent: str
) -> None:
    project, architecture, storage, state_manager, execution = await _lifecycle_setup(
        tmp_path
    )
    target = Path(str(project["docs_dir"])) / "archive" / "ARCHITECTURE_GUIDE.md"
    original_service = runtime.ApplyPreviewService
    original_operation = runtime._apply_rehome_mutation_steps  # noqa: SLF001
    operation_calls = 0

    async def _crash_once(**kwargs):
        nonlocal operation_calls
        operation_calls += 1
        if operation_calls == 1:
            kwargs["target_path"].parent.mkdir(parents=True, exist_ok=True)
            kwargs["target_path"].write_bytes(kwargs["source_path"].read_bytes())
            raise RuntimeError("simulated crash after destination durability")
        return await original_operation(**kwargs)

    try:
        with (
            _isolated_runtime(state_manager, storage, project, execution),
            patch.object(
                runtime,
                "ApplyPreviewService",
                side_effect=lambda backend: original_service(
                    backend, claim_lease_seconds=1
                ),
            ),
            patch.object(runtime, "_apply_rehome_mutation_steps", _crash_once),
        ):
            preview = await manage_docs(
                action="rehome_doc",
                doc="architecture",
                metadata={
                    "target_project": "lifecycle",
                    "target_relative_path": "archive/ARCHITECTURE_GUIDE.md",
                },
                dry_run=True,
                agent=test_agent,
            )
            receipt = preview["apply"]["receipt"]
            partial = await manage_docs(
                action="apply_preview",
                metadata={"receipt": receipt},
                agent=test_agent,
            )
            await asyncio.sleep(1.1)
            recovered = await manage_docs(
                action="apply_preview",
                metadata={"receipt": receipt},
                agent=test_agent,
            )
            replayed = await manage_docs(
                action="apply_preview",
                metadata={"receipt": receipt},
                agent=test_agent,
            )

        assert partial["code"] == "APPLY_RECEIPT_RECOVERY_REQUIRED"
        assert recovered["code"] == "APPLY_RECEIPT_APPLIED", {
            "operation_calls": operation_calls,
            "source_exists": architecture.exists(),
            "target_exists": target.exists(),
        }
        assert replayed["code"] == "APPLY_RECEIPT_REPLAYED"
        assert operation_calls == 2
        assert not architecture.exists()
        assert target.read_text(encoding="utf-8") == "# Architecture\n\nbefore-value\n"
    finally:
        await storage.close()


async def test_public_rehome_receipt_recovers_after_aliases_changed_before_crash(
    tmp_path: Path, test_agent: str
) -> None:
    project, architecture, storage, state_manager, execution = await _lifecycle_setup(
        tmp_path
    )
    target = Path(str(project["docs_dir"])) / "archive" / "ARCHITECTURE_GUIDE.md"
    original_service = runtime.ApplyPreviewService
    original_operation = runtime._apply_rehome_mutation_steps  # noqa: SLF001
    operation_calls = 0

    async def _crash_after_alias_update(**kwargs):
        nonlocal operation_calls
        operation_calls += 1
        if operation_calls == 1:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(architecture.read_bytes())
            desired_docs = dict(kwargs["target_docs"])
            kwargs["active_project"]["docs"] = desired_docs
            kwargs["target_project"]["docs"] = desired_docs
            await storage.update_project_docs(
                "lifecycle", json.dumps(desired_docs), repo_root=str(project["root"])
            )
            raise RuntimeError("simulated crash after alias persistence")
        return await original_operation(**kwargs)

    try:
        with (
            _isolated_runtime(state_manager, storage, project, execution),
            patch.object(
                runtime,
                "ApplyPreviewService",
                side_effect=lambda backend: original_service(
                    backend, claim_lease_seconds=1
                ),
            ),
            patch.object(
                runtime, "_apply_rehome_mutation_steps", _crash_after_alias_update
            ),
        ):
            preview = await manage_docs(
                action="rehome_doc",
                doc="architecture",
                metadata={
                    "target_project": "lifecycle",
                    "target_relative_path": "archive/ARCHITECTURE_GUIDE.md",
                },
                dry_run=True,
                agent=test_agent,
            )
            receipt = preview["apply"]["receipt"]
            partial = await manage_docs(
                action="apply_preview", metadata={"receipt": receipt}, agent=test_agent
            )
            await asyncio.sleep(1.1)
            recovered = await manage_docs(
                action="apply_preview", metadata={"receipt": receipt}, agent=test_agent
            )
            replayed = await manage_docs(
                action="apply_preview", metadata={"receipt": receipt}, agent=test_agent
            )

        assert partial["code"] == "APPLY_RECEIPT_RECOVERY_REQUIRED"
        assert recovered["code"] == "APPLY_RECEIPT_APPLIED", recovered
        assert replayed["code"] == "APPLY_RECEIPT_REPLAYED"
        assert operation_calls == 2
        assert not architecture.exists()
        assert target.read_text(encoding="utf-8") == "# Architecture\n\nbefore-value\n"
    finally:
        await storage.close()


def _rehome_binding(root: Path, source: Path, target: Path) -> RehomeCompositeBinding:
    return RehomeCompositeBinding(
        source_project="source",
        target_project="target",
        source_repo_root=str(root),
        target_repo_root=str(root),
        source_docs_dir=str(root / "source-docs"),
        target_docs_dir=str(root / "target-docs"),
        source_doc_keys=("architecture",),
        target_doc_key="architecture",
        source_path=str(source),
        target_path=str(target),
        move=True,
        overwrite=False,
        source_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
        target_sha256=None,
        source_registry_digest="source-registry",
        target_registry_digest="target-registry",
        index_paths=(),
    )


async def test_composite_rehome_partial_crash_recovers_once_and_unknown_state_stops(
    tmp_path: Path, test_agent: str
) -> None:
    assert test_agent == "test-agent"
    root = tmp_path / "rehome"
    root.mkdir()
    source = root / "source.md"
    target = root / "target.md"
    source.write_text("bound-content", encoding="utf-8")
    binding = _rehome_binding(root, source, target)

    async def _crash_after_copy() -> dict[str, object]:
        target.write_bytes(source.read_bytes())
        raise RuntimeError("simulated crash after destination durability")

    partial = await execute_rehome_transaction(binding, operation=_crash_after_copy)
    assert partial == {
        "ok": False,
        "code": "APPLY_RECEIPT_RECOVERY_REQUIRED",
        "recovery_state": "PARTIAL",
    }
    assert source.is_file() and target.is_file()

    recovery_calls = 0

    async def _finish_move() -> dict[str, object]:
        nonlocal recovery_calls
        recovery_calls += 1
        source.unlink()
        return {"ok": True, "moved": True}

    recovered = await recover_rehome_transaction(binding, operation=_finish_move)
    assert recovered == {"ok": True, "moved": True}
    assert recovery_calls == 1
    assert not source.exists()
    assert target.read_text(encoding="utf-8") == "bound-content"

    async def _must_not_reexecute() -> dict[str, object]:
        raise AssertionError("terminal AFTER state must replay without execution")

    replay = await recover_rehome_transaction(binding, operation=_must_not_reexecute)
    assert replay == {"ok": True, "code": "APPLY_RECEIPT_REPLAYED", "replayed": True}

    unknown_source = root / "unknown-source.md"
    unknown_target = root / "unknown-target.md"
    unknown_source.write_text("expected", encoding="utf-8")
    unknown_binding = _rehome_binding(root, unknown_source, unknown_target)
    unknown_target.write_text("unexpected", encoding="utf-8")
    operation_called = False

    async def _unsafe_operation() -> dict[str, object]:
        nonlocal operation_called
        operation_called = True
        return {"ok": True}

    stopped = await recover_rehome_transaction(
        unknown_binding, operation=_unsafe_operation
    )
    assert stopped["ok"] is False
    assert stopped["code"] == "APPLY_RECEIPT_RECOVERY_REQUIRED"
    assert stopped["recovery_state"] == "OTHER"
    assert "original receipt" in stopped["remedy"]
    assert operation_called is False


async def test_composite_rehome_preserve_target_keeps_digest_and_replays_once(
    tmp_path: Path, test_agent: str
) -> None:
    assert test_agent == "test-agent"
    root = tmp_path / "preserve-target"
    docs_dir = root / "docs"
    docs_dir.mkdir(parents=True)
    source = root / "stray-report.md"
    target = docs_dir / "owned-decision.md"
    source.write_text("stray", encoding="utf-8")
    target.write_text("owned decision", encoding="utf-8")
    target_digest = hashlib.sha256(target.read_bytes()).hexdigest()
    project = {
        "name": "project",
        "root": str(root),
        "docs_dir": str(docs_dir),
        "docs": {"stray": str(source)},
    }
    after_docs = {"owned": str(target)}
    binding = capture_rehome_binding(
        source_project=project,
        target_project=project,
        source_doc_keys=("stray",),
        target_doc_key="owned",
        source_path=source,
        target_path=target,
        move=True,
        overwrite=False,
        preserve_target=True,
        source_registry_after=after_docs,
        target_registry_after=after_docs,
    )
    calls = 0

    async def _remove_stray() -> dict[str, object]:
        nonlocal calls
        calls += 1
        project["docs"] = dict(after_docs)
        source.unlink()
        return {"ok": True}

    applied = await execute_rehome_transaction(
        binding,
        operation=_remove_stray,
        source_project=project,
        target_project=project,
    )
    replayed = await recover_rehome_transaction(
        binding,
        operation=_remove_stray,
        source_project=project,
        target_project=project,
    )

    assert applied == {"ok": True}
    assert replayed == {"ok": True, "code": "APPLY_RECEIPT_REPLAYED", "replayed": True}
    assert calls == 1
    assert not source.exists()
    assert hashlib.sha256(target.read_bytes()).hexdigest() == target_digest

    target.write_text("unexpected drift", encoding="utf-8")
    operation_called = False

    async def _unsafe() -> dict[str, object]:
        nonlocal operation_called
        operation_called = True
        return {"ok": True}

    stopped = await recover_rehome_transaction(
        binding,
        operation=_unsafe,
        source_project=project,
        target_project=project,
    )
    assert stopped["code"] == "APPLY_RECEIPT_RECOVERY_REQUIRED"
    assert stopped["recovery_state"] == "OTHER"
    assert "original receipt" in stopped["remedy"]
    assert operation_called is False


# --- Generated values are fixed at preview and reused by the apply -----------

_FRONTMATTER_DOC = """---
id: lifecycle-doc
title: Lifecycle Doc
doc_name: {doc}
status: draft
created_by: author
maintained_by: author
last_updated: 2025-01-01 00:00:00 UTC
---
# Lifecycle Doc

<!-- ID: alpha -->
## Alpha

before-value
- [ ] ship it <!-- ID: item_one -->
"""


class _Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

    def advance(self) -> None:
        self.now += timedelta(seconds=5)


# Every module that reads the clock while a document is generated.
_CLOCK_MODULES = (
    "scribe_mcp.utils.time",
    "scribe_mcp.template_engine.engine",
    "scribe_mcp.doc_management.special_create",
    "scribe_mcp.doc_management.special_indexes",
    "scribe_mcp.doc_management.naming",
)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()

    class _ClockedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fake.now.astimezone(tz) if tz else fake.now.replace(tzinfo=None)

    for module in _CLOCK_MODULES:
        # raising=False: a module need not import the name at all.
        monkeypatch.setattr(f"{module}.datetime", _ClockedDatetime, raising=False)
    return fake


async def _register_document(
    storage: SQLiteStorage, project: dict[str, object], doc: str, *, frontmatter: bool
) -> Path:
    path = Path(str(project["docs_dir"])) / f"{doc.upper()}.md"
    text = _FRONTMATTER_DOC.format(doc=doc)
    if not frontmatter:
        text = "# Plain\n\nbefore-value\n"
    path.write_text(text, encoding="utf-8")
    project["docs"][doc] = str(path)
    await storage.update_project_docs(
        str(project["name"]),
        json.dumps(project["docs"]),
        repo_root=str(project["root"]),
    )
    return path


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


async def _stored_record(storage: SQLiteStorage, receipt: str):
    record = await storage.fetch_apply_preview_receipt(
        hashlib.sha256(receipt.encode("ascii")).hexdigest()
    )
    assert record is not None
    return record


async def _apply(receipt: str, agent: str) -> dict[str, object]:
    return await manage_docs(
        action="apply_preview", metadata={"receipt": receipt}, agent=agent
    )


def _mutation(case: str, path: Path) -> tuple[dict[str, object], str]:
    """Return the public arguments for one action and the text it must add."""

    lines = path.read_text(encoding="utf-8").splitlines()
    target = lines.index("before-value") + 1
    if case == "append":
        return {"action": "append", "content": "appended-line"}, "appended-line"
    if case == "append_template_time":
        return (
            {"action": "append", "content": "at {{ timestamp }}|{{ utcnow }}|{{ date_utc }}"},
            "at 2026-01-01 12:00:00 UTC|2026-01-01T12:00:00+00:00|2026-01-01 12:00:00 UTC",
        )
    if case == "replace_section":
        return (
            {"action": "replace_section", "section": "alpha", "content": "## Alpha\n\nsection-new\n"},
            "section-new",
        )
    if case == "apply_patch":
        patch_text = (
            "--- before\n+++ after\n@@ -4,3 +4,3 @@\n ## Alpha\n \n"
            "-before-value\n+patched-value\n"
        )
        return {"action": "apply_patch", "patch": patch_text}, "patched-value"
    if case == "replace_range":
        return (
            {"action": "replace_range", "content": "ranged-value", "start_line": target, "end_line": target},
            "ranged-value",
        )
    if case == "replace_text":
        return (
            {"action": "replace_text", "metadata": {"find": "before-value", "replace": "text-new"}},
            "text-new",
        )
    if case == "status_update":
        return (
            {"action": "status_update", "section": "item_one", "metadata": {"status": "done"}},
            "- [x] ship it",
        )
    assert case == "frontmatter_update"
    return (
        {"action": "frontmatter_update", "metadata": {"frontmatter": {"summary": "new-summary"}}},
        "new-summary",
    )


@pytest.mark.parametrize(
    ("case", "frontmatter"),
    [
        ("append", True),
        ("append", False),
        ("append_template_time", True),
        ("replace_section", True),
        ("apply_patch", True),
        ("replace_range", True),
        ("replace_text", True),
        ("status_update", True),
        ("frontmatter_update", True),
    ],
)
async def test_apply_in_a_later_second_writes_exactly_the_preview(
    tmp_path: Path, test_agent: str, clock: _Clock, case: str, frontmatter: bool
) -> None:
    project, _, storage, state_manager, execution = await _lifecycle_setup(tmp_path)
    doc = "checklist" if case == "status_update" else "notes"
    try:
        path = await _register_document(storage, project, doc, frontmatter=frontmatter)
        arguments, expected_text = _mutation(case, path)
        with _isolated_runtime(state_manager, storage, project, execution):
            identity = {"name": "actor-at-preview"}

            async def _agent_id() -> str:
                return identity["name"]

            server_module.get_agent_identity = lambda: SimpleNamespace(
                get_or_create_agent_id=_agent_id
            )
            preview = await manage_docs(
                doc=doc, dry_run=True, agent=test_agent, **arguments
            )
            assert "apply" in preview, preview
            assert "generation" not in json.dumps(preview["apply"])
            receipt = preview["apply"]["receipt"]
            record = await _stored_record(storage, receipt)
            predicted = json.loads(record.predicted_after_json)["paths"][-1]["sha256"]

            clock.advance()
            identity["name"] = "actor-at-apply"
            applied = await _apply(receipt, test_agent)
            written = path.read_text(encoding="utf-8")
            stat_after_apply = path.stat().st_mtime_ns
            replayed = await _apply(receipt, test_agent)

        assert expected_text in written
        assert applied["code"] == "APPLY_RECEIPT_APPLIED", applied
        assert _sha(path) == predicted
        assert replayed["code"] == "APPLY_RECEIPT_REPLAYED"
        assert path.stat().st_mtime_ns == stat_after_apply
        assert path.read_text(encoding="utf-8") == written
        if frontmatter:
            assert "2026-01-01 12:00:00 UTC" in written
            assert "2026-01-01 12:00:05 UTC" not in written
            assert "actor-at-preview" in written
            assert "actor-at-apply" not in written
    finally:
        await storage.close()


async def test_edit_without_receipt_uses_the_current_time_and_ignores_caller_values(
    tmp_path: Path, test_agent: str, clock: _Clock
) -> None:
    project, _, storage, state_manager, execution = await _lifecycle_setup(tmp_path)
    try:
        path = await _register_document(storage, project, "notes", frontmatter=True)
        with _isolated_runtime(state_manager, storage, project, execution):
            preview = await manage_docs(
                action="append", doc="notes", content="one", dry_run=True, agent=test_agent
            )
            await _apply(preview["apply"]["receipt"], test_agent)
            clock.advance()
            await manage_docs(
                action="append",
                doc="notes",
                content="two",
                metadata={"generation": {"at": "1999-01-01T00:00:00+00:00"}},
                dry_run=False,
                agent=test_agent,
            )

        written = path.read_text(encoding="utf-8")
        assert "2026-01-01 12:00:05 UTC" in written
        assert "1999-01-01" not in written
    finally:
        await storage.close()


async def _downgrade_to_version_one(storage: SQLiteStorage, receipt: str) -> None:
    """Make a stored receipt look like one issued without a stored time."""

    record = await _stored_record(storage, receipt)
    binding = json.loads(record.target_binding_json)
    binding["target"].pop("generation", None)
    with sqlite3.connect(storage._path) as connection:  # noqa: SLF001
        connection.execute(
            "UPDATE apply_preview_receipts SET receipt_version = 1, "
            "target_binding_json = ? WHERE token_sha256 = ?",
            (json.dumps(binding), record.token_sha256),
        )


async def test_version_one_document_receipt_is_refused_before_any_write(
    tmp_path: Path, test_agent: str, clock: _Clock
) -> None:
    project, _, storage, state_manager, execution = await _lifecycle_setup(tmp_path)
    try:
        path = await _register_document(storage, project, "notes", frontmatter=True)
        before = path.read_bytes()
        with _isolated_runtime(state_manager, storage, project, execution):
            preview = await manage_docs(
                action="append", doc="notes", content="old", dry_run=True, agent=test_agent
            )
            receipt = preview["apply"]["receipt"]
            assert (await _stored_record(storage, receipt)).receipt_version == 2
            await _downgrade_to_version_one(storage, receipt)
            clock.advance()
            refused = await _apply(receipt, test_agent)
            replayed = await _apply(receipt, test_agent)

        assert path.read_bytes() == before
        assert refused["code"] == "APPLY_RECEIPT_INVALID", refused
        assert "new preview" in refused["error"]
        assert replayed["code"] == "APPLY_RECEIPT_INVALID"
        assert replayed["error"] == refused["error"]
    finally:
        await storage.close()


async def test_version_one_rehome_receipt_still_applies(
    tmp_path: Path, test_agent: str
) -> None:
    project, architecture, storage, state_manager, execution = await _lifecycle_setup(
        tmp_path
    )
    try:
        with _isolated_runtime(state_manager, storage, project, execution):
            preview = await manage_docs(
                action="rehome_doc",
                doc="architecture",
                metadata={
                    "target_project": "lifecycle",
                    "target_relative_path": "archive/ARCHITECTURE_GUIDE.md",
                },
                dry_run=True,
                agent=test_agent,
            )
            receipt = preview["apply"]["receipt"]
            await _downgrade_to_version_one(storage, receipt)
            applied = await _apply(receipt, test_agent)

        assert applied["code"] == "APPLY_RECEIPT_APPLIED", applied
        assert not architecture.exists()
    finally:
        await storage.close()


# --- create writes the previewed file at the previewed path -------------------

_CREATE_CASES = {
    "research": {"doc_name": "boundary_study", "metadata": {"doc_type": "research"}},
    "bug": {"metadata": {"doc_type": "bug", "category": "logic"}},
    "security": {"metadata": {"doc_type": "security", "category": "auth"}},
    "review": {"metadata": {"doc_type": "review", "stage": "phase_one"}},
    "agent_card": {
        "metadata": {"doc_type": "agent_card", "agent_name": "carded", "stage": "phase_one"}
    },
}


def _documents(root: Path) -> set[Path]:
    """Every markdown document in the repo apart from maintained indexes and logs."""

    return {
        path.resolve()
        for path in root.rglob("*.md")
        if "INDEX" not in path.name
        and path.name not in {"PROGRESS_LOG.md", "DOC_LOG.md"}
    }


@pytest.mark.parametrize("case", sorted(_CREATE_CASES))
async def test_create_applied_on_the_next_day_writes_the_previewed_file(
    tmp_path: Path, test_agent: str, clock: _Clock, case: str
) -> None:
    project, _, storage, state_manager, execution = await _lifecycle_setup(tmp_path)
    root = Path(str(project["root"]))
    clock.now = datetime(2026, 1, 1, 23, 59, 50, tzinfo=timezone.utc)
    try:
        with _isolated_runtime(state_manager, storage, project, execution):
            preview = await manage_docs(
                action="create",
                dry_run=True,
                agent=test_agent,
                **json.loads(json.dumps(_CREATE_CASES[case])),
            )
            assert "apply" in preview, preview
            receipt = preview["apply"]["receipt"]
            record = await _stored_record(storage, receipt)
            predicted = json.loads(record.predicted_after_json)["paths"][-1]
            before = _documents(root)

            clock.now += timedelta(seconds=90)
            applied = await _apply(receipt, test_agent)
            new_documents = _documents(root) - before
            replayed = await _apply(receipt, test_agent)

        target = Path(predicted["path"])
        assert applied["code"] == "APPLY_RECEIPT_APPLIED", applied
        assert new_documents == {target}
        assert _sha(target) == predicted["sha256"]
        assert "2026-01-02" not in target.read_text(encoding="utf-8")
        assert "2026-01-02" not in str(target)
        assert replayed["code"] == "APPLY_RECEIPT_REPLAYED"
        assert _documents(root) - before == {target}
    finally:
        await storage.close()


async def test_create_without_receipt_uses_the_current_time(
    tmp_path: Path, test_agent: str, clock: _Clock
) -> None:
    project, _, storage, state_manager, execution = await _lifecycle_setup(tmp_path)
    clock.now = datetime(2026, 3, 4, 5, 6, 7, tzinfo=timezone.utc)
    try:
        with _isolated_runtime(state_manager, storage, project, execution):
            created = await manage_docs(
                action="create",
                metadata={"doc_type": "review", "stage": "phase_one"},
                dry_run=False,
                agent=test_agent,
            )

        path = Path(created["path"])
        assert path.name == "REVIEW_REPORT_phase_one_2026-03-04_0506.md"
        assert "2026-03-04 05:06:07 UTC" in path.read_text(encoding="utf-8")
    finally:
        await storage.close()


# --- create never writes anywhere but the previewed path ---------------------


def _interrupt(storage: SQLiteStorage) -> None:
    """Leave receipts as an attempt that stopped before finalizing: lease expired."""

    with sqlite3.connect(storage._path) as connection:  # noqa: SLF001
        connection.execute(
            "UPDATE apply_preview_receipts SET state = 'applying', "
            "terminal_result_code = NULL, terminal_result_json = NULL, "
            "terminal_at = NULL, "
            "apply_lease_expires_at = '2000-01-01T00:00:00+00:00'"
        )


async def _preview_create(
    storage: SQLiteStorage, agent: str, **arguments: object
) -> tuple[str, dict[str, object]]:
    preview = await manage_docs(action="create", dry_run=True, agent=agent, **arguments)
    assert "apply" in preview, preview
    receipt = preview["apply"]["receipt"]
    record = await _stored_record(storage, receipt)
    return receipt, json.loads(record.predicted_after_json)["paths"][-1]


async def test_research_name_without_usable_characters_is_fixed_at_preview(
    tmp_path: Path, test_agent: str, clock: _Clock
) -> None:
    project, _, storage, state_manager, execution = await _lifecycle_setup(tmp_path)
    root = Path(str(project["root"]))
    try:
        with _isolated_runtime(state_manager, storage, project, execution):
            receipt, predicted = await _preview_create(
                storage, test_agent, doc_name="!!!", metadata={"doc_type": "research"}
            )
            before = _documents(root)
            clock.advance()
            applied = await _apply(receipt, test_agent)

            target = Path(predicted["path"])
            assert applied["code"] == "APPLY_RECEIPT_APPLIED", applied
            assert _documents(root) - before == {target}
            assert _sha(target) == predicted["sha256"]

    finally:
        await storage.close()


async def test_retry_after_an_expired_lease_writes_no_second_document(
    tmp_path: Path, test_agent: str, clock: _Clock
) -> None:
    project, _, storage, state_manager, execution = await _lifecycle_setup(tmp_path)
    root = Path(str(project["root"]))
    try:
        with _isolated_runtime(state_manager, storage, project, execution):
            receipt, _ = await _preview_create(
                storage, test_agent, doc_name="!!!", metadata={"doc_type": "research"}
            )
            before = _documents(root)
            clock.advance()
            first = await _apply(receipt, test_agent)
            _interrupt(storage)
            clock.advance()
            again = await _apply(receipt, test_agent)

        assert len(_documents(root) - before) == 1, (first, again)
        assert again["code"] == "APPLY_RECEIPT_REPLAYED", again
    finally:
        await storage.close()


@pytest.mark.parametrize("divergence", ["file_name", "handler"])
async def test_create_refuses_a_path_other_than_the_previewed_one(
    tmp_path: Path,
    test_agent: str,
    clock: _Clock,
    monkeypatch: pytest.MonkeyPatch,
    divergence: str,
) -> None:
    project, _, storage, state_manager, execution = await _lifecycle_setup(tmp_path)
    root = Path(str(project["root"]))
    try:
        with _isolated_runtime(state_manager, storage, project, execution):
            receipt, _ = await _preview_create(
                storage, test_agent, doc_name="study", metadata={"doc_type": "research"}
            )
            before = _documents(root)
            if divergence == "file_name":
                monkeypatch.setattr(
                    "scribe_mcp.doc_management.special_create._normalize_research_doc_name",
                    lambda *args, **kwargs: "elsewhere",
                )
            else:
                monkeypatch.setitem(
                    create_actions._CREATE_DOC_TYPE_ACTIONS,  # noqa: SLF001
                    "research",
                    "create_doc",
                )
            first = await _apply(receipt, test_agent)
            assert first["code"] == "APPLY_RECEIPT_TARGET_DRIFT", first
            assert "error" not in first
            assert _documents(root) == before

            _interrupt(storage)
            retried = await _apply(receipt, test_agent)

        assert retried["code"] == "APPLY_RECEIPT_TARGET_DRIFT", retried
        assert "may have been changed" in retried["error"]
        assert _documents(root) == before
    finally:
        await storage.close()


@pytest.mark.parametrize("case", ["agent_card", "review"])
async def test_fallback_text_for_a_broken_template_uses_the_preview_time(
    tmp_path: Path,
    test_agent: str,
    clock: _Clock,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    def _broken(self, template_name, metadata=None):
        raise TemplateEngineError("broken template")

    monkeypatch.setattr(Jinja2TemplateEngine, "render_template", _broken)
    project, _, storage, state_manager, execution = await _lifecycle_setup(tmp_path)
    clock.now = datetime(2026, 1, 1, 23, 59, 50, tzinfo=timezone.utc)
    try:
        with _isolated_runtime(state_manager, storage, project, execution):
            receipt, predicted = await _preview_create(
                storage, test_agent, **json.loads(json.dumps(_CREATE_CASES[case]))
            )
            clock.now += timedelta(seconds=90)
            applied = await _apply(receipt, test_agent)

        target = Path(predicted["path"])
        assert applied["code"] == "APPLY_RECEIPT_APPLIED", applied
        assert _sha(target) == predicted["sha256"]
        assert "**Review Date:** 2026-01-01 23:59:50 UTC" in target.read_text(
            encoding="utf-8"
        )
    finally:
        await storage.close()


async def test_project_time_variables_win_in_direct_write_preview_and_apply(
    tmp_path: Path, test_agent: str, clock: _Clock
) -> None:
    project, _, storage, state_manager, execution = await _lifecycle_setup(tmp_path)
    variables = Path(str(project["root"])) / ".scribe" / "variables.json"
    variables.write_text(
        json.dumps({"utcnow": "project-utcnow", "date_utc": "project-date"}),
        encoding="utf-8",
    )
    expected = "project-utcnow|project-date"
    content = "{{ utcnow }}|{{ date_utc }}"
    try:
        path = await _register_document(storage, project, "notes", frontmatter=True)
        with _isolated_runtime(state_manager, storage, project, execution):
            await manage_docs(
                action="append", doc="notes", content=content, agent=test_agent
            )
            assert path.read_text(encoding="utf-8").count(expected) == 1
            preview = await manage_docs(
                action="append",
                doc="notes",
                content=content,
                dry_run=True,
                agent=test_agent,
            )
            clock.advance()
            applied = await _apply(preview["apply"]["receipt"], test_agent)

        assert applied["code"] == "APPLY_RECEIPT_APPLIED", applied
        assert path.read_text(encoding="utf-8").count(expected) == 2
    finally:
        await storage.close()


async def test_create_keeps_uppercase_time_variables_and_caller_values(
    tmp_path: Path, test_agent: str, clock: _Clock
) -> None:
    project, _, storage, state_manager, execution = await _lifecycle_setup(tmp_path)
    templates = Path(str(project["root"])) / ".scribe" / "templates" / "documents"
    templates.mkdir(parents=True)
    (templates / "RESEARCH_REPORT_TEMPLATE.md").write_text(
        "# Times\n\n{{ TIMESTAMP }}|{{ UTCNOW }}|{{ DATE_UTC }}\n"
        "{{ date_utc }}\n",
        encoding="utf-8",
    )
    clock.now = datetime(2026, 1, 1, 23, 59, 50, tzinfo=timezone.utc)
    try:
        with _isolated_runtime(state_manager, storage, project, execution):
            receipt, predicted = await _preview_create(
                storage,
                test_agent,
                doc_name="times",
                metadata={"doc_type": "research", "date_utc": "caller-date"},
            )
            clock.now += timedelta(seconds=90)
            applied = await _apply(receipt, test_agent)

        target = Path(predicted["path"])
        assert applied["code"] == "APPLY_RECEIPT_APPLIED", applied
        assert _sha(target) == predicted["sha256"]
        written = target.read_text(encoding="utf-8")
        assert (
            "2026-01-01 23:59:50 UTC|2026-01-01T23:59:50+00:00|caller-date" in written
        )
    finally:
        await storage.close()


# --- an edit apply writes only the previewed file -----------------------------


@pytest.mark.parametrize("case", ["append", "replace_section", "status_update"])
async def test_edit_refuses_when_the_name_points_to_another_file(
    tmp_path: Path, test_agent: str, clock: _Clock, case: str
) -> None:
    project, _, storage, state_manager, execution = await _lifecycle_setup(tmp_path)
    doc = "checklist" if case == "status_update" else "notes"
    try:
        previewed = await _register_document(storage, project, doc, frontmatter=True)
        other = previewed.with_name("OTHER.md")
        other.write_bytes(previewed.read_bytes())
        before = previewed.read_bytes()
        arguments, _ = _mutation(case, previewed)
        with _isolated_runtime(state_manager, storage, project, execution):
            preview = await manage_docs(
                doc=doc, dry_run=True, agent=test_agent, **arguments
            )
            receipt = preview["apply"]["receipt"]
            project["docs"][doc] = str(other)
            await storage.update_project_docs(
                str(project["name"]),
                json.dumps(project["docs"]),
                repo_root=str(project["root"]),
            )
            clock.advance()
            first = await _apply(receipt, test_agent)
            after_first = (previewed.read_bytes(), other.read_bytes())
            _interrupt(storage)
            retried = await _apply(receipt, test_agent)

        assert first["code"] == "APPLY_RECEIPT_TARGET_DRIFT", first
        assert "error" not in first
        assert after_first == (before, before)
        assert retried["code"] == "APPLY_RECEIPT_TARGET_DRIFT", retried
        assert "may have been changed" in retried["error"]
        assert (previewed.read_bytes(), other.read_bytes()) == (before, before)
    finally:
        await storage.close()

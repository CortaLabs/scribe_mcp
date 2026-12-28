from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

import scribe_mcp.server as server_module
import scribe_mcp.server_sse as sse_module
from scribe_mcp.storage.base import StorageBackend


APPLY_PREVIEW_OPERATIONS = frozenset(
    {
        "issue_apply_preview_receipt",
        "fetch_apply_preview_receipt",
        "claim_apply_preview_receipt",
        "finalize_apply_preview_receipt",
        "cleanup_apply_preview_receipts",
    }
)


@pytest.fixture()
def backend_app():
    return Starlette(
        routes=[
            Route(
                "/api/v1/backend/{operation}",
                sse_module.handle_backend_operation,
                methods=["POST"],
            )
        ]
    )


def test_apply_preview_operations_are_internal_only() -> None:
    assert APPLY_PREVIEW_OPERATIONS <= sse_module._LEGACY_OPERATION_ALLOWLIST
    assert APPLY_PREVIEW_OPERATIONS <= sse_module.PUBLIC_RELEASE_DENIED_OPERATIONS
    assert APPLY_PREVIEW_OPERATIONS.isdisjoint(sse_module.PUBLIC_RELEASE_ALLOWED_OPERATIONS)
    assert all(sse_module._operation_is_permitted(operation, public_release=False) for operation in APPLY_PREVIEW_OPERATIONS)
    assert not any(sse_module._operation_is_permitted(operation, public_release=True) for operation in APPLY_PREVIEW_OPERATIONS)


@pytest.mark.parametrize("operation", sorted(APPLY_PREVIEW_OPERATIONS))
def test_public_release_denies_without_backend_execution(monkeypatch, backend_app: Starlette, operation: str) -> None:
    backend = MagicMock()
    method = AsyncMock()
    setattr(backend, operation, method)
    monkeypatch.setattr(server_module, "storage_backend", backend)
    monkeypatch.setattr(sse_module, "_is_public_release_transport", lambda: True)

    with (
        patch(
            "scribe_mcp.server.begin_transport_operation",
            new=AsyncMock(return_value="running"),
        ),
        patch("scribe_mcp.server.end_transport_operation", new=AsyncMock()),
    ):
        with TestClient(backend_app, raise_server_exceptions=False) as client:
            response = client.post(f"/api/v1/backend/{operation}", json={})

    assert response.status_code == 403
    assert response.json()["type"] == "ForbiddenOperation"
    method.assert_not_awaited()


def test_missing_backend_method_fails_closed(monkeypatch, backend_app: Starlette) -> None:
    monkeypatch.setattr(server_module, "storage_backend", object())
    monkeypatch.setattr(sse_module, "_is_public_release_transport", lambda: False)

    with (
        patch(
            "scribe_mcp.server.begin_transport_operation",
            new=AsyncMock(return_value="running"),
        ),
        patch("scribe_mcp.server.end_transport_operation", new=AsyncMock()),
    ):
        with TestClient(backend_app, raise_server_exceptions=False) as client:
            response = client.post("/api/v1/backend/claim_apply_preview_receipt", json={})

    assert response.status_code == 404
    assert response.json()["type"] == "NotFound"


def test_authenticated_transport_rejects_missing_auth_before_dispatch(monkeypatch, backend_app: Starlette) -> None:
    backend = MagicMock()
    backend.claim_apply_preview_receipt = AsyncMock()
    monkeypatch.setattr(server_module, "storage_backend", backend)
    backend_app.add_middleware(
        sse_module.TransportAuthMiddleware,
        expected_auth_token="internal-secret",
    )

    with TestClient(backend_app, raise_server_exceptions=False) as client:
        response = client.post("/api/v1/backend/claim_apply_preview_receipt", json={})

    assert response.status_code == 401
    backend.claim_apply_preview_receipt.assert_not_awaited()


CLEAR_OPERATION = "clear_session_project"
CLEAR_URL = f"/api/v1/backend/{CLEAR_OPERATION}"
CLEAR_ARGS = {"session_id": "session-1", "expected_generation": 2}
TOKEN_HEADERS = {"Authorization": "Bearer internal-secret"}


@pytest.fixture()
def running_transport():
    with (
        patch(
            "scribe_mcp.server.begin_transport_operation",
            new=AsyncMock(return_value="running"),
        ),
        patch("scribe_mcp.server.end_transport_operation", new=AsyncMock()),
    ):
        yield


def _clear_backend(monkeypatch, *, public_release: bool) -> MagicMock:
    backend = MagicMock()
    backend.clear_session_project = AsyncMock(return_value=None)
    backend.get_session_project = AsyncMock(return_value=None)
    monkeypatch.setattr(server_module, "storage_backend", backend)
    monkeypatch.setattr(sse_module, "_is_public_release_transport", lambda: public_release)
    return backend


def _with_token_auth(app: Starlette) -> Starlette:
    app.add_middleware(sse_module.TransportAuthMiddleware, expected_auth_token="internal-secret")
    return app


def test_clear_session_project_is_private_profile_only() -> None:
    assert CLEAR_OPERATION in sse_module._LEGACY_OPERATION_ALLOWLIST
    assert CLEAR_OPERATION in sse_module.PUBLIC_RELEASE_DENIED_OPERATIONS
    assert CLEAR_OPERATION not in sse_module.PUBLIC_RELEASE_ALLOWED_OPERATIONS
    assert sse_module._operation_is_permitted(CLEAR_OPERATION, public_release=False)
    assert not sse_module._operation_is_permitted(CLEAR_OPERATION, public_release=True)


def test_token_holder_reaches_clear_session_project(
    monkeypatch, backend_app: Starlette, running_transport
) -> None:
    backend = _clear_backend(monkeypatch, public_release=False)

    with TestClient(_with_token_auth(backend_app), raise_server_exceptions=False) as client:
        response = client.post(CLEAR_URL, json=CLEAR_ARGS, headers=TOKEN_HEADERS)

    assert response.status_code == 200
    assert response.json() == {"result": None}
    backend.clear_session_project.assert_awaited_once_with(**CLEAR_ARGS)


def test_missing_token_cannot_clear_session_project(
    monkeypatch, backend_app: Starlette, running_transport
) -> None:
    backend = _clear_backend(monkeypatch, public_release=False)

    with TestClient(_with_token_auth(backend_app), raise_server_exceptions=False) as client:
        response = client.post(CLEAR_URL, json=CLEAR_ARGS)

    assert response.status_code == 401
    backend.clear_session_project.assert_not_awaited()


def test_public_release_token_holder_cannot_clear_session_project(
    monkeypatch, backend_app: Starlette, running_transport
) -> None:
    backend = _clear_backend(monkeypatch, public_release=True)

    with TestClient(_with_token_auth(backend_app), raise_server_exceptions=False) as client:
        response = client.post(CLEAR_URL, json=CLEAR_ARGS, headers=TOKEN_HEADERS)

    assert response.status_code == 403
    assert response.json()["type"] == "ForbiddenOperation"
    backend.clear_session_project.assert_not_awaited()


def test_public_release_rejects_whole_batch_containing_clear(monkeypatch, running_transport) -> None:
    backend = _clear_backend(monkeypatch, public_release=True)
    backend.list_projects = AsyncMock(return_value=[])
    app = Starlette(routes=[Route("/api/v1/batch", sse_module.handle_batch, methods=["POST"])])
    # list_projects is allowed on its own; the batch must still run nothing.
    operations = [
        {"op": "list_projects", "args": {}},
        {"op": CLEAR_OPERATION, "args": CLEAR_ARGS},
    ]

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post("/api/v1/batch", json={"operations": operations})

    assert response.status_code == 403
    assert response.json()["type"] == "ForbiddenOperation"
    backend.list_projects.assert_not_awaited()
    backend.clear_session_project.assert_not_awaited()


class _BackendWithoutClear:
    """A backend that still has only the abstract base method."""

    clear_session_project = StorageBackend.clear_session_project


def test_clear_on_unimplemented_backend_is_a_named_error(
    monkeypatch, backend_app: Starlette, running_transport
) -> None:
    monkeypatch.setattr(server_module, "storage_backend", _BackendWithoutClear())
    monkeypatch.setattr(sse_module, "_is_public_release_transport", lambda: False)

    with TestClient(backend_app, raise_server_exceptions=False) as client:
        response = client.post(CLEAR_URL, json=CLEAR_ARGS)

    assert response.status_code == 500
    body = response.json()
    assert "result" not in body
    assert body["type"] == "NotImplementedError"
    assert CLEAR_OPERATION in body["error"]
    assert "not implemented" in body["error"]


def test_batched_clear_on_unimplemented_backend_is_a_named_error(
    monkeypatch, running_transport
) -> None:
    monkeypatch.setattr(server_module, "storage_backend", _BackendWithoutClear())
    monkeypatch.setattr(sse_module, "_is_public_release_transport", lambda: False)
    app = Starlette(routes=[Route("/api/v1/batch", sse_module.handle_batch, methods=["POST"])])

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(
            "/api/v1/batch",
            json={"operations": [{"op": CLEAR_OPERATION, "args": CLEAR_ARGS}]},
        )

    (item,) = response.json()["results"]
    assert item["ok"] is False
    assert "result" not in item
    assert item["type"] == "NotImplementedError"
    assert CLEAR_OPERATION in item["error"]
    assert "not implemented" in item["error"]

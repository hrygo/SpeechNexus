"""Closed-world HTTP behavior around unavailable or unresolved session writes."""

from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import Mock

import httpx
import pytest

from speechnexus_backend.composition.app import create_app
from speechnexus_backend.speech.application.realtime_public_stream import RealtimePublicStream
from speechnexus_backend.speech.application.realtime_sessions import RealtimeSessions
from speechnexus_backend.speech.domain.realtime_sessions import (
    CancelMode,
    RealtimeOperation,
    RealtimeSession,
    SessionCreateIntent,
    SessionNotFoundError,
    SessionOutcomeUnknownError,
    SessionPlan,
    SessionStatus,
    SessionUnavailableError,
)
from tests.unit.backend.test_health import _settings

_PATH = "/v1/nexus/realtime/sessions"
_REQUEST: dict[str, Any] = {
    "profile": {"id": "profile-one", "revision": "1"},
    "modalities": ["asr"],
    "models": {"asr": {"id": "model-one", "revision": "1"}},
}


class UnresolvedWrites:
    def create(self, intent: SessionCreateIntent) -> RealtimeSession:
        raise SessionOutcomeUnknownError

    def get(self, deployment_id: str, session_id: str) -> RealtimeSession:
        if session_id == "sess_missing":
            raise SessionNotFoundError
        raise SessionUnavailableError

    def cancel(
        self, deployment_id: str, session_id: str, mode: CancelMode, key_digest: str | None
    ) -> RealtimeSession:
        raise SessionOutcomeUnknownError


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(
        settings=_settings(),
        realtime_sessions=RealtimeSessions(
            UnresolvedWrites(), deployment_id="test-api", default_workspace_id="workspace-default"
        ),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        yield client


@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize("keyed", [False, True])
async def test_write_unknown_retries_only_the_original_keyed_intent(
    client: httpx.AsyncClient, cancel: bool, keyed: bool
) -> None:
    path, body = (
        (f"{_PATH}/sess_known/cancellations", {"mode": "abort"}) if cancel else (_PATH, _REQUEST)
    )
    response = await client.post(
        path, json=body, headers={"Idempotency-Key": "same-intent"} if keyed else None
    )
    assert response.status_code == (503 if keyed else 409)
    code = (
        "realtime_session_outcome_unknown" if keyed else "realtime_session_keyless_outcome_unknown"
    )
    assert response.json()["error"]["code"] == code
    assert response.json()["error"]["retryable"] is keyed
    assert response.headers["X-Should-Retry"] == str(keyed).lower()
    assert response.headers["Cache-Control"] == "no-store"


async def test_confirmed_absence_is_distinct_from_read_authority_failure(
    client: httpx.AsyncClient,
) -> None:
    missing = await client.get(f"{_PATH}/sess_missing")
    unknown = await client.get(f"{_PATH}/sess_known")
    assert missing.status_code == 404
    assert unknown.status_code == 503
    assert unknown.json()["error"]["code"] == "realtime_session_unavailable"
    assert unknown.headers["X-Should-Retry"] == "true"


async def test_unconfigured_public_routes_refuse_without_advertising() -> None:
    app = create_app(settings=_settings())
    assert _PATH not in app.openapi()["paths"]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        response = await client.post(_PATH, json=_REQUEST)
        upgrade = await client.get("/v1/realtime?session_id=sess_test")
        operation = await client.get("/v1/nexus/operations/operation-test")
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "realtime_feature_disabled"
    assert response.headers["X-Should-Retry"] == "false"
    assert upgrade.status_code == 503
    assert upgrade.json()["error"]["code"] == "operation_not_implemented"
    assert operation.status_code == 503
    assert operation.json()["error"]["code"] == "operation_not_implemented"


async def test_host_origin_duplicate_json_and_oversize_are_rejected_before_store(
    client: httpx.AsyncClient,
) -> None:
    cross_origin = await client.post(
        _PATH, json=_REQUEST, headers={"Origin": "https://unapproved.invalid"}
    )
    unexpected_host = await client.post(
        _PATH, json=_REQUEST, headers={"Host": "unexpected.invalid"}
    )
    path = f"{_PATH}/sess_known/cancellations"
    invalid = await client.post(
        path,
        content=b'{"mode":"abort","mode":"drain"}',
        headers={"Content-Type": "application/json"},
    )
    too_large = await client.post(
        _PATH, content=b" " * 65_537, headers={"Content-Type": "application/json"}
    )
    assert cross_origin.status_code == unexpected_host.status_code == 403
    assert invalid.status_code == too_large.status_code == 400


class CancellationProjection(UnresolvedWrites):
    def __init__(self, result: RealtimeSession) -> None:
        self._result = result

    def get(self, deployment_id: str, session_id: str) -> RealtimeSession:
        return self._result

    def cancel(
        self, deployment_id: str, session_id: str, mode: CancelMode, key_digest: str | None
    ) -> RealtimeSession:
        return self._result


def _result(status: SessionStatus, *, cleanup_complete: bool) -> RealtimeSession:
    origin = datetime(2026, 12, 2, tzinfo=UTC)
    expiry = origin + timedelta(seconds=30)
    return RealtimeSession(
        session_id="sess_known",
        deployment_id="test-api",
        workspace_id="workspace-default",
        created_at=origin,
        expires_at=expiry,
        plan=SessionPlan(
            effective_configuration={
                "models": {"asr": {"id": "model-one", "revision": "1"}},
                "policy_revision": "1",
                "catalog_revision": "1",
                "degradation": "none",
            },
            limits={
                "max_input_chunk_ms": 250,
                "max_message_bytes": 16_384,
                "input_credit_samples": 24_000,
                "output_credit_samples": 0,
                "max_segment_ms": 30_000,
                "max_session_duration_ms": 60_000,
            },
            command={},
        ),
        status=status,
        closed_at=(
            expiry
            if status == "expired"
            else origin + timedelta(seconds=10)
            if status in ("closed", "failed")
            else None
        ),
        cleanup_complete=cleanup_complete,
    )


@pytest.mark.parametrize(
    ("status", "cleanup_complete", "cleanup_state", "code"),
    [
        ("draining", False, "pending", 202),
        ("closed", True, "complete", 200),
        ("closed", False, "not_required", 200),
        ("expired", False, "not_required", 200),
    ],
)
async def test_cancel_projects_committed_disposition_and_retry_after(
    status: SessionStatus, cleanup_complete: bool, cleanup_state: str, code: int
) -> None:
    app = create_app(
        settings=_settings(),
        realtime_sessions=RealtimeSessions(
            CancellationProjection(_result(status, cleanup_complete=cleanup_complete)),
            deployment_id="test-api",
            default_workspace_id="workspace-default",
        ),
    )
    path = f"{_PATH}/sess_known"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        response = await client.post(f"{path}/cancellations", json={"mode": "abort"})
        current = await client.get(path)
    assert response.status_code == code
    assert current.status_code == 200
    assert current.json() == response.json()
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers.get("Retry-After") == ("1" if status == "draining" else None)
    payload = response.json()
    assert payload["status"] == status
    assert payload["cleanup_state"] == cleanup_state
    assert payload["terminal_operations"] == []
    assert payload["error"] is None
    if status == "draining":
        assert payload["connection_url"] == "/v1/realtime?session_id=sess_known"
        assert payload["closed_at"] is None
    else:
        assert payload["connection_url"] is None
        assert payload["closed_at"] is not None


async def test_cancel_does_not_report_unresolved_session_projection_as_terminal() -> None:
    app = create_app(
        settings=_settings(),
        realtime_sessions=RealtimeSessions(
            CancellationProjection(_result("admitting", cleanup_complete=False)),
            deployment_id="test-api",
            default_workspace_id="workspace-default",
        ),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        response = await client.post(
            f"{_PATH}/sess_known/cancellations",
            json={"mode": "abort"},
            headers={"Idempotency-Key": "same-intent"},
        )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "realtime_session_outcome_unknown"
    assert response.headers["X-Should-Retry"] == "true"


async def test_cancelling_an_already_failed_session_returns_its_terminal_disposition() -> None:
    session = _result("failed", cleanup_complete=True)
    assert session.closed_at is not None
    operation = RealtimeOperation(
        "operation-test",
        session.session_id,
        "failed",
        "complete",
        session.created_at,
        session.closed_at,
        error_code="realtime_execution_failed",
    )
    app = create_app(
        settings=_settings(),
        realtime_sessions=RealtimeSessions(
            CancellationProjection(replace(session, operation=operation)),
            deployment_id="test-api",
            default_workspace_id="workspace-default",
        ),
    )
    path = f"{_PATH}/{session.session_id}"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        response = await client.post(f"{path}/cancellations", json={"mode": "abort"})
        current = await client.get(path)
    assert response.status_code == current.status_code == 200
    assert response.json() == current.json()
    document = current.json()
    assert document["error"]["code"] == operation.error_code
    assert document["terminal_operations"][0]["operation_id"] == operation.operation_id
    assert document["connection_url"] is None
    assert document["cleanup_state"] == "complete"


async def test_operation_read_and_session_reference_share_the_original_receipt() -> None:
    session = _result("closed", cleanup_complete=True)
    assert session.closed_at is not None
    receipt = {
        "receipt_id": "receipt-test",
        "requested": {},
        "effective": {"sample_rate_hz": 24_000},
        "observed": {},
        "missing": [],
        "unknown": [],
    }
    operation = RealtimeOperation(
        "operation-test",
        session.session_id,
        "succeeded",
        "complete",
        session.created_at,
        session.closed_at,
        receipt,
    )
    store = Mock()
    store.get.return_value = replace(session, operation=operation)
    store.get_operation.return_value = operation
    app = create_app(
        settings=_settings(),
        realtime_sessions=RealtimeSessions(
            store, deployment_id="test-api", default_workspace_id="workspace-default"
        ),
        realtime_public_stream=RealtimePublicStream(
            store=store, deployment_id="test-api", gateway=Mock()
        ),
    )
    path = f"/v1/nexus/operations/{operation.operation_id}"
    session_path = f"{_PATH}/{session.session_id}"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        original = await client.get(path)
        current = await client.get(session_path)
        assert original.status_code == current.status_code == 200
        assert original.headers["Cache-Control"] == "no-store"
        document = original.json()
        assert document["id"] == operation.operation_id
        assert document["session_id"] == current.json()["id"] == session.session_id
        assert document["receipt"] == receipt
        assert current.json()["terminal_operations"] == [
            {
                "operation_id": document["id"],
                "kind": document["kind"],
                "status": document["status"],
                "cleanup_state": document["cleanup_state"],
                "receipt_id": document["receipt"]["receipt_id"],
            }
        ]
        store.get_operation.assert_called_once_with("test-api", operation.operation_id)

        store.get.return_value = replace(
            session, operation=replace(operation, session_id="session-other")
        )
        assert (await client.get(session_path)).status_code == 503

        store.get_operation.return_value = replace(operation, receipt={**receipt, "private": True})
        invalid = await client.get(path)
        assert invalid.status_code == 503
        assert invalid.json()["error"]["code"] == "operation_unavailable"

        store.get_operation.side_effect = SessionNotFoundError
        absent = await client.get(path)
        assert absent.status_code == 404
        assert absent.json()["error"]["code"] == "operation_not_found"

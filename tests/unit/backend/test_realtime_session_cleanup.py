"""Exercise the cleanup command and the scoped Gateway abort clients together."""

import json
import ssl
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from typing import Any, Literal

import httpx
import pytest

from speechnexus_backend.speech.application.leases import LeaseTransactions
from speechnexus_backend.speech.domain.owners import REALTIME_ASR_POOL, REALTIME_TTS_POOL
from speechnexus_backend.speech.domain.realtime_sessions import (
    RealtimeAbortTarget,
    RealtimeSession,
    SessionPlan,
    SessionUnavailableError,
)
from speechnexus_backend.speech.infrastructure.gateway_execution_client import (
    GatewayExecutionClient,
)
from speechnexus_backend.workers import lease_reconciler

from .test_gateway_execution_client import DIGEST, status_response

_ROUTES_ENV = "SPEECHNEXUS_REALTIME_GATEWAY_ROUTES"
_CA_ENV = "SPEECHNEXUS_REALTIME_GATEWAY_CA_FILE"
_DSN_ENV = "SPEECHNEXUS_REALTIME_CLEANUP_DATABASE_URL"
_LEGACY_GATEWAY_ENV = "SPEECHNEXUS_REALTIME_ABORT_GATEWAY_ID"
_LEGACY_HOST_ENV = "SPEECHNEXUS_REALTIME_ABORT_HOST_NODE_ID"
_LEGACY_ORIGIN_ENV = "SPEECHNEXUS_EXECUTION_GATEWAY_BASE_URL"
_LEGACY_CREDENTIAL_ENV = "SPEECHNEXUS_EXECUTION_GATEWAY_COMPONENT_CREDENTIAL"
_DEPLOYMENT = "deployment-a"
_ROUTES = [
    {
        "gateway_id": f"gateway-{name}",
        "host_node_id": f"node-{name}",
        "origin": f"https://gateway-{name}.invalid",
        "credential": f"synthetic-gateway-credential-{name}",
    }
    for name in ("a", "b")
]
_ABORT_TARGETS = {
    (f"gateway-{name}", f"node-{name}"): RealtimeAbortTarget(
        submit_intent_id=f"intent-{name}",
        operation_id="operation-1",
        attempt_id="attempt-1",
        pool_id=pool,
        fencing_token=fence,
        reason="stream_disconnected",
    )
    for name, pool, fence in (("a", REALTIME_ASR_POOL, 7), ("b", REALTIME_TTS_POOL, 8))
}

type Failure = Literal["connection", "store"] | None


class _ClosingSessionStore:
    def __init__(self, failure: Failure) -> None:
        self._failure = failure

    def closure_candidates(
        self, deployment_id: str, *, after_session_id: str | None, limit: int
    ) -> tuple[str, ...]:
        assert deployment_id == _DEPLOYMENT
        return ("session-1",)

    def reconcile_closure(
        self, deployment_id: str, session_id: str, releases: LeaseTransactions
    ) -> RealtimeSession:
        now = datetime(2026, 12, 3, tzinfo=UTC)
        return RealtimeSession(
            session_id,
            deployment_id,
            "workspace-1",
            now,
            now,
            SessionPlan({}, {}, {}),
            "draining",
            close_mode="abort",
        )

    def abort_targets(
        self, deployment_id: str, session_id: str, *, gateway_id: str, host_node_id: str
    ) -> tuple[RealtimeAbortTarget, ...]:
        assert (deployment_id, session_id) == (_DEPLOYMENT, "session-1")
        if self._failure == "store" and gateway_id == "gateway-a":
            raise SessionUnavailableError
        target = _ABORT_TARGETS[gateway_id, host_node_id]
        return (target,)


class _Pool:
    def open(self) -> None:
        pass

    def close(self) -> None:
        pass


@pytest.fixture
def cleanup_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_DSN_ENV, "postgresql://isolated.invalid")
    monkeypatch.setenv(_ROUTES_ENV, json.dumps(_ROUTES))
    for key in (_CA_ENV, _LEGACY_GATEWAY_ENV, _LEGACY_HOST_ENV):
        monkeypatch.delenv(key, raising=False)


@pytest.mark.usefixtures("cleanup_config")
@pytest.mark.parametrize("failure", [None, "connection", "store"])
def test_cleanup_routes_only_original_aborts_and_keeps_processing_after_a_scope_fails(
    monkeypatch: pytest.MonkeyPatch, failure: Failure
) -> None:
    calls: list[tuple[str, str, str, str]] = []
    aborts: list[dict[str, Any]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        origin = str(request.url.copy_with(path=""))
        calls.append((origin, request.method, request.url.path, request.headers["authorization"]))
        route = next(route for route in _ROUTES if route["origin"] == origin)
        target = _ABORT_TARGETS[route["gateway_id"], route["host_node_id"]]
        if failure == "connection" and route["gateway_id"] == "gateway-a":
            raise httpx.ConnectError("synthetic outage", request=request)
        document = {
            **status_response(),
            "submit_intent_id": target.submit_intent_id,
            "operation_id": target.operation_id,
            "attempt_id": target.attempt_id,
            "pool_id": target.pool_id,
            "fencing_token": target.fencing_token,
            "gateway_id": route["gateway_id"],
            "host_node_id": route["host_node_id"],
        }
        headers = {}
        if request.method == "GET":
            headers["content-type"] = "application/vnd.speechnexus.execution-recovery.v1+json"
            document["abort_recovery"] = {
                "execution_request_digest": DIGEST,
                "document_state": "verified",
                "receipt": None,
            }
        else:
            aborts.append(json.loads(request.content))
        return httpx.Response(200, json=document, headers=headers)

    def open_client(**kwargs: Any) -> GatewayExecutionClient:
        context = kwargs["ssl_context"]
        assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
        return GatewayExecutionClient(**kwargs, _transport=httpx.MockTransport(respond))

    monkeypatch.setattr(lease_reconciler, "speech_pool", lambda *args, **kwargs: _Pool())
    monkeypatch.setattr(lease_reconciler, "verify_realtime_cleanup_role", lambda pool, schema: None)
    monkeypatch.setattr(
        lease_reconciler, "PostgresRealtimeSessions", lambda pool: _ClosingSessionStore(failure)
    )
    monkeypatch.setattr(lease_reconciler, "GatewayExecutionClient", open_client)

    out = StringIO()
    expected_code = lease_reconciler.EXIT_CLEAN if failure is None else lease_reconciler.EXIT_ALARM
    assert (
        lease_reconciler.main(["--realtime-deployment-id", _DEPLOYMENT], out=out) == expected_code
    )
    sweep, summary = (json.loads(line) for line in out.getvalue().splitlines())
    assert sweep["decision"] == ("pending" if failure is None else "unknown")
    assert summary["unknown"] == (0 if failure is None else 1)

    def calls_for(name: str, methods: tuple[str, ...]) -> list[tuple[str, str, str, str]]:
        return [
            (
                f"https://gateway-{name}.invalid",
                method,
                f"/internal/v1/executions/realtime/intent-{name}{suffix}",
                f"Bearer synthetic-gateway-credential-{name}",
            )
            for method, suffix in (("GET", "/recovery"), ("POST", "/abort-intents"))
            if method in methods
        ]

    a_methods = {None: ("GET", "POST"), "connection": ("GET",), "store": ()}[failure]
    assert calls == [*calls_for("a", a_methods), *calls_for("b", ("GET", "POST"))]
    assert [abort["fencing_token"] for abort in aborts] == ([7, 8] if failure is None else [8])
    assert "synthetic-gateway-credential" not in out.getvalue()


@pytest.mark.usefixtures("cleanup_config")
@pytest.mark.parametrize("scoped", [False, True])
def test_legacy_cleanup_opens_a_client_only_for_a_configured_scope(
    monkeypatch: pytest.MonkeyPatch, scoped: bool
) -> None:
    monkeypatch.delenv(_ROUTES_ENV)
    monkeypatch.setenv(_LEGACY_ORIGIN_ENV, "https://legacy-gateway.invalid")
    monkeypatch.setenv(_LEGACY_CREDENTIAL_ENV, "synthetic-legacy-credential")
    if scoped:
        monkeypatch.setenv(_LEGACY_GATEWAY_ENV, "legacy-gateway")
        monkeypatch.setenv(_LEGACY_HOST_ENV, "legacy-node")

    gateways = lease_reconciler.RealtimeCleanupSettings().abort_gateways()
    assert [(gateway.gateway_id, gateway.host_node_id) for gateway in gateways] == (
        [("legacy-gateway", "legacy-node")] if scoped else []
    )


@pytest.mark.usefixtures("cleanup_config")
@pytest.mark.parametrize("invalid", ["malformed", "legacy-gateway", "legacy-host", "ca-file"])
def test_invalid_route_configuration_fails_before_opening_cleanup_database(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, invalid: str
) -> None:
    expected_key = _ROUTES_ENV
    if invalid == "malformed":
        monkeypatch.setenv(_ROUTES_ENV, "synthetic-malformed-secret")
    elif invalid == "legacy-gateway":
        monkeypatch.setenv(_LEGACY_GATEWAY_ENV, "synthetic-legacy-gateway")
    elif invalid == "legacy-host":
        monkeypatch.setenv(_LEGACY_HOST_ENV, "synthetic-legacy-host")
    else:
        monkeypatch.setenv(_CA_ENV, str(tmp_path / "synthetic-ca.pem"))
        expected_key = _CA_ENV

    def unexpected_pool(*args: object, **kwargs: object) -> None:
        pytest.fail("invalid realtime route configuration reached the cleanup database")

    monkeypatch.setattr(lease_reconciler, "speech_pool", unexpected_pool)
    out = StringIO()
    assert (
        lease_reconciler.main(["--realtime-deployment-id", _DEPLOYMENT], out=out)
        == lease_reconciler.EXIT_USAGE
    )
    assert expected_key in out.getvalue()
    assert "synthetic-" not in out.getvalue()

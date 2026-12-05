"""Backend requests abort only for the original realtime stage and Gateway scope."""

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from speechnexus_backend.speech.domain.owners import REALTIME_ASR_POOL, REALTIME_TTS_POOL
from speechnexus_backend.speech.domain.realtime_sessions import RealtimeAbortTarget
from speechnexus_backend.speech.infrastructure.gateway_realtime_abort import (
    GatewayRealtimeAbortClient,
)

from .test_gateway_execution_client import DIGEST, client, status_response

_SUBMIT_PATH = "/internal/v1/executions/intent-1"


def _target(pool_id: str) -> RealtimeAbortTarget:
    return RealtimeAbortTarget(
        submit_intent_id="intent-1",
        operation_id="operation-1",
        attempt_id="attempt-1",
        pool_id=pool_id,
        fencing_token=7,
        reason="stream_disconnected",
    )


def _gateway(handler: Callable[[httpx.Request], httpx.Response]) -> GatewayRealtimeAbortClient:
    return GatewayRealtimeAbortClient(
        lambda: client(handler), gateway_id="gateway-1", host_node_id="node-1"
    )


def _status(request: httpx.Request, pool_id: str, **changes: Any) -> httpx.Response:
    response = {**status_response(), "pool_id": pool_id, **changes}
    headers = {}
    if request.method == "GET":
        headers["content-type"] = "application/vnd.speechnexus.execution-recovery.v1+json"
        response["abort_recovery"] = {
            "execution_request_digest": DIGEST,
            "document_state": "verified",
            "receipt": None,
        }
    return httpx.Response(200, json=response, headers=headers)


@pytest.mark.parametrize("pool_id", [REALTIME_ASR_POOL, REALTIME_TTS_POOL])
def test_abort_requests_the_original_submit_for_either_realtime_pool(pool_id: str) -> None:
    calls: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return _status(request, pool_id)

    assert _gateway(respond).request_abort((_target(pool_id),))
    read, write = calls
    assert (read.method, read.url.path, read.content) == ("GET", _SUBMIT_PATH, b"")
    assert (write.method, write.url.path) == ("POST", _SUBMIT_PATH + "/abort-intents")
    assert json.loads(write.content) == {
        "operation_id": "operation-1",
        "attempt_id": "attempt-1",
        "fencing_token": 7,
        "reason": "stream_disconnected",
        "wait_timeout_ms": 5000,
    }


@pytest.mark.parametrize(
    ("field", "wrong_value"),
    [
        ("pool_id", REALTIME_ASR_POOL),
        ("gateway_id", "gateway-other"),
        ("host_node_id", "node-other"),
    ],
)
@pytest.mark.parametrize("mismatch_on", ["GET", "POST"])
def test_abort_does_not_accept_a_different_pool_or_gateway_scope(
    field: str, wrong_value: str, mismatch_on: str
) -> None:
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        status = {"pool_id": REALTIME_TTS_POOL}
        if request.method == mismatch_on:
            status[field] = wrong_value
        return _status(request, **status)

    assert not _gateway(respond).request_abort((_target(REALTIME_TTS_POOL),))
    assert calls == (["GET"] if mismatch_on == "GET" else ["GET", "POST"])

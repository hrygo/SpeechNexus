"""The engine-reachability fact is observed, readable, and red when the engine is gone.

What these cases pin, in the order the operator reads them:

* a dead endpoint settles an *unreachable* fact naming the endpoint and its
  generation -- no exception escapes, no request is made to anywhere else;
* bringing the endpoint back settles a *reachable* fact again (the fact is a
  moving observation, not a one-shot verdict);
* the readiness probe and the HTTP fact answer the same settled verdict, so
  ``/readyz`` cannot be green while ``/engine-reachability`` says unreachable;
* the fact never carries the bearer token, and never repeats an exception message
  (only the exception class).
"""

from __future__ import annotations

import socket
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from speechnexus_gateway.application.engine_reachability import (
    EngineReachabilityMonitor,
)
from speechnexus_gateway.interfaces.http.engine_reachability import (
    create_engine_reachability_router,
)


def check_names(report: object) -> list[str]:
    return [check.name for check in report.checks]  # type: ignore[attr-defined]


class _Endpoint:
    """The configured target: the monitor only needs the address and the port."""

    def __init__(self, address: str, port: int) -> None:
        self.address = address
        self.port = port


def _closed_port() -> int:
    """A port nothing listens on; the kernel keeps it closed for the test's lifetime."""

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _monitor(port: int, **overrides: object) -> EngineReachabilityMonitor:
    return EngineReachabilityMonitor(
        _Endpoint("127.0.0.1", port),
        interval_seconds=0.01,
        timeout_seconds=1.0,
        instance_id="instance-asr-1",
        instance_generation=11,
        gateway_id="gateway-megacube-1",
        host_node_id="node-megacube-1",
        **overrides,  # type: ignore[arg-type]
    )


async def test_a_dead_endpoint_settles_an_unreachable_fact_naming_the_generation() -> None:
    monitor = _monitor(_closed_port())

    fact = await monitor.probe_once()

    assert fact.reachable is False
    assert fact.consecutive_failures == 1
    # Only the exception class: a message can echo a URL, a header or a body fragment.
    assert fact.last_error == "ConnectError"
    assert fact.instance_id == "instance-asr-1" and fact.instance_generation == 11
    assert fact.target == f"instance-asr-1 (generation 11) at 127.0.0.1:{fact.port}"
    assert fact.as_json()["reachable"] is False


async def test_the_same_endpoint_returns_to_reachable_when_it_comes_back() -> None:
    # One monitor, two verdicts: the fact is an observation, not a startup decision.
    answers = {"fail": True}

    def handle(request: httpx.Request) -> httpx.Response:
        if answers["fail"]:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200, json={"status": "ok"})

    monitor = _monitor(_closed_port(), transport=httpx.MockTransport(handle))

    first = await monitor.probe_once()
    assert first.reachable is False and first.consecutive_failures == 1

    answers["fail"] = False
    second = await monitor.probe_once()
    assert second.reachable is True
    assert second.consecutive_failures == 0 and second.last_error is None

    answers["fail"] = True
    third = await monitor.probe_once()
    assert third.reachable is False and third.consecutive_failures == 1


async def test_a_non_200_answer_is_unreachable_not_a_slow_ok() -> None:
    monitor = _monitor(
        _closed_port(),
        transport=httpx.MockTransport(lambda request: httpx.Response(503, request=request)),
    )

    fact = await monitor.probe_once()

    assert fact.reachable is False
    assert fact.last_error == "http_status_503"


async def test_readiness_answers_from_the_settled_fact_and_refuses_when_unreachable() -> None:
    monitor = _monitor(
        _closed_port(),
        transport=httpx.MockTransport(
            lambda request: (_ for _ in ()).throw(httpx.ConnectError("refused", request=request))
        ),
    )

    # Nothing observed yet: readiness must not claim anything.
    with pytest.raises(RuntimeError, match="has not observed"):
        await monitor.check()

    await monitor.probe_once()
    with pytest.raises(RuntimeError, match="engine unreachable: instance-asr-1"):
        await monitor.check()

    recovered = _monitor(
        _closed_port(),
        transport=httpx.MockTransport(lambda request: httpx.Response(200, request=request)),
    )
    await recovered.probe_once()
    await recovered.check()


def test_the_http_fact_and_readiness_report_the_same_verdict() -> None:
    monitor = _monitor(
        _closed_port(),
        transport=httpx.MockTransport(
            lambda request: (_ for _ in ()).throw(httpx.ConnectError("refused", request=request))
        ),
    )
    app = FastAPI()
    app.include_router(create_engine_reachability_router(monitor=lambda: monitor))
    client = TestClient(app)

    # Before the first probe settles, the answer says so instead of guessing.
    assert client.get("/engine-reachability").json()["status"] == "unobserved"

    import anyio

    anyio.run(monitor.probe_once)
    body = client.get("/engine-reachability").json()

    assert body["status"] == "observed"
    assert body["reachable"] is False
    assert body["instance_generation"] == 11
    assert "bearer_token" not in body


def test_an_absent_lane_reports_unconfigured_instead_of_a_fake_fact() -> None:
    app = FastAPI()
    app.include_router(create_engine_reachability_router(monitor=lambda: None))

    assert TestClient(app).get("/engine-reachability").json() == {"status": "unconfigured"}


async def test_a_configured_asr_lane_puts_the_fact_into_readiness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wiring anchor: readiness cannot be green while the engine is unreachable.

    The monitor is created by the composition root from the ASR lane's own endpoint,
    so the mutation that matters is "the readiness service does not carry it": with
    the probe dropped, ``/readyz`` would stay 200 while every execution fails.
    """

    from speechnexus_gateway import app as app_module
    from speechnexus_gateway.application.readiness import ProbeStatus
    from speechnexus_gateway.file_speech_runtime import load_file_speech_configuration
    from tests.fake.file_asr_configuration import write_configuration
    from tests.unit.gateway.test_file_asr_runtime import configured

    answers = {"fail": True}

    def handle(request: httpx.Request) -> httpx.Response:
        if answers["fail"]:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200, json={"status": "ok"})

    real = EngineReachabilityMonitor

    def build(endpoint: object, **kwargs: object) -> EngineReachabilityMonitor:
        return real(endpoint, transport=httpx.MockTransport(handle), **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(app_module, "EngineReachabilityMonitor", build)
    path, _ = write_configuration(tmp_path / "deployment", port=_closed_port())
    settings = configured(tmp_path, path)
    speech = load_file_speech_configuration(settings)
    assert speech is not None and speech.asr is not None

    app = FastAPI()
    app.state.file_execution_required = True
    service = app_module._build_readiness(settings, app, speech)

    monitor = app.state.engine_reachability
    assert monitor is not None
    assert monitor._instance_id == "instance-test" and monitor._instance_generation == 1

    # Nothing observed yet: readiness must not claim the engine is fine.
    report = await service.inspect()
    engine = next(check for check in report.checks if check.name == "engine_reachability")
    assert check_names(report)[-1] == "engine_reachability"
    assert engine.status is ProbeStatus.FAILED

    await monitor.probe_once()
    report = await service.inspect()
    engine = next(check for check in report.checks if check.name == "engine_reachability")
    assert engine.status is ProbeStatus.FAILED

    answers["fail"] = False
    await monitor.probe_once()
    report = await service.inspect()
    engine = next(check for check in report.checks if check.name == "engine_reachability")
    assert engine.status is ProbeStatus.OK

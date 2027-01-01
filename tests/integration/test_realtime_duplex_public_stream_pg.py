"""Exercise two live media directions over the production public WSS.

Set SPEECHNEXUS_TEST_DUPLEX_BROWSER_DIST to a built Workbench directory to add
the Chromium case. It uses the same isolated PostgreSQL DSN as the socket cases.
"""

import asyncio
import base64
import json
import os
import signal
import time
from collections.abc import Callable
from contextlib import ExitStack, suppress
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryFile
from threading import Event
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr
from speechnexus_contracts import parse
from speechnexus_contracts.execution_stream_models import ExecutionStreamControlEvent
from starlette.types import ASGIApp, Receive, Scope, Send
from tests.integration.test_gateway_recovery_sweep import termination_evidence_for
from tests.integration.test_gateway_submit_http import TOKEN
from tests.integration.test_realtime_duplex_atomic_pg import DuplexAdmission, _duplex
from tests.integration.test_realtime_public_stream_pg import (
    _FINAL,
    _REVIEWED,
    _command,
    _event,
    _public_client,
    _scripted_native,
    _serve_tls,
)
from tests.integration.test_realtime_session_admission_pg import AdmissionDatabase
from tests.integration.test_realtime_session_assembly_pg import _settings
from tests.integration.test_realtime_sessions_pg import Database
from tests.integration.test_realtime_tts_gateway_ws_pg import _write_private
from tests.integration.test_realtime_tts_public_admission_pg import RealtimeTtsAdmission
from tests.integration.test_realtime_tts_public_admission_pg import (
    realtime_tts_admission as realtime_tts_admission,
)
from tests.integration.test_realtime_tts_public_stream_pg import _role
from tests.integration.test_realtime_tts_public_stream_pg import database as database
from tests.integration.test_realtime_tts_stream_pg import (
    _CHUNK,
    _TOKEN,
    NativeRequest,
    _native,
    _sse_response,
)
from tests.support.gateway_recovery import recovery_document
from tests.support.runtime_controller_tls import TLSFiles, tls_files
from tests.unit.gateway.test_vllm_tts import SPEECH_DONE, _speech_pcm
from websockets.sync.client import ClientConnection, connect
from websockets.typing import Origin

from speechnexus_backend.composition.app import create_app
from speechnexus_backend.speech.application.realtime_public_stream import RealtimeOutputPcm
from speechnexus_backend.speech.application.realtime_session_cleanup import (
    CleanupSweep,
    RealtimeSessionCleanup,
)
from speechnexus_backend.speech.domain.realtime_sessions import CancelMode
from speechnexus_backend.speech.infrastructure.coordination_grants import (
    DIMENSIONS,
    coordination_runtime_grants,
)
from speechnexus_backend.speech.infrastructure.gateway_abort_intent_schema import (
    gateway_abort_grants,
    gateway_binding_barrier_grants,
)
from speechnexus_backend.speech.infrastructure.gateway_query_grants import (
    gateway_query_grants,
    gateway_query_target_grants,
)
from speechnexus_backend.speech.infrastructure.gateway_realtime_stream import GatewayRealtimeStream
from speechnexus_backend.speech.infrastructure.leases_postgres import PostgresLeaseTransactions
from speechnexus_backend.speech.infrastructure.postgres_pool import speech_pool
from speechnexus_backend.speech.infrastructure.realtime_admission_facts_postgres import (
    PostgresRealtimeAdmissionPlanner,
)
from speechnexus_backend.speech.infrastructure.realtime_cleanup_schema import (
    realtime_cleanup_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_session_fence_schema import (
    gateway_realtime_asr_segment_grants,
    gateway_realtime_fence_grants,
    gateway_realtime_pcm_profile_grants,
    gateway_realtime_stream_claim_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_session_grants import (
    realtime_session_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_session_policy import (
    PostgresRealtimeSessionPolicy,
)
from speechnexus_backend.speech.infrastructure.realtime_sessions_postgres import (
    PostgresRealtimeSessions,
)
from speechnexus_backend.speech.infrastructure.realtime_submit import build_realtime_submit_requests
from speechnexus_backend.speech.infrastructure.realtime_tts_profile_schema import (
    realtime_tts_profile_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_tts_text_schema import (
    gateway_realtime_tts_text_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_tts_unit_schema import (
    gateway_realtime_tts_unit_grants,
)
from speechnexus_backend.speech.infrastructure.tts_slot_queue import (
    PostgresTtsSlotQueue,
    TtsSlotTicket,
)
from speechnexus_backend.workers.lease_reconciler import RealtimeCleanupSettings
from speechnexus_gateway.app import create_app as create_gateway
from speechnexus_gateway.domain.recovery import InstanceTerminationEvidence
from speechnexus_gateway.domain.submission import StopEvidenceKind, SubmissionIntent
from speechnexus_gateway.domain.tts import BuiltinVoiceBinding
from speechnexus_gateway.infrastructure.node_stop_evidence import NodeStopEvidenceSource
from speechnexus_gateway.settings import Settings as GatewaySettings
from speechnexus_portable_sql.clock import to_epoch_us

pytestmark = pytest.mark.integration

_BROWSER_DIST = os.environ.get("SPEECHNEXUS_TEST_DUPLEX_BROWSER_DIST")
_CANCELLATION_STOPS = {
    "http-cancel": None,
    "ws-cancel": StopEvidenceKind.INSTANCE_TERMINATED_BY_CONTROLLER,
    "ws-cancel-native-retirement": StopEvidenceKind.ENGINE_TERMINAL_RESPONSE,
    "shared-native-cancel": StopEvidenceKind.ENGINE_TERMINAL_RESPONSE,
}
_FLOWS = (
    "media",
    "settled",
    "shared-slot",
    "abort",
    *_CANCELLATION_STOPS,
    "split",
    "split-abort",
    "missing-route",
) + (("browser", "shared-browser") if _BROWSER_DIST else ())
_ROOT = Path(__file__).resolve().parents[2]
_CANCEL_KEY = "synthetic-tts-lane-cancel"
_UTTERANCE = "utterance-cancel-duplex"
_TTS_GATEWAY_TOKEN = "synthetic-distinct-tts-gateway-token"


class _GatewayCalls:
    def __init__(self, app: ASGIApp, *, calls: list[tuple[str, str]]) -> None:
        self._app = app
        self._calls = calls

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            self._calls.append((scope["method"], scope["path"]))
        elif scope["type"] == "websocket":
            self._calls.append(("websocket", scope["path"]))
        await self._app(scope, receive, send)


def _assert_running(client: httpx.Client, asr_id: str, tts_id: str) -> None:
    assert asr_id != tts_id
    for operation_id, lane in ((asr_id, "asr"), (tts_id, "tts")):
        reading = client.get(f"/v1/nexus/operations/{operation_id}")
        assert reading.status_code == 200, reading.text
        facts = reading.json()
        assert (facts["kind"], facts["status"]) == (lane, "running"), facts


async def _browser_stage(output: asyncio.StreamReader, expected: str) -> dict[str, Any]:
    line = await output.readline()
    assert line, f"The browser exited before reporting {expected}"
    stage = json.loads(line)
    assert isinstance(stage, dict) and stage.get("stage") == expected, stage
    return stage


async def _run_browser(
    client: httpx.Client,
    request: dict[str, Any],
    spoken: str,
    *,
    asr_calls: list[str],
    tts_calls: list[NativeRequest],
    finish_asr: Event,
    finish_tts: Event,
) -> None:
    with TemporaryFile() as stderr:
        process = await asyncio.create_subprocess_exec(
            "node",
            str(_ROOT / "scripts/dev-env/workbench-realtime-duplex-probe.mjs"),
            "--url",
            str(client.base_url),
            "--refs-json",
            json.dumps(request),
            "--spoken",
            spoken,
            "--caption",
            _FINAL,
            cwd=_ROOT,
            stdout=asyncio.subprocess.PIPE,
            stderr=stderr,
            start_new_session=True,
        )
        failure = None
        try:
            async with asyncio.timeout(45):
                assert process.stdout is not None
                observed = await _browser_stage(process.stdout, "observed-media")
                session_id = observed["sessionId"]
                asr_id = observed["asrId"]
                tts_id = observed["ttsId"]
                assert all(
                    isinstance(value, str) and value for value in (session_id, asr_id, tts_id)
                )
                assert len(asr_calls) == len(tts_calls) == 1
                await asyncio.to_thread(_assert_running, client, asr_id, tts_id)
                finish_tts.set()
                finish_asr.set()
                done = await _browser_stage(process.stdout, "done")
                assert done["sessionId"] == session_id, done
                assert done["socketCount"] == 1, done
                assert done["renderedSamples"] == len(_CHUNK) // 2, done
                assert done["microphoneFrames"] > 0, done
                assert done["captionChars"] == len(_FINAL), done
                assert done["stoppedTrack"] is True and done["stoppedContexts"] is True, done
                assert await process.wait() == 0
        except (AssertionError, ValueError, TimeoutError) as exc:
            failure = exc
            raise
        finally:
            finish_tts.set()
            finish_asr.set()
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                await process.wait()
            if failure is not None:
                stderr.seek(0)
                if diagnostic := stderr.read().decode(errors="replace"):
                    failure.add_note(diagnostic)


def _target(recipe: DuplexAdmission, lane: str) -> dict[str, str | int]:
    component = recipe.recipe.asr if lane == "asr" else recipe.recipe.tts
    (stage,) = component.approved.stages
    binding = stage.runtime_plan.binding
    return {
        "host_node_id": binding.target_node_id,
        "gateway_id": binding.gateway_id,
        "pool_id": binding.pool_id,
        "instance_id": component.stage_pins[0].instance_id,
        "instance_generation": 1,
        "binding_revision_id": binding.binding_revision_id,
    }


def _abort_before_input(
    socket: ClientConnection, client: httpx.Client, session_id: str, cleanup: RealtimeSessionCleanup
) -> None:
    _command(socket, "nexus.session.close", "close-duplex", mode="abort")
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        if cleanup.run_once(limit=1) == (CleanupSweep(session_id, "settled"),):
            break
        time.sleep(0.025)
    asr_done = _event(socket, "nexus.operation.done")
    tts_done = _event(socket, "nexus.operation.done")
    closed = _event(socket, "nexus.session.closed")
    assert [(event["kind"], event["status"], event["seq"]) for event in (asr_done, tts_done)] == [
        ("asr", "cancelled", 1),
        ("tts", "cancelled", 2),
    ]
    assert asr_done["operation_id"] != tts_done["operation_id"]
    assert (closed["seq"], closed["status"], closed["cleanup_state"]) == (3, "closed", "complete")
    assert [reference["operation_id"] for reference in closed["operations"]] == [
        asr_done["operation_id"],
        tts_done["operation_id"],
    ]
    snapshot = client.get(f"/v1/nexus/realtime/sessions/{session_id}")
    assert snapshot.status_code == 200
    assert snapshot.json()["terminal_operations"] == [
        {**reference, "cleanup_state": "complete"} for reference in closed["operations"]
    ]
    for done in (asr_done, tts_done):
        operation = client.get(f"/v1/nexus/operations/{done['operation_id']}")
        assert operation.status_code == 200
        assert operation.json()["status"] == done["status"]
        assert operation.json()["kind"] == done["kind"]


def _cancel_http(client: httpx.Client, operation_id: str, key: str) -> httpx.Response:
    return client.post(
        f"/v1/nexus/operations/{operation_id}/cancellations",
        headers={"Idempotency-Key": key},
    )


def _accepted_cancellation(response: httpx.Response, operation_id: str) -> dict[str, Any]:
    assert response.status_code == 202, response.text
    assert int(response.headers["Retry-After"]) >= 1
    receipt = dict(parse("OperationCancellation", response.json()))
    assert receipt["accepted"] is True and receipt["operation_id"] == operation_id
    assert receipt["status"] in {"accepted", "running"} and receipt["cleanup_state"] == "pending"
    return receipt


def _assert_duplex_budget(db: Database, released: set[str], *, shared: bool = False) -> None:
    leases = db.admin.execute(
        "SELECT l.pool_id, l.reserved_slots, l.lease_state, l.budget_released_at_us, "
        "i.held_slots, i.quarantined_slots "
        "FROM admission_leases l JOIN engine_instances i "
        "USING (instance_id, instance_generation, pool_id)"
    ).fetchall()
    assert {row["pool_id"] for row in leases} == {"asr-realtime", "tts-realtime"}
    assert len(leases) == 2
    for row in leases:
        settled = row["pool_id"] in released
        assert (row["lease_state"] == "released") == settled, row
        assert (row["budget_released_at_us"] is not None) == settled, row
        assert row["held_slots"] == (0 if settled else row["reserved_slots"]), row
        assert row["quarantined_slots"] == 0, row
    held = 2 - len(released) if shared else int(len(released) != 2)
    assert db.admin.execute(
        "SELECT quota_state FROM admission_attempts ORDER BY quota_state"
    ).fetchall() == (
        [{"quota_state": "held"}] * held
        + [{"quota_state": "released"}] * ((2 if shared else 1) - held)
    )
    assert db.admin.execute(
        "SELECT held_attempts, quarantined_attempts FROM workspace_quotas"
    ).fetchall() == [{"held_attempts": held, "quarantined_attempts": 0}]


def _host_budgets(db: Database) -> dict[str, tuple[int, ...]]:
    return {
        row["host_node_id"]: tuple(
            row[prefix + dimension]
            for prefix in ("held_", "quarantined_")
            for dimension in DIMENSIONS
        )
        for row in db.admin.execute("SELECT * FROM host_nodes").fetchall()
    }


def _assert_original_split_submits(duplex: DuplexAdmission, session_id: str) -> set[str]:
    db = duplex.setup.database
    [pin] = db.admin.execute(
        "SELECT session_id, connection_id, operation_id, attempt_id "
        "FROM speech_realtime_session_connections"
    ).fetchall()
    assert pin["session_id"] == session_id
    assert db.admin.execute(
        "SELECT operation_id, attempt_id FROM admission_attempts"
    ).fetchall() == [{key: pin[key] for key in ("operation_id", "attempt_id")}]
    handoff = duplex.store().read_stream_handoff(
        duplex.setup.deployment_id, session_id, pin["connection_id"]
    )
    expected = {
        request["submit_intent_id"]: request for request in build_realtime_submit_requests(handoff)
    }
    assert len(expected) == 2
    for request in expected.values():
        document = dict(request)
        target = _target(duplex, request["command"]["kind"])
        assert {key: document[key] for key in target} == target
    submits = db.admin.execute(
        "SELECT s.submit_intent_id, s.request_document, c.claimed_at_us "
        "FROM submit_intents AS s LEFT JOIN gateway_realtime_stream_claims AS c "
        "USING (submit_intent_id)"
    ).fetchall()
    assert {row["submit_intent_id"] for row in submits} == expected.keys()
    for row in submits:
        assert row["claimed_at_us"] is not None
        assert (
            json.loads(row["request_document"])["execution_request"]
            == expected[row["submit_intent_id"]]
        )
    return set(expected)


def _wait_for(condition: Callable[[], bool], message: str) -> None:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.02)
    pytest.fail(message)


def _cancel_tts_lane(
    socket: ClientConnection,
    client: httpx.Client,
    db: Database,
    session_id: str,
    cleanup: RealtimeSessionCleanup,
    tls: TLSFiles,
    *,
    expected_stop: StopEvidenceKind | None,
    spoken: str,
    finish_asr: Event,
    finish_tts: Event,
    cancel_notified: Event,
    stop_checked: Event,
    prove_stop: Event,
    shared: bool = False,
) -> tuple[str, dict[str, Any]]:
    sent = expected_stop is not None
    _command(socket, "nexus.tts.start", "start-cancel-tts", utterance_id=_UTTERANCE)
    tts_id = _event(socket, "nexus.tts.started")["operation_id"]
    _command(
        socket,
        "nexus.tts.append_text",
        "buffer-cancel-tts",
        utterance_id=_UTTERANCE,
        text_seq=1,
        text=spoken,
    )
    assert _event(socket, "nexus.tts.text_ack")["operation_id"] == tts_id
    _assert_duplex_budget(db, set(), shared=shared)
    if sent:
        _command(
            socket,
            "nexus.tts.append_text",
            "buffer-next-tts",
            utterance_id=_UTTERANCE,
            text_seq=2,
            text=spoken,
        )
        assert _event(socket, "nexus.tts.text_ack")["accepted_through_text_seq"] == 2
        _command(
            socket,
            "nexus.tts.commit_text",
            "send-first-tts",
            utterance_id=_UTTERANCE,
            through_text_seq=1,
        )
        assert _event(socket, "nexus.tts.text_ack")["client_event_id"] == "send-first-tts"
        pcm = _event(socket, "nexus.tts.audio.delta")
        assert pcm["operation_id"] == tts_id
        assert base64.b64decode(pcm["audio"], validate=True) == _CHUNK
        _command(socket, "nexus.tts.cancel", _CANCEL_KEY, utterance_id=_UTTERANCE)
    else:
        lost: list[dict[str, Any]] = []

        def lose_reply(response: httpx.Response) -> None:
            # Discard a real committed HTTPS response at the caller boundary.
            response.read()
            lost.append(_accepted_cancellation(response, tts_id))
            raise httpx.ReadError("synthetic loss of the cancellation reply")

        with (
            httpx.Client(
                base_url=client.base_url,
                verify=tls.client_context(),
                trust_env=False,
                timeout=5,
                event_hooks={"response": [lose_reply]},
            ) as disconnected,
            pytest.raises(httpx.ReadError, match="synthetic loss"),
        ):
            _cancel_http(disconnected, tts_id, _CANCEL_KEY)
        [original] = lost
        assert cancel_notified.wait(3), "HTTPS cancellation did not detach the TTS transport"

    # The cancel command has no standalone acknowledgement. A subsequent ASR
    # acknowledgement shows the same socket still processes the other lane.
    audio = base64.b64encode(_REVIEWED).decode("ascii")
    _command(socket, "input_audio_buffer.append", "mic-after-cancel", audio=audio)
    assert _event(socket, "nexus.input.ack")["accepted_through_sample"] == 2400
    receipt = _accepted_cancellation(_cancel_http(client, tts_id, _CANCEL_KEY), tts_id)
    assert receipt["status"] == ("running" if sent else "accepted")
    if not sent:
        assert receipt == original
    if sent:
        _command(socket, "nexus.tts.cancel", _CANCEL_KEY, utterance_id=_UTTERANCE)
    _command(
        socket,
        "nexus.tts.commit_text",
        "forbidden-tts-send",
        utterance_id=_UTTERANCE,
        through_text_seq=2 if sent else 1,
    )
    assert _event(socket, "error")["error"]["code"] == "tts_stage_cancel_requested"
    closures = db.admin.execute(
        "SELECT session_id,close_mode FROM speech_realtime_session_closures"
    ).fetchall()
    if shared:
        assert len(closures) == 1
        assert closures[0]["session_id"] != session_id and closures[0]["close_mode"] == "abort"
    else:
        assert closures == []
    _assert_duplex_budget(db, set(), shared=shared)

    _command(socket, "input_audio_buffer.commit", "mic-commit-after-cancel")
    _event(socket, "input_audio_buffer.committed")
    asr_id = _event(socket, "nexus.transcription.segment_closed")["operation_id"]
    _event(socket, "nexus.input.ack")
    assert _event(socket, "nexus.transcription.hypothesis")["operation_id"] == asr_id
    sibling = _cancel_http(client, asr_id, "synthetic-asr-lane-rejected")
    assert sibling.status_code == 409, sibling.text
    assert sibling.json()["error"]["code"] == "operation_cancellation_not_supported"
    finish_asr.set()
    assert (
        _event(socket, "conversation.item.input_audio_transcription.completed")["transcript"]
        == _FINAL
    )
    assert client.get(f"/v1/nexus/operations/{asr_id}").json()["status"] == "running"

    submits = {
        row["pool_id"]: row["submit_intent_id"]
        for row in db.admin.execute(
            "SELECT l.pool_id, s.submit_intent_id FROM submit_intents s "
            "JOIN admission_leases l USING (lease_id)"
        ).fetchall()
    }
    tts_submit = submits["tts-realtime"]

    def tts_submit_state() -> str:
        fact = db.admin.execute(
            "SELECT execution_state FROM submit_intents WHERE submit_intent_id = %s",
            (tts_submit,),
        ).fetchone()
        assert fact is not None and isinstance(fact["execution_state"], str)
        return fact["execution_state"]

    if sent:
        # A recovery sweep has observed the original send, but has no proof it stopped.
        assert stop_checked.wait(4), "Gateway did not consult the stop authority"
        cleanup.run_once(limit=1)
        _assert_duplex_budget(db, set(), shared=shared)
        assert (
            db.admin.execute(
                "SELECT evidence_kind FROM execution_stop_evidence WHERE submit_intent_id = %s",
                (tts_submit,),
            ).fetchall()
            == []
        )
        assert tts_submit_state() in {"executing", "stopping", "unknown_quarantined"}
        # EOF at the synthetic native endpoint carries no successful terminal.
        finish_tts.set()
        if expected_stop is StopEvidenceKind.INSTANCE_TERMINATED_BY_CONTROLLER:
            prove_stop.set()
        _wait_for(
            lambda: tts_submit_state() == "aborted", "Gateway did not record verified TTS stop"
        )
    else:
        _wait_for(
            lambda: tts_submit_state() == "failed", "Gateway did not prove the TTS no-send case"
        )

    # Having the execution proof alone is still insufficient to publish done.
    _assert_duplex_budget(db, set(), shared=shared)
    before_release = client.get(f"/v1/nexus/operations/{tts_id}")
    assert before_release.status_code == 200, before_release.text
    assert before_release.json()["status"] == receipt["status"]
    with pytest.raises(TimeoutError):
        socket.recv(timeout=0.15)

    def lane_settled() -> bool:
        cleanup.run_once(limit=1)
        operation = client.get(f"/v1/nexus/operations/{tts_id}")
        assert operation.status_code == 200, operation.text
        return bool(operation.json()["status"] == "cancelled")

    _wait_for(lane_settled, "Backend did not settle the cancelled TTS stage")
    done = _event(socket, "nexus.operation.done")
    assert (done["operation_id"], done["kind"], done["status"]) == (tts_id, "tts", "cancelled")
    assert done["cleanup_state"] == "complete"
    assert done["client_event_id"] == (_CANCEL_KEY if sent else None)
    _assert_duplex_budget(db, {"tts-realtime"}, shared=shared)
    assert db.admin.execute(
        "SELECT submit_intent_id, evidence_kind FROM execution_stop_evidence "
        "WHERE submit_intent_id = %s",
        (tts_submit,),
    ).fetchall() == (
        [{"submit_intent_id": tts_submit, "evidence_kind": expected_stop}] if sent else []
    )
    assert db.admin.execute(
        "SELECT count(*) AS permits FROM gateway_realtime_tts_units"
    ).fetchone() == {"permits": int(sent)}
    assert client.get(f"/v1/nexus/realtime/sessions/{session_id}").json()["status"] == "active"
    _command(socket, "input_audio_buffer.clear", "mic-clear-after-tts-cancelled")
    _event(socket, "input_audio_buffer.cleared")
    _event(socket, "nexus.input.ack")
    assert _accepted_cancellation(_cancel_http(client, tts_id, _CANCEL_KEY), tts_id) == receipt
    terminal = _cancel_http(client, tts_id, "cancel-tts-already-terminal")
    assert terminal.status_code == 200, terminal.text
    result = parse("OperationCancellation", terminal.json())
    assert (result["operation_id"], result["accepted"], result["status"]) == (
        tts_id,
        False,
        "cancelled",
    )
    return tts_id, receipt


@pytest.mark.parametrize("flow", _FLOWS)
async def test_duplex_uses_one_public_socket_with_durable_stage_outcomes(
    realtime_tts_admission: RealtimeTtsAdmission,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    flow: str,
) -> None:
    split = flow in ("split", "split-abort", "missing-route")
    settle = flow in ("settled", "split", "shared-slot")
    shared = flow.startswith("shared-")
    browser = flow in ("browser", "shared-browser")
    native_retirement = _CANCELLATION_STOPS.get(flow) is StopEvidenceKind.ENGINE_TERMINAL_RESPONSE
    duplex = _duplex(setup=realtime_tts_admission, recipes=tmp_path, shared_host=not split)
    db = duplex.setup.database
    asr_path, tts_path, duplex_path = duplex.recipe_paths
    asr_target, tts_target = (_target(duplex, kind) for kind in ("asr", "tts"))
    for field in ("gateway_id", "host_node_id"):
        assert (asr_target[field] != tts_target[field]) == split
    initial_budgets = _host_budgets(db) if split else {}
    catalogue = AdmissionDatabase(
        db,
        datetime.now(UTC),
        PostgresRealtimeAdmissionPlanner((duplex.recipe,), max_command_bytes=65_536),
    )
    finish_tts = Event()
    native_tts_retired = Event()
    tts_transport_drained = Event()
    cancel_notified = Event()
    stop_checked = Event()
    prove_stop = Event()
    spoken = "合成😀语音"
    receive_tts = GatewayRealtimeStream.receive_tts
    close_transport = GatewayRealtimeStream.close

    async def observe_tts_transport(
        stream: GatewayRealtimeStream,
    ) -> ExecutionStreamControlEvent | RealtimeOutputPcm | None:
        event = await receive_tts(stream)
        if event is None:
            tts_transport_drained.set()
        return event

    if flow == "media" or settle:
        monkeypatch.setattr(GatewayRealtimeStream, "receive_tts", observe_tts_transport)

    async def observe_close(stream: GatewayRealtimeStream, mode: CancelMode) -> None:
        if mode == "abort":
            cancel_notified.set()
        await close_transport(stream, mode)

    if flow == "http-cancel" or native_retirement:
        monkeypatch.setattr(GatewayRealtimeStream, "close", observe_close)

    async def respond(writer: asyncio.StreamWriter, request: NativeRequest) -> None:
        assert request.body["input"] == spoken
        writer.write(_sse_response(request) + _speech_pcm(_CHUNK))
        await writer.drain()
        assert await asyncio.to_thread(finish_tts.wait, 5)
        if native_retirement:
            native_tts_retired.set()
        elif flow != "ws-cancel":
            writer.write(SPEECH_DONE)
            await writer.drain()
            native_tts_retired.set()

    with (
        _role(db, "duplex_api") as (api, api_dsn),
        _role(db, "duplex_writer") as (writer, writer_dsn),
        _role(db, "duplex_reader") as (reader, reader_dsn),
        _role(db, "duplex_cleanup") as (cleanup_role, cleanup_dsn),
        _scripted_native(catalogue, tmp_path, browser_capture=browser) as (
            asr_endpoint,
            finish_asr,
            asr_calls,
        ),
    ):
        schema = db.schema
        for grant in (
            *realtime_session_grants(schema, api),
            *realtime_cleanup_grants(schema, cleanup_role),
            *coordination_runtime_grants(schema, speech_role=db.role, gateway_role=writer),
            *gateway_query_target_grants(schema, writer),
            *gateway_query_grants(schema, reader),
            *gateway_binding_barrier_grants(schema, writer),
            *gateway_abort_grants(schema, writer),
            *gateway_realtime_fence_grants(schema, writer),
            *gateway_realtime_stream_claim_grants(schema, writer),
            *gateway_realtime_pcm_profile_grants(schema, writer),
            *gateway_realtime_asr_segment_grants(schema, writer),
            *realtime_tts_profile_grants(schema, writer),
            *gateway_realtime_tts_unit_grants(schema, writer),
            *gateway_realtime_tts_text_grants(schema, writer),
        ):
            db.admin.execute(grant)
        settings = _settings(db, api_dsn.get_secret_value(), asr_path).model_copy(
            update={
                "realtime_tts_enabled": "true",
                "realtime_tts_recipe_file": tts_path,
                "realtime_duplex_recipe_file": duplex_path,
                "realtime_deployment_id": duplex.setup.deployment_id,
                "capability_default_workspace_id": duplex.intent.request["workspace_id"],
                "speech_shared_tts_slot_enabled": shared,
            }
        )
        private_asr = json.loads(asr_endpoint.read_text())
        _write_private(asr_endpoint, {**private_asr, "target": asr_target})
        monkeypatch.setenv("SPEECHNEXUS_ENGINE_ALLOWED_ADDRESSES", "127.0.0.1")
        tts = duplex.recipe.tts.tts
        assert tts is not None
        policy = duplex.setup.tts_policy
        voice = BuiltinVoiceBinding(
            tts.voice_id, tts.voice_revision, tts.voice_revision_id, policy.voice
        )

        def retirement(_request_id: str) -> bool | None:
            if native_retirement and cancel_notified.is_set():
                stop_checked.set()
            return native_tts_retired.is_set() if settle or native_retirement else None

        async with _native(respond, retirement=retirement) as (port, tts_calls):
            endpoint = _write_private(
                tmp_path / "native-tts.json",
                {
                    "protocol": "vllm_api_key_v1",
                    "target": tts_target,
                    "address": "127.0.0.1",
                    "port": port,
                    "served_model": "synthetic-tts",
                    "bearer_token": _TOKEN,
                },
            )
            config = _write_private(
                tmp_path / "engine-tts.json",
                {
                    "protocol": "realtime_tts_v1",
                    "controlled_endpoint_file": str(endpoint),
                    "tts_policy": asdict(policy),
                    "builtin_voice_binding": asdict(voice),
                },
            )
            tls = tls_files(tmp_path / "tls")
            recovery_config = None
            if flow == "ws-cancel":
                (tts_stage,) = duplex.recipe.tts.approved.stages
                binding = tts_stage.runtime_plan.binding
                recovery = recovery_document(ca=tls.certificate, port=9)
                recovery.update(
                    bindings=[
                        {
                            "pool_id": binding.pool_id,
                            "binding_revision_id": binding.binding_revision_id,
                            "approved_template_id": binding.approved_template_id,
                            "manifest_id": binding.manifest_id,
                            "config_digest": binding.config_digest,
                        }
                    ],
                    scan_interval_seconds=0.05,
                    batch_size=1,
                    pass_budget_seconds=1,
                )
                recovery_config = _write_private(tmp_path / "recovery.json", recovery)

                def observe_stop(
                    _source: NodeStopEvidenceSource,
                    intent: SubmissionIntent,
                ) -> InstanceTerminationEvidence | None:
                    identity = intent.identity
                    assert (
                        identity.pool_id,
                        identity.instance_id,
                        identity.instance_generation,
                    ) == (
                        tts_target["pool_id"],
                        tts_target["instance_id"],
                        tts_target["instance_generation"],
                    )
                    stop_checked.set()
                    if not prove_stop.is_set():
                        return None
                    return termination_evidence_for(
                        identity.submit_intent_id,
                        instance_id=identity.instance_id,
                        instance_generation=identity.instance_generation,
                    )

                # Only the external controller observation is synthetic. The
                # Gateway worker and both production ledgers remain live.
                monkeypatch.setattr(NodeStopEvidenceSource, "termination_evidence", observe_stop)

            def build_gateway(
                target: dict[str, str | int], token: str, *, asr: Path | None, tts: Path | None
            ) -> FastAPI:
                return create_gateway(
                    settings=GatewaySettings(
                        _env_file=None,
                        control_database_url=writer_dsn,
                        control_query_database_url=reader_dsn,
                        control_schema=schema,
                        node_id=str(target["host_node_id"]),
                        gateway_id=str(target["gateway_id"]),
                        component_token=SecretStr(token),
                        ingress_lock_directory=tmp_path,
                        realtime_asr_endpoint_file=asr,
                        realtime_tts_config_file=tts,
                        recovery_config_file=recovery_config,
                        recovery_node_component_token=(
                            SecretStr("synthetic-independent-node-stop-token")
                            if recovery_config
                            else None
                        ),
                    )
                )

            gateway = build_gateway(
                asr_target, TOKEN, asr=asr_endpoint, tts=None if split else config
            )
            gateway_calls: list[list[tuple[str, str]]] = []

            def open_split_gateways(stack: ExitStack) -> dict[str, object]:
                routes = []
                for target, token, app in (
                    (asr_target, TOKEN, gateway),
                    (
                        tts_target,
                        _TTS_GATEWAY_TOKEN,
                        build_gateway(tts_target, _TTS_GATEWAY_TOKEN, asr=None, tts=config),
                    ),
                ):
                    calls: list[tuple[str, str]] = []
                    gateway_calls.append(calls)
                    app.add_middleware(_GatewayCalls, calls=calls)

                    def serve_gateway(_origin: str, gateway_app: FastAPI = app) -> FastAPI:
                        return gateway_app

                    origin = stack.enter_context(_serve_tls(serve_gateway, tls))
                    routes.append(
                        {
                            "gateway_id": target["gateway_id"],
                            "host_node_id": target["host_node_id"],
                            "origin": origin,
                            "credential": token,
                        }
                    )
                assert routes[0]["origin"] != routes[1]["origin"]
                if flow == "missing-route":
                    routes.pop()
                return {
                    "execution_gateway_base_url": None,
                    "execution_gateway_component_credential": None,
                    "realtime_gateway_routes": SecretStr(json.dumps(routes)),
                    "realtime_gateway_ca_file": tls.certificate,
                }

            def run_client() -> tuple[str, dict[str, Any]] | None:
                workbench_dist = None
                if browser:
                    assert _BROWSER_DIST
                    workbench_dist = Path(_BROWSER_DIST).resolve()
                    assert (workbench_dist / "index.html").is_file(), (
                        "Set SPEECHNEXUS_TEST_DUPLEX_BROWSER_DIST to a built Workbench"
                    )
                    assert (workbench_dist / "assets").is_dir(), (
                        "The built Workbench is missing its assets directory"
                    )
                cancelled: tuple[str, dict[str, Any]] | None = None
                with ExitStack() as transports:
                    if split:
                        split_settings = settings.model_copy(update=open_split_gateways(transports))
                        if flow == "missing-route":
                            placement = f"{tts_target['gateway_id']}@{tts_target['host_node_id']}"
                            with pytest.raises(ValueError) as refused:
                                create_app(settings=split_settings)
                            assert str(refused.value) == (
                                "SPEECHNEXUS_REALTIME_GATEWAY_ROUTES missing approved Gateway "
                                f"placements: {placement}"
                            )
                            assert gateway_calls == [[], []]
                            assert not asr_calls and not tts_calls
                            return None

                        def build_public(origin: str) -> FastAPI:
                            return create_app(
                                settings=split_settings.model_copy(
                                    update={
                                        "asset_allowed_hosts": ("127.0.0.1",),
                                        "asset_allowed_origins": (origin,),
                                    }
                                )
                            )

                        origin = transports.enter_context(_serve_tls(build_public, tls))
                        client = transports.enter_context(
                            httpx.Client(
                                base_url=origin,
                                verify=tls.client_context(),
                                trust_env=False,
                                timeout=5,
                            )
                        )
                    else:
                        client = transports.enter_context(
                            _public_client(settings, gateway, tls, workbench_dist=workbench_dist)
                        )
                    if browser:
                        asyncio.run(
                            _run_browser(
                                client,
                                duplex.intent.request,
                                spoken,
                                asr_calls=asr_calls,
                                tts_calls=tts_calls,
                                finish_asr=finish_asr,
                                finish_tts=finish_tts,
                            )
                        )
                        return None
                    created = client.post("/v1/nexus/realtime/sessions", json=duplex.intent.request)
                    assert created.status_code == 201, created.text
                    session = created.json()
                    origin = str(client.base_url).rstrip("/")
                    with connect(
                        origin.replace("https://", "wss://", 1) + session["connection_url"],
                        ssl=tls.client_context(),
                        origin=Origin(origin),
                        proxy=None,
                    ) as socket:
                        sequenced = []
                        _event(socket, "session.created")

                        def output(kind: str) -> dict[str, Any]:
                            event = _event(socket, kind)
                            sequenced.append(event["seq"])
                            assert (
                                event["session_id"] == session["id"] and event["stream_epoch"] == 1
                            )
                            return event

                        ready = output("nexus.session.ready")
                        assert set(ready["effective_configuration"]["models"]) == {"asr", "tts"}
                        if shared:
                            assert db.admin.execute(
                                "SELECT pool_id FROM admission_leases"
                            ).fetchall() == [{"pool_id": "asr-realtime"}]
                        if flow == "abort" or flow in _CANCELLATION_STOPS:
                            with speech_pool(cleanup_dsn.get_secret_value(), schema=schema) as pool:
                                cleanup = RealtimeSessionCleanup(
                                    PostgresRealtimeSessions(
                                        pool, PostgresRealtimeSessionPolicy().resolve
                                    ),
                                    PostgresLeaseTransactions(pool),
                                    deployment_id=duplex.setup.deployment_id,
                                )
                                if flow == "abort":
                                    _abort_before_input(socket, client, session["id"], cleanup)
                                    return None
                                cancelled = _cancel_tts_lane(
                                    socket,
                                    client,
                                    db,
                                    session["id"],
                                    cleanup,
                                    tls,
                                    expected_stop=_CANCELLATION_STOPS[flow],
                                    spoken=spoken,
                                    finish_asr=finish_asr,
                                    finish_tts=finish_tts,
                                    cancel_notified=cancel_notified,
                                    stop_checked=stop_checked,
                                    prove_stop=prove_stop,
                                    shared=shared,
                                )
                                # Losing the socket triggers the ordinary session
                                # recovery, which may now release the ASR lease.
                                socket.close()
                                _wait_for(
                                    lambda: (
                                        cleanup.run_once(limit=1)
                                        == (CleanupSweep(session["id"], "settled"),)
                                    ),
                                    "Backend did not settle the disconnected session",
                                )
                                _assert_duplex_budget(
                                    db, {"asr-realtime", "tts-realtime"}, shared=shared
                                )
                        if cancelled is not None:
                            return cancelled
                        if shared:
                            waiter = TtsSlotTicket(
                                "file-ahead-of-pcm",
                                "tts-realtime",
                                "sha256:" + "7" * 64,
                                to_epoch_us(datetime.now(UTC) + timedelta(seconds=20)),
                            )
                            PostgresTtsSlotQueue(db.pool).enroll(waiter)
                        _command(
                            socket, "nexus.tts.start", "shared", utterance_id="utterance-duplex"
                        )
                        if shared:
                            _wait_for(
                                lambda: bool(
                                    db.admin.execute(
                                        "SELECT 1 FROM tts_slot_waiters "
                                        "WHERE realtime_session_id IS NOT NULL"
                                    ).fetchone()
                                ),
                                "The PCM operation must persist in the file queue",
                            )
                            _command(socket, "input_audio_buffer.clear", "mic-while-tts-waits")
                            _event(socket, "input_audio_buffer.cleared")
                            output("nexus.input.ack")
                            assert db.admin.execute(
                                "SELECT pool_id FROM admission_leases"
                            ).fetchall() == [{"pool_id": "asr-realtime"}]
                            assert not tts_calls
                            db.admin.execute(
                                "INSERT INTO speech_tts_cancellation "
                                "(operation_id, reason, requested_at_us) "
                                "VALUES (%s, 'client_cancelled', %s)",
                                (waiter.operation_id, to_epoch_us(datetime.now(UTC))),
                            )
                        tts_id = output("nexus.tts.started")["operation_id"]
                        audio = base64.b64encode(_REVIEWED).decode("ascii")
                        _command(socket, "input_audio_buffer.append", "shared", audio=audio)
                        assert _event(socket, "error")["error"]["code"] == "idempotency_conflict"
                        _command(socket, "input_audio_buffer.append", "mic-append", audio=audio)
                        assert output("nexus.input.ack")["accepted_through_sample"] == 2400
                        _command(socket, "input_audio_buffer.commit", "mic-commit")
                        _event(socket, "input_audio_buffer.committed")
                        asr_id = output("nexus.transcription.segment_closed")["operation_id"]
                        assert asr_id != tts_id
                        output("nexus.input.ack")
                        assert output("nexus.transcription.hypothesis")["operation_id"] == asr_id
                        _command(
                            socket,
                            "nexus.tts.append_text",
                            "text-append",
                            utterance_id="utterance-duplex",
                            text_seq=1,
                            text=spoken,
                        )
                        assert output("nexus.tts.text_ack")["operation_id"] == tts_id
                        _command(
                            socket,
                            "nexus.tts.finish_text",
                            "text-finish",
                            utterance_id="utterance-duplex",
                        )
                        output("nexus.tts.text_ack")
                        pcm = output("nexus.tts.audio.delta")
                        assert pcm["operation_id"] == tts_id
                        assert base64.b64decode(pcm["audio"], validate=True) == _CHUNK
                        # Both native requests are still awaiting their independent tails.
                        assert len(asr_calls) == len(tts_calls) == 1
                        _assert_running(client, asr_id, tts_id)
                        original_submits = (
                            _assert_original_split_submits(duplex, session["id"])
                            if split
                            else set()
                        )
                        assert sequenced == list(range(len(sequenced)))
                        if flow == "split-abort":
                            socket.close()
                            routes = RealtimeCleanupSettings(
                                database_url=cleanup_dsn,
                                gateway_routes=split_settings.realtime_gateway_routes,
                                gateway_ca_file=tls.certificate,
                            ).abort_gateways()
                            with speech_pool(cleanup_dsn.get_secret_value(), schema=schema) as pool:
                                cleanup = RealtimeSessionCleanup(
                                    PostgresRealtimeSessions(
                                        pool, PostgresRealtimeSessionPolicy().resolve
                                    ),
                                    PostgresLeaseTransactions(pool),
                                    deployment_id=duplex.setup.deployment_id,
                                    abort_gateways=routes,
                                )

                                def aborts_received() -> bool:
                                    cleanup.run_once(limit=1)
                                    rows = db.admin.execute(
                                        "SELECT submit_intent_id FROM gateway_abort_intents"
                                    ).fetchall()
                                    return {
                                        row["submit_intent_id"] for row in rows
                                    } == original_submits

                                _wait_for(
                                    aborts_received, "Both original abort receipts are required"
                                )
                            _assert_duplex_budget(db, set())
                            assert (
                                db.admin.execute("SELECT 1 FROM execution_stop_evidence").fetchone()
                                is None
                            )
                            for calls in gateway_calls:
                                [(_, read), (_, write)] = calls[2:]
                                assert calls[2][0] == "GET" and calls[3][0] == "POST"
                                assert read.removesuffix("/recovery") == write.removesuffix(
                                    "/abort-intents"
                                )
                            return None
                        finish_tts.set()
                        assert tts_transport_drained.wait(2)
                        _command(socket, "input_audio_buffer.clear", "mic-clear-after-tts")
                        _event(socket, "input_audio_buffer.cleared")
                        output("nexus.input.ack")
                        current = client.get(f"/v1/nexus/realtime/sessions/{session['id']}")
                        assert current.status_code == 200 and current.json()["status"] == "active"
                        finish_asr.set()
                        assert (
                            _event(socket, "conversation.item.input_audio_transcription.completed")[
                                "transcript"
                            ]
                            == _FINAL
                        )
                        if settle:
                            _command(socket, "nexus.session.close", "close-duplex", mode="drain")
                            with speech_pool(cleanup_dsn.get_secret_value(), schema=schema) as pool:
                                cleanup = RealtimeSessionCleanup(
                                    PostgresRealtimeSessions(
                                        pool, PostgresRealtimeSessionPolicy().resolve
                                    ),
                                    PostgresLeaseTransactions(pool),
                                    deployment_id=duplex.setup.deployment_id,
                                )
                                if shared:

                                    def both_settled() -> bool:
                                        cleanup.run_once(limit=10)
                                        response = client.get(
                                            f"/v1/nexus/realtime/sessions/{session['id']}"
                                        )
                                        return bool(response.json().get("status") == "closed")

                                    _wait_for(both_settled, "Both original leases must settle")
                                else:
                                    _wait_for(
                                        lambda: (
                                            cleanup.run_once(limit=1)
                                            == (CleanupSweep(session["id"], "settled"),)
                                        ),
                                        "Both realtime lanes must settle their original leases",
                                    )
                            terminals = [output("nexus.operation.done") for _ in range(2)]
                            assert {event["operation_id"] for event in terminals} == {
                                asr_id,
                                tts_id,
                            }
                            for event in terminals:
                                assert (event["status"], event["cleanup_state"]) == (
                                    "succeeded",
                                    "complete",
                                )
                                returned = client.get(
                                    f"/v1/nexus/operations/{event['operation_id']}"
                                )
                                assert returned.status_code == 200
                                assert returned.json()["status"] == "succeeded"
                            closed = output("nexus.session.closed")
                            assert closed["status"] == "closed"
                            assert {row["operation_id"] for row in closed["operations"]} == {
                                asr_id,
                                tts_id,
                            }
                            _assert_duplex_budget(
                                db, {"asr-realtime", "tts-realtime"}, shared=shared
                            )
                            if split:
                                stopped = db.admin.execute(
                                    "SELECT submit_intent_id, "
                                    "execution_stopped, resources_released "
                                    "FROM execution_stop_evidence"
                                ).fetchall()
                                assert {
                                    row["submit_intent_id"] for row in stopped
                                } == original_submits
                                assert all(
                                    (row["execution_stopped"], row["resources_released"]) == (1, 1)
                                    for row in stopped
                                )
                                assert _host_budgets(db) == initial_budgets
                                assert (
                                    gateway_calls
                                    == [
                                        [
                                            ("POST", "/internal/v1/executions/realtime/prepare"),
                                            (
                                                "websocket",
                                                "/internal/v1/executions/realtime/stream",
                                            ),
                                        ]
                                    ]
                                    * 2
                                )
                return None

            try:
                cancelled = await asyncio.to_thread(run_client)
            finally:
                finish_tts.set()
                finish_asr.set()
            if flow == "abort":
                assert not asr_calls and not tts_calls
            if native_retirement:
                [request] = tts_calls
                original_connection = (
                    "JOIN speech_realtime_session_connections AS c "
                    "ON (c.operation_id, c.attempt_id) = (l.operation_id, l.attempt_id) "
                    "JOIN speech_realtime_session_closures AS x USING (deployment_id, session_id) "
                    "WHERE x.close_mode = 'abort' AND u.request_id = %s"
                    if shared
                    else "JOIN speech_realtime_tts_cancellations AS c ON c.lease_id = l.lease_id "
                    "WHERE u.request_id = %s"
                )
                [proof] = db.admin.execute(
                    "SELECT c.connection_id, c.stream_epoch AS original_epoch, u.stream_id, "
                    "u.stream_epoch, u.recorded_at_us, r.observed_at_us AS retired_at_us, "
                    "e.observed_at_us AS stopped_at_us, e.execution_stopped, e.resources_released, "
                    "s.sample_rate_hz, s.generated_pcm_samples, l.budget_released_at_us, "
                    "l.instance_id, l.instance_generation, i.instance_state "
                    "FROM gateway_realtime_tts_units AS u "
                    "JOIN gateway_realtime_tts_unit_retirements AS r USING (submit_intent_id, "
                    "text_seq) "
                    "JOIN submit_intents AS s ON s.submit_intent_id = u.submit_intent_id "
                    "JOIN execution_stop_evidence AS e ON e.submit_intent_id = s.submit_intent_id "
                    "JOIN admission_leases AS l ON l.lease_id = s.lease_id "
                    "JOIN engine_instances AS i ON (i.instance_id, i.instance_generation) "
                    "= (l.instance_id, l.instance_generation) " + original_connection,
                    (request.request_id,),
                ).fetchall()
                assert (proof["stream_id"], proof["stream_epoch"]) == (
                    proof["connection_id"],
                    proof["original_epoch"],
                )
                assert (
                    proof["recorded_at_us"]
                    <= proof["retired_at_us"]
                    == proof["stopped_at_us"]
                    <= proof["budget_released_at_us"]
                )
                assert (proof["execution_stopped"], proof["resources_released"]) == (1, 1)
                assert (
                    proof["instance_id"],
                    proof["instance_generation"],
                    proof["instance_state"],
                ) == (
                    tts_target["instance_id"],
                    tts_target["instance_generation"],
                    "ready",
                )
                assert (proof["sample_rate_hz"], proof["generated_pcm_samples"]) == (
                    24000,
                    len(_CHUNK) // 2,
                )
                assert (
                    db.admin.execute("SELECT 1 FROM gateway_realtime_tts_unit_terminals").fetchone()
                    is None
                )
            if browser or flow in ("split", "split-abort"):
                assert len(asr_calls) == len(tts_calls) == 1
            if flow == "missing-route":
                for table in ("admission_attempts", "admission_leases", "submit_intents"):
                    assert db.admin.execute(f"SELECT 1 FROM {table}").fetchone() is None
                assert _host_budgets(db) == initial_budgets
                return
            if cancelled is not None:

                def replay_after_restart() -> None:
                    operation_id, original = cancelled
                    with _public_client(settings, gateway, tls) as client:
                        response = _cancel_http(client, operation_id, _CANCEL_KEY)
                        assert _accepted_cancellation(response, operation_id) == original
                        operation = client.get(f"/v1/nexus/operations/{operation_id}")
                        assert operation.status_code == 200, operation.text
                        assert (operation.json()["status"], operation.json()["cleanup_state"]) == (
                            "cancelled",
                            "complete",
                        )
                        if flow != "http-cancel":
                            return
                        # The first operation is terminal, so a second connection
                        # can obtain its own attempt on the same workspace quota.
                        created = client.post(
                            "/v1/nexus/realtime/sessions", json=duplex.intent.request
                        )
                        assert created.status_code == 201, created.text
                        second = created.json()
                        origin = str(client.base_url).rstrip("/")
                        with connect(
                            origin.replace("https://", "wss://", 1) + second["connection_url"],
                            ssl=tls.client_context(),
                            origin=Origin(origin),
                            proxy=None,
                        ) as socket:
                            _event(socket, "session.created")
                            _event(socket, "nexus.session.ready")
                            _command(
                                socket,
                                "nexus.tts.start",
                                "start-second-tts",
                                utterance_id="second-utterance",
                            )
                            other_id = _event(socket, "nexus.tts.started")["operation_id"]
                            assert other_id != operation_id
                            conflict = _cancel_http(client, other_id, _CANCEL_KEY)
                            assert conflict.status_code == 409, conflict.text
                            assert conflict.json()["error"]["code"] == "idempotency_conflict"
                            assert (
                                client.get(f"/v1/nexus/operations/{other_id}").json()["status"]
                                == "accepted"
                            )
                            assert (
                                _accepted_cancellation(
                                    _cancel_http(client, operation_id, _CANCEL_KEY), operation_id
                                )
                                == original
                            )
                        with speech_pool(cleanup_dsn.get_secret_value(), schema=schema) as pool:
                            cleanup = RealtimeSessionCleanup(
                                PostgresRealtimeSessions(
                                    pool, PostgresRealtimeSessionPolicy().resolve
                                ),
                                PostgresLeaseTransactions(pool),
                                deployment_id=duplex.setup.deployment_id,
                            )
                            _wait_for(
                                lambda: (
                                    cleanup.run_once(limit=1)
                                    == (CleanupSweep(second["id"], "settled"),)
                                ),
                                "Backend did not settle the second disconnected session",
                            )

                _assert_duplex_budget(db, {"asr-realtime", "tts-realtime"}, shared=shared)
                await asyncio.to_thread(replay_after_restart)
                assert len(asr_calls) == 1
                assert len(tts_calls) == int(_CANCELLATION_STOPS[flow] is not None)
                return

    closing = db.admin.execute(
        "SELECT close_source FROM speech_realtime_session_closures"
    ).fetchone()
    assert closing == {"close_source": "cancel" if flow == "abort" or settle else "disconnect"}
    assert db.admin.execute(
        "SELECT count(*) AS count FROM execution_stop_evidence AS e "
        "JOIN submit_intents AS s ON s.submit_intent_id=e.submit_intent_id "
        "JOIN admission_leases AS l ON l.lease_id=s.lease_id WHERE l.pool_id='tts-realtime'"
    ).fetchone() == {"count": int(settle)}
    release = db.admin.execute(
        "SELECT budget_released_at_us FROM admission_leases WHERE pool_id='tts-realtime'"
    ).fetchone()
    assert release is not None
    assert (release["budget_released_at_us"] is not None) == (flow == "abort" or settle)
    expected_quota = "released" if flow == "abort" or settle else "held"
    assert db.admin.execute("SELECT quota_state FROM admission_attempts").fetchone() == {
        "quota_state": expected_quota
    }

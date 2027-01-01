"""OpenAI Python SDK transcription over production realtime ingress and PostgreSQL."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Callable
from pathlib import Path
from typing import cast

import httpx2
import pytest
from fastapi import FastAPI
from openai import AsyncOpenAI
from openai.types.realtime import (
    ConversationItemInputAudioTranscriptionCompletedEvent,
    InputAudioBufferCommittedEvent,
    RealtimeErrorEvent,
    SessionCreatedEvent,
    SessionUpdatedEvent,
)
from openai.types.realtime.realtime_transcription_session_create_request_param import (
    RealtimeTranscriptionSessionCreateRequestParam,
)
from openai.types.websocket_connection_options import WebSocketConnectionOptions
from speechnexus_contracts import parse as parse_public
from speechnexus_contracts.realtime import parse as parse_session
from tests.integration import test_realtime_public_stream_pg as public
from tests.integration import test_realtime_sessions_http_pg as catalogue
from tests.integration.test_realtime_public_stream_pg import (
    admission_database as admission_database,
)
from tests.integration.test_realtime_public_stream_pg import closure_ports as closure_ports
from tests.integration.test_realtime_public_stream_pg import database as database
from tests.integration.test_realtime_public_stream_pg import public_settings as public_settings
from tests.integration.test_realtime_public_stream_pg import (
    realtime_gateway_app_factory as realtime_gateway_app_factory,
)
from tests.integration.test_realtime_session_admission_pg import (
    _WORKSPACE,
    AdmissionDatabase,
    ClosurePorts,
)
from tests.support.runtime_controller_tls import tls_files
from websockets.exceptions import InvalidStatus

from speechnexus_backend.runtimes.settings import Settings
from speechnexus_backend.speech.application.realtime_public_stream import RealtimePublicStream
from speechnexus_backend.speech.domain.realtime_sessions import (
    CancelMode,
    RealtimeSession,
    SessionOutcomeUnknownError,
)
from speechnexus_gateway.application.realtime_asr_processing import RealtimeAsrProcessorFactory
from speechnexus_gateway.domain.submission import ExecutionState

pytestmark = pytest.mark.integration

_MODEL = "sdk-synthetic-transcription"


@pytest.mark.parametrize("lose_drain_reply", [False, True], ids=["drain", "lost-drain-reply"])
async def test_openai_sdk_transcribes_and_drains_original_session(
    admission_database: AdmissionDatabase,
    public_settings: Settings,
    closure_ports: ClosurePorts,
    realtime_gateway_app_factory: Callable[[RealtimeAsrProcessorFactory | None], FastAPI],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    lose_drain_reply: bool,
) -> None:
    db = admission_database
    close_attempts: list[tuple[str, CancelMode]] = []
    close = RealtimePublicStream.close

    async def lose_first_reply(
        stream: RealtimePublicStream, session_id: str, mode: CancelMode
    ) -> RealtimeSession:
        close_attempts.append((session_id, mode))
        result = await close(stream, session_id, mode)
        if len(close_attempts) == 1:
            assert result.close_mode == "drain"
            raise SessionOutcomeUnknownError
        return result

    if lose_drain_reply:
        monkeypatch.setattr(RealtimePublicStream, "close", lose_first_reply)

    tls = tls_files(tmp_path / "sdk-asr-pki")
    settings = public_settings.model_copy(
        update={
            "realtime_asr_sdk_defaults": {
                "model": _MODEL,
                "profile": catalogue._PROFILE,
                "binding": catalogue._BINDING,
            }
        }
    )
    # The SDK forwards these transport options to websockets unchanged.
    websocket = cast(
        WebSocketConnectionOptions,
        {"ssl": tls.client_context(), "proxy": None, "open_timeout": 10},
    )
    with (
        public._scripted_native(db, tmp_path) as (endpoint, finish, native_requests),
        public._public_client(
            settings,
            public._native_gateway(realtime_gateway_app_factory, endpoint, monkeypatch),
            tls,
        ) as http,
    ):
        async with AsyncOpenAI(
            api_key="synthetic-realtime-sdk-key",
            base_url=f"{http.base_url}/v1/",
            http_client=httpx2.AsyncClient(verify=tls.client_context(), trust_env=False),
        ) as sdk:
            async with sdk.realtime.connect(
                model=_MODEL, websocket_connection_options=websocket
            ) as connection:
                async with asyncio.timeout(10):
                    created = await connection.recv()
                    assert isinstance(created, SessionCreatedEvent), created
                    assert created.session.type == "transcription"
                    session_fields = created.session.model_extra or {}
                    session_id = session_fields["id"]
                    assert isinstance(session_id, str) and session_id
                    assert "nexus" not in session_fields
                    assert created.session.audio is not None
                    assert created.session.audio.input is not None
                    assert created.session.audio.input.transcription is not None
                    assert created.session.audio.input.transcription.model == _MODEL

                    await connection.session.update(
                        event_id="sdk-reject-vad",
                        session={
                            "type": "transcription",
                            "audio": {"input": {"turn_detection": {"type": "server_vad"}}},
                        },
                    )
                    denied = await connection.recv()
                    assert isinstance(denied, RealtimeErrorEvent), denied
                    assert denied.error.code == "unsupported_parameter"
                    assert db.rows("gateway_realtime_asr_segments") == []

                    configuration: RealtimeTranscriptionSessionCreateRequestParam = {
                        "type": "transcription",
                        "audio": {
                            "input": {
                                "format": {"type": "audio/pcm", "rate": 24000},
                                "transcription": {"model": _MODEL, "language": "en"},
                                "turn_detection": None,
                            }
                        },
                    }
                    await connection.session.update(session=configuration, event_id="sdk-update")
                    updated = await connection.recv()
                    assert isinstance(updated, SessionUpdatedEvent), updated
                    assert (
                        updated.session.model_dump(exclude_unset=True)["audio"]
                        == (configuration["audio"])
                    )
                    assert (updated.session.model_extra or {})["id"] == session_id
                    assert "nexus" not in (updated.session.model_extra or {})

                    audio = base64.b64encode(public._REVIEWED).decode("ascii")
                    await connection.input_audio_buffer.append(audio=audio, event_id="sdk-append")
                    finish.set()
                    await connection.input_audio_buffer.commit(event_id="sdk-commit")
                    committed = await connection.recv()
                    assert isinstance(committed, InputAudioBufferCommittedEvent), committed
                    completed = await connection.recv()
                    assert isinstance(
                        completed, ConversationItemInputAudioTranscriptionCompletedEvent
                    ), completed
                    assert completed.item_id == committed.item_id
                    assert completed.content_index == 0
                    assert completed.transcript == public._FINAL
                    assert completed.usage.type == "duration"
                    assert completed.usage.seconds == pytest.approx(0.1)
                    assert db.rows("execution_stop_evidence") == []
                    with pytest.raises(TimeoutError):
                        async with asyncio.timeout(0.2):
                            await connection.recv()

            [pin] = db.rows("speech_realtime_session_connections")
            [submit] = db.rows("submit_intents")
            [dispatch] = db.rows("gateway_realtime_asr_segments")
            [terminal] = db.rows("gateway_realtime_asr_segment_terminals")
            assert native_requests == [dispatch["native_request_id"]]
            assert (
                (dispatch["submit_intent_id"], dispatch["segment_seq"])
                == (
                    terminal["submit_intent_id"],
                    terminal["segment_seq"],
                )
                == (submit["submit_intent_id"], 0)
            )
            public._release_closed_session(
                db,
                closure_ports,
                session_id=session_id,
                submit_intent_id=submit["submit_intent_id"],
                expected=ExecutionState.SUCCEEDED,
            )
            [lease] = db.rows("admission_leases")
            assert lease["budget_released_at_us"] is not None
            [session] = db.rows("speech_realtime_sessions")
            assert (session["session_id"], session["workspace_id"]) == (session_id, _WORKSPACE)
            [closure] = db.rows("speech_realtime_session_closures")
            assert (closure["session_id"], closure["close_mode"]) == (session_id, "drain")
            assert closure["settled_at"] is not None
            if lose_drain_reply:
                assert 1 <= len(close_attempts) <= 2
                assert set(close_attempts) == {(session_id, "drain")}

            response = http.get(f"{catalogue._PATH}/{session_id}")
            assert response.status_code == 200, response.text
            closed = parse_session("RealtimeSession", response.json())
            assert closed["status"] == "closed" and closed["cleanup_state"] == "complete"
            effective = closed["effective_configuration"]
            assert effective["models"] == {"asr": catalogue._BINDING}
            assert effective["profile"] == catalogue._PROFILE
            [reference] = closed["terminal_operations"]
            assert (reference["operation_id"], reference["status"]) == (
                pin["operation_id"],
                "succeeded",
            )
            response = http.get(f"/v1/nexus/operations/{pin['operation_id']}")
            assert response.status_code == 200, response.text
            operation = parse_public("Operation", response.json())
            assert (
                operation["session_id"] == session_id and operation["cleanup_state"] == "complete"
            )
            assert operation["status"] == "succeeded"
            receipt = operation["receipt"]
            assert receipt is not None and receipt["receipt_id"] == reference["receipt_id"]

            for model, extra_query, status, code in (
                ("unknown-transcription-model", {}, 404, "model_not_found"),
                (_MODEL, {"session_id": session_id}, 400, "invalid_realtime_request"),
            ):
                with pytest.raises(InvalidStatus) as refused:
                    async with sdk.realtime.connect(
                        model=model,
                        extra_query=extra_query,
                        websocket_connection_options=websocket,
                    ):
                        pytest.fail("The realtime upgrade was not rejected")
                assert refused.value.response.status_code == status
                assert json.loads(refused.value.response.body)["error"]["code"] == code
            assert len(db.rows("speech_realtime_sessions")) == 1
            assert len(db.rows("speech_realtime_session_connections")) == 1
            assert len(db.rows("submit_intents")) == 1

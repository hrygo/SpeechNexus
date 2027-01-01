"""Real PostgreSQL factory and HTTP with a synthetic gateway and result object."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import socket
import time
import uuid
import wave
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import httpx2
import openai
import pytest
import rfc8785
import uvicorn
from psycopg.conninfo import make_conninfo
from pydantic import SecretStr
from speechnexus_contracts.execution_canonical import effective_execution_request
from tests.fake.runtime_intents import PLAN
from tests.integration.test_coordination_foundation import foundation as foundation
from tests.integration.test_production_admission import AdmissionDatabase
from tests.integration.test_production_admission import admission_database as admission_database
from tests.integration.test_production_runtime_intents import runtime_database as runtime_database
from tests.integration.test_transcription_disable_barrier_pg import _seed
from tests.integration.test_tts_durable_pg import database as database
from tests.unit.backend.test_health import _settings
from tests.unit.backend.test_transcription_recipe import _document

from speechnexus_backend.composition import app as backend_app
from speechnexus_backend.composition import speech_runtime, transcription_runtime
from speechnexus_backend.speech.infrastructure.gateway_execution_client import (
    GatewayExecutionClient,
    GatewayRejectedError,
)
from speechnexus_backend.speech.infrastructure.qualified_speech_facts_postgres import (
    speech_synthesis_reader_grants,
)
from speechnexus_backend.speech.infrastructure.transcription_submit import command_digest

pytestmark = pytest.mark.integration


@asynccontextmanager
async def factory_client(app: Any, transport: str) -> AsyncIterator[Any]:
    if transport == "asgi":
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver"
            ) as client,
        ):
            yield client
        return

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.bind(("127.0.0.1", 0))
        listener.listen(128)
        port = listener.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(app, log_level="error", lifespan="on", timeout_graceful_shutdown=1)
        )
        existing_tasks = asyncio.all_tasks()
        server_task = asyncio.create_task(server.serve(sockets=[listener]))
    except BaseException:
        listener.close()
        raise
    try:
        deadline = time.monotonic() + 10
        while not server.started:
            if server_task.done() or time.monotonic() >= deadline:
                raise RuntimeError("loopback server did not start")
            await asyncio.sleep(0.01)

        class SdkClient:
            async def post(self, path: str, *, json: dict[str, Any]) -> httpx.Response:
                assert path == "/v1/audio/speech"

                def request() -> httpx.Response:
                    body = dict(json)
                    nexus = dict(body.pop("nexus"))
                    body.setdefault("speed", 1.0)
                    nexus.setdefault("voice_revision", "1")
                    nexus.setdefault("client_reference", "sdk-tts-" + uuid.uuid4().hex)
                    nexus.setdefault("overrides", {}).setdefault("tts", {}).setdefault(
                        "language", "en"
                    )
                    try:
                        with (
                            openai.OpenAI(
                                api_key="synthetic",
                                base_url=f"http://127.0.0.1:{port}/v1",
                                http_client=httpx2.Client(trust_env=False, follow_redirects=False),
                                max_retries=0,
                                timeout=10,
                            ) as client,
                            client.audio.speech.with_streaming_response.create(
                                **body,
                                extra_body={"nexus": nexus},
                                extra_headers={"X-Request-ID": "sdk-tts-" + uuid.uuid4().hex},
                            ) as response,
                        ):
                            return httpx.Response(
                                response.status_code,
                                headers=dict(response.headers),
                                content=response.read(),
                            )
                    except openai.APIStatusError as error:
                        return httpx.Response(
                            error.status_code,
                            headers=dict(error.response.headers),
                            content=error.response.read(),
                        )

                return await asyncio.to_thread(request)

        yield SdkClient()
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(asyncio.shield(server_task), timeout=5)
        except TimeoutError:
            server_task.cancel()
            await asyncio.gather(server_task, return_exceptions=True)
        finally:
            try:
                for owned_server in getattr(server, "servers", ()):
                    owned_server.close()
                    owned_server.abort_clients()
                    await owned_server.wait_closed()
            finally:
                listener.close()
                added = asyncio.all_tasks() - existing_tasks - {asyncio.current_task()}
                for task in added:
                    task.cancel()
                if added:
                    await asyncio.gather(*added, return_exceptions=True)


@pytest.mark.asyncio
async def test_loopback_startup_failure_reclaims_socket_and_background_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FailedServer:
        started = False
        should_exit = False
        listener: socket.socket | None = None
        background: asyncio.Task[None] | None = None
        port = 0

        async def serve(self, *, sockets: list[socket.socket]) -> None:
            self.listener = sockets[0]
            self.port = self.listener.getsockname()[1]
            self.background = asyncio.create_task(asyncio.sleep(60))
            raise RuntimeError("synthetic startup failure")

    failed = FailedServer()
    monkeypatch.setattr(uvicorn, "Server", lambda _: failed)
    with pytest.raises(RuntimeError, match="synthetic startup failure"):
        async with factory_client(None, "sdk"):
            pytest.fail("a failed server must not accept requests")
    assert failed.should_exit
    assert failed.listener is not None and failed.listener.fileno() == -1
    assert failed.background is not None and failed.background.cancelled()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", failed.port))


def _recipe(path: Path, expiry_us: int, *, voice_revision: int | None = None) -> None:
    data = _document()
    data.pop("asr")
    data.pop("binding_publication_id")
    data.update(
        protocol="tts_admission_v1",
        model_id="asr-quality",
        binding_revision_id="binding-test",
        manifest_id="manifest-test",
        policy_revision_id="policy-test",
        service_class="realtime",
        admission_expires_at_us=expiry_us,
        stage={
            "stage_id": "stage-main",
            "instance_id": "instance-new",
            "minimum_slots": 1,
            "reserved_slots": 1,
        },
        runtime_plan=asdict(PLAN),
    )
    if voice_revision is not None:
        data["voice_revision_pin"] = {"voice_id": "voice-vivian", "revision": voice_revision}
    data["recipe_digest"] = (
        "sha256:"
        + hashlib.sha256(
            rfc8785.dumps({k: v for k, v in data.items() if k != "recipe_digest"})
        ).hexdigest()
    )
    path.write_text(json.dumps(data))
    path.chmod(0o600)


def _voice(admission: AdmissionDatabase, *, audio_format: str = "pcm") -> None:
    db = admission.runtime.foundation.database
    _seed(admission)
    expiry = datetime.now(UTC).replace(microsecond=0) + timedelta(hours=1)
    digest = "sha256:" + "1" * 64
    caps = {
        "languages": ["en", "fr"],
        "audio_formats": [audio_format],
        "sample_rates_hz": [24000],
        "modes": ["complete"],
        "max_input_codepoints": 400,
    }
    document = {
        "resource_type": "voice_revision",
        "voice_id": "voice-vivian",
        "revision": "1",
        "object": "nexus.voice_revision",
        "display_name": "Vivian",
        "capabilities": {
            "languages": ["en"],
            "audio_formats": [audio_format],
            "sample_rates_hz": [24000],
            "modes": ["complete"],
            "max_input_codepoints": 400,
        },
        "validation": {
            "validation_id": "report-1",
            "status": "passed",
            "checked_at": "2026-01-01T00:00:00Z",
        },
        "published_at": "2026-01-01T00:00:00Z",
        "retired_at": None,
        "disabled_reason": None,
        "source": {
            "type": "builtin",
            "draft_id": None,
            "draft_revision": None,
            "source_asset_digest": None,
        },
        "status": "published",
        "model_binding": {"id": "asr-quality", "revision": "1"},
    }
    facts = {
        "source_approval_id": "source-1",
        "source_revision": "source-rev",
        "source_digest": digest,
        "qualification_report_id": "report-1",
        "qualification_report_digest": digest,
        "capacity_manifest_id": "manifest-test",
        "capacity_manifest_digest": digest,
        "probe_evidence_digest": digest,
        "verifier_id": "builtin-customvoice-v1",
        "verifier_version": "1",
        "required_checks": [
            "source_approved",
            "artifact_integrity",
            "engine_identity",
            "voice_speaker_binding",
            "wav_complete",
            "output_bounds",
            "native_terminal",
            "stop_release",
        ],
        "model_id": "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice",
        "model_revision": "rev-1",
        "model_artifact_digest": digest,
        "image_digest": digest,
        "generation": "1",
        "instance_id": "instance-new",
        "host_node_id": "host-test",
        "gateway_id": "gateway-test",
        "gateway_policy_revision_id": "policy-test",
        "gateway_policy_digest": digest,
        "binding_id": "asr-quality",
        "binding_revision": "1",
        "binding_revision_id": "binding-test",
        "native_speaker_id": "Vivian",
        "checked_at_us": 1_767_225_600_000_000,
        "expires_at_us": int(expiry.timestamp()) * 1_000_000,
        "public_document": document,
        "qualified_capabilities": caps,
    }
    db.query(
        "INSERT INTO speech_workspaces (workspace_id,display_name,workspace_state,created_at_us) "
        "VALUES ('workspace-test','Synthetic','active',1)"
    )
    definition = {
        "tasks": ["tts_file"],
        "parameter_domains": {
            "tts": {
                "languages": ["en", "fr"],
                "audio_formats": [audio_format],
                "sample_rates_hz": [24000],
                "text_commit_modes": ["explicit"],
                "audio_delivery_modes": ["complete"],
                "max_input_codepoints": 400,
            }
        },
    }
    db.query(
        "UPDATE speech_binding_revisions SET definition_json=%s WHERE revision_id='binding-test'",
        (json.dumps(definition),),
    )
    db.query(
        "INSERT INTO speech_builtin_voice_source_approvals (source_approval_id,voice_id,"
        "source_revision,source_digest,native_speaker_id,expires_at) "
        "VALUES ('source-1','voice-vivian','source-rev',%s,'Vivian',%s)",
        (digest, expiry),
    )
    db.query(
        "INSERT INTO speech_builtin_voice_probe_authorizations "
        "(authorization_id,source_approval_id,voice_id,intent) "
        "VALUES ('probe-auth-1','source-1','voice-vivian','{}'::jsonb)"
    )
    db.query(
        "INSERT INTO speech_builtin_voice_approvals (approval_id,voice_id,revision,revision_id,"
        "binding_revision_id,source_approval_id,facts,expires_at,probe_authorization_id,"
        "result_intent) "
        "VALUES ('approval-1','voice-vivian','1','voice-rev-1',"
        "'binding-test','source-1',%s::jsonb,%s,'probe-auth-1','{}'::jsonb)",
        (json.dumps(facts), expiry),
    )
    db.query("INSERT INTO speech_publications VALUES ('voice','voice-vivian','1','voice-rev-1',1)")
    db.query(
        "INSERT INTO speech_publication_heads VALUES ('voice','voice-vivian','1','voice-rev-1',1)"
    )
    db.query(
        "INSERT INTO speech_builtin_voice_qualifications VALUES "
        "('voice-vivian','1','voice-rev-1','binding-test','approval-1',%s::jsonb,'Vivian')",
        (json.dumps(document),),
    )
    # The fixture stands in for `publish_builtin_voice`, which records the source in
    # the same transaction. Admission requires that evidence, so a fixture that skips
    # it would describe a publication the ledger cannot vouch for.
    db.query(
        "INSERT INTO speech_builtin_voice_qualification_provenance "
        "(voice_id,revision,source_kind,evidence_kind,attestation_id,probe_authorization_id) "
        "VALUES ('voice-vivian','1','controller_observed','probe_authorization',NULL,"
        "'probe-auth-1')"
    )
    for grant in speech_synthesis_reader_grants(
        db.schema, admission.runtime.foundation.speech_role
    ):
        db.query(grant)


def test_synchronous_tts_pins_survive_catalogue_advance_and_respect_revocation(
    admission_database: AdmissionDatabase, tmp_path: Path
) -> None:
    from speechnexus_backend.speech.infrastructure.qualified_speech_facts_postgres import (
        QualifiedPostgresSpeechFacts,
    )
    from speechnexus_backend.speech.infrastructure.tts_recipe import load_tts_recipe

    _voice(admission_database)
    db = admission_database.runtime.foundation.database
    pool = admission_database.runtime.pool
    assert pool is not None
    expiry = admission_database.runtime.now() + 60_000_000
    pinned_path = tmp_path / "pinned-tts.json"
    unpinned_path = tmp_path / "unpinned-tts.json"
    _recipe(pinned_path, expiry, voice_revision=1)
    _recipe(unpinned_path, expiry)
    pinned = QualifiedPostgresSpeechFacts(pool, load_tts_recipe(pinned_path))
    unpinned = QualifiedPostgresSpeechFacts(pool, load_tts_recipe(unpinned_path))

    next_key = "sha256:" + "c" * 64
    db.query(
        "INSERT INTO speech_binding_commands "
        "(key_digest,binding_id,document_version,intent_json,request_digest) "
        "VALUES (%s,'asr-quality',1,'{}',%s)",
        (next_key, next_key),
    )
    db.query(
        "INSERT INTO speech_binding_revisions (binding_id,revision,revision_id,key_digest,"
        "document_version,definition_json,definition_digest,request_digest,created_at_us) "
        "SELECT binding_id,'2','binding-next',%s,document_version,definition_json,"
        "definition_digest,%s,2 FROM speech_binding_revisions "
        "WHERE revision_id='binding-test'",
        (next_key, next_key),
    )
    db.query(
        "INSERT INTO speech_publications VALUES "
        "('binding','asr-quality','2','binding-next',2),('voice','voice-vivian','2','voice-rev-2',2)"
    )
    db.query(
        "UPDATE speech_publication_heads SET revision='2',revision_id='binding-next' "
        "WHERE kind='binding' AND object_id='asr-quality'"
    )
    db.query(
        "UPDATE speech_publication_heads SET revision='2',revision_id='voice-rev-2' "
        "WHERE kind='voice' AND object_id='voice-vivian'"
    )

    assert pinned.has_qualified_voice()
    original_binding = pinned.latest_binding("asr-quality")
    original_voice = pinned.latest_publication("voice", "voice-vivian")
    next_binding = unpinned.latest_binding("asr-quality")
    assert (
        original_binding is not None and original_binding.publication.revision_id == "binding-test"
    )
    assert next_binding is not None and next_binding.publication.revision_id == "binding-next"
    assert original_voice is not None and original_voice.revision_id == "voice-rev-1"
    assert unpinned.latest_publication("voice", "voice-vivian") is None
    assert pinned.publication("voice", "voice-vivian", 2) is None

    db.query(
        "UPDATE speech_builtin_voice_qualification_provenance "
        "SET source_kind='unverified',evidence_kind='absent',probe_authorization_id=NULL "
        "WHERE voice_id='voice-vivian' AND revision='1'"
    )
    assert pinned.latest_publication("voice", "voice-vivian") is None
    assert not pinned.has_qualified_voice()


@pytest.fixture
def settlement_database_url(admission_database: AdmissionDatabase) -> Iterator[str]:
    from speechnexus_backend.speech.infrastructure.settlement_worker_verifier import (
        settlement_worker_grants,
    )

    db = admission_database.runtime.foundation.database
    role = "sn_tts_api_" + uuid.uuid4().hex[:12]
    db.query(f"CREATE ROLE \"{role}\" LOGIN PASSWORD 'synthetic_settlement_test'")
    try:
        for grant in settlement_worker_grants(db.schema, role):
            db.query(grant)
        yield make_conninfo(db.url, user=role, password="synthetic_settlement_test")
    finally:
        db.query(f'DROP OWNED BY "{role}"')
        db.query(f'DROP ROLE "{role}"')


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("deployment_ms", "request_ms"),
    [(10000, 100), (100, 200)],
    ids=["deployment-looser", "request-looser"],
)
@pytest.mark.parametrize("audio_format", ["pcm", "wav"])
@pytest.mark.parametrize(
    ("transport", "shared_slot"),
    [("asgi", False), ("sdk", False), ("asgi", True)],
    ids=["asgi", "sdk", "asgi-shared-slot"],
)
async def test_factory_http_uses_real_postgres_qualification_and_admission(
    admission_database: AdmissionDatabase,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    settlement_database_url: str,
    audio_format: str,
    transport: str,
    shared_slot: bool,
    deployment_ms: int,
    request_ms: int,
) -> None:
    _voice(admission_database, audio_format=audio_format)
    db = admission_database.runtime.foundation.database
    if shared_slot:
        from speechnexus_backend.speech.infrastructure.admission_grants import (
            shared_tts_slot_grants,
        )
        from speechnexus_backend.speech.infrastructure.tts_slot_queue import (
            PostgresTtsSlotQueue,
            TtsSlotTicket,
        )

        for grant in shared_tts_slot_grants(
            db.schema, admission_database.runtime.foundation.speech_role
        ):
            db.query(grant)
        pool = admission_database.runtime.pool
        assert pool is not None
        older = TtsSlotTicket(
            "older-http-request",
            PLAN.binding.pool_id,
            "sha256:" + "7" * 64,
            admission_database.runtime.now() + 60_000_000,
        )
        PostgresTtsSlotQueue(pool).enroll(older)
    path = tmp_path / "tts.json"
    _recipe(path, admission_database.runtime.now() + 60_000_000)
    settings = _settings().model_copy(
        update={
            "database_url": SecretStr(
                make_conninfo(
                    db.url,
                    user=admission_database.runtime.foundation.speech_role,
                    password="synthetic_foundation_test",
                )
            ),
            "database_schema": db.schema,
            "speech_recipe_file": path,
            "speech_default_language": "en",
            "speech_shared_tts_slot_enabled": shared_slot,
            "speech_max_output_audio_ms": deployment_ms,
            "speech_settlement_database_url": SecretStr(settlement_database_url),
            "execution_gateway_base_url": "http://127.0.0.1:9",
            "execution_gateway_component_credential": SecretStr("synthetic-gateway-token"),
            "object_storage_access_key": SecretStr("synthetic"),
            "object_storage_secret_key": SecretStr("synthetic"),
        }
    )
    pcm = b"\0\0" * 2400
    payload = pcm
    if audio_format == "wav":
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as encoder:
            encoder.setnchannels(1)
            encoder.setsampwidth(2)
            encoder.setframerate(24000)
            encoder.writeframes(pcm)
        payload = buffer.getvalue()

    class Gateway:
        request: dict[str, Any] | None = None
        submits = 0

        async def query(self, identity: str) -> Any:
            if self.request is not None:
                return {**self.request, "execution_state": "succeeded"}
            raise GatewayRejectedError(
                "not found",
                request_may_have_run=True,
                status_code=404,
                gateway_code="control_execution_not_found",
            )

        async def query_tts_configuration_evidence(self) -> Any:
            return {
                "gateway_policy_digest": "sha256:" + "1" * 64,
                "native_speaker_id": "Vivian",
                "voice_id": "voice-vivian",
                "voice_revision": "1",
                "voice_revision_id": "voice-rev-1",
                "policy_revision_id": "policy-test",
                "binding_revision_id": "binding-test",
                "node_id": "host-test",
                "gateway_id": "gateway-test",
                "instance_id": "instance-new",
                "instance_generation": 1,
            }

        async def submit(self, request: Any) -> Any:
            self.submits += 1
            self.request = dict(request)
            return {**request, "execution_state": "succeeded"}

        async def audio_staging_result(self, identity: str) -> Any:
            assert self.request is not None
            digest = command_digest(effective_execution_request(self.request))
            return {
                "submit_intent_id": identity,
                "request_digest": digest,
                "staging_result": {
                    "request_digest": digest,
                    "reference": {"workspace_id": "workspace-test", "byte_length": len(payload)},
                    "storage_version": "synthetic-version",
                    "media_type": "audio/wav" if audio_format == "wav" else "audio/pcm",
                    "audio": {
                        "sample_rate_hz": 24000,
                        "channels": 1,
                        "duration_ms": 100,
                        "source_pcm_samples": 2400,
                    },
                },
            }

        async def aclose(self) -> None:
            pass

    class Results:
        def read(self, reference: Any, storage_version: str) -> bytes:
            assert storage_version == "synthetic-version"
            return payload

        def close(self) -> None:
            pass

    class Assets:
        class Service:
            def maintain(self, count: int) -> None:
                pass

        service = Service()
        workspaces = None

        def __init__(self, config: Any) -> None:
            pass

        def open(self) -> None:
            pass

        def close(self) -> None:
            pass

    gateway = Gateway()
    monkeypatch.setattr(backend_app, "AssetRuntime", Assets)
    monkeypatch.setattr(transcription_runtime, "Settings", lambda: settings)
    monkeypatch.setattr(transcription_runtime, "build_transcription", lambda settings: None)
    monkeypatch.setattr(GatewayExecutionClient, "from_settings", lambda settings: gateway)
    monkeypatch.setattr(speech_runtime, "MinioExecutionResultObjects", lambda **kwargs: Results())
    app = transcription_runtime.create_app_from_env()
    assert app.state.speech is not None
    async with factory_client(app, transport) as client:
        payload_body = {
            "model": "asr-quality",
            "voice": "voice-vivian",
            "input": "Hello, this is a short voice qualification test.",
            "response_format": audio_format,
            "speed": 1.0,
            "nexus": {
                "workspace_id": "workspace-test",
                "voice_revision": "1",
                "client_reference": "sdk-tts-" + uuid.uuid4().hex,
                "max_output_audio_ms": request_ms,
                "overrides": {"tts": {"language": "en"}},
            },
        }
        if shared_slot:
            from speechnexus_backend.speech.infrastructure.postgres_pool import speech_pool
            from speechnexus_backend.speech.infrastructure.tts_settlement_postgres import (
                PostgresTtsSettlementStore,
            )

            async with asyncio.TaskGroup() as requests:
                pending = requests.create_task(client.post("/v1/audio/speech", json=payload_body))
                async with asyncio.timeout(5):
                    while db.query("SELECT count(*) AS n FROM tts_slot_waiters")[0]["n"] != 2:
                        assert not pending.done()
                        await asyncio.sleep(0.02)
                    assert not pending.done() and gateway.submits == 0
                    assert db.query("SELECT count(*) AS n FROM speech_tts_settlement")[0]["n"] == 0
                    with speech_pool(settlement_database_url, schema=db.schema) as cancellation_db:
                        PostgresTtsSettlementStore(cancellation_db).request_cancellation(
                            older.operation_id, "client_cancelled"
                        )
                    response = await pending
        else:
            response = await client.post("/v1/audio/speech", json=payload_body)
        from speechnexus_backend.speech.domain.admission import AdmissionRejectedError
        from speechnexus_backend.speech.infrastructure.builtin_voice_qualification import (
            require_builtin_voice,
        )

        with db.admin.cursor() as cursor, pytest.raises(AdmissionRejectedError):
            require_builtin_voice(
                cursor,
                voice_id="voice-vivian",
                revision=1,
                revision_id="voice-rev-1",
                binding_revision_id="binding-test",
                instance_id="instance-new",
                instance_generation=1,
                host_node_id="host-test",
                gateway_id="gateway-test",
                policy_revision_id="policy-test",
                gateway_policy_digest="sha256:" + "f" * 64,
                native_speaker_id="Vivian",
            )
        db.query(
            "INSERT INTO speech_publications VALUES ('voice','voice-vivian','2','voice-rev-2',2)"
        )
        db.query(
            "UPDATE speech_publication_heads SET revision='2',revision_id='voice-rev-2' "
            "WHERE kind='voice' AND object_id='voice-vivian'"
        )
        reader = app.state.speech._facts
        assert reader.latest_publication("voice", "voice-vivian") is None
        assert reader.publication("voice", "voice-vivian", 1).revision_id == "voice-rev-1"
        db.query(
            "UPDATE speech_publication_heads SET revision='1',revision_id='voice-rev-1' "
            "WHERE kind='voice' AND object_id='voice-vivian'"
        )
        forbidden = await client.post(
            "/v1/audio/speech",
            json={
                "model": "asr-quality",
                "voice": "voice-vivian",
                "input": "synthetic two",
                "response_format": audio_format,
                "nexus": {
                    "workspace_id": "workspace-test",
                    "overrides": {"tts": {"language": "fr"}},
                },
            },
        )
        assert forbidden.status_code == 503
        assert forbidden.json()["error"]["code"] == "backend_unavailable"
        assert db.query("SELECT count(*) AS n FROM admission_operations")[0]["n"] == 1
        # A published qualification whose source has no evidence is refused on the
        # same 404 branch as a revoked one, so the *log* has to carry the difference:
        # an operator cannot tell "revoked" from "no evidence" from the wire answer.
        db.query(
            "UPDATE speech_builtin_voice_qualification_provenance "
            "SET source_kind='unverified',evidence_kind='absent',probe_authorization_id=NULL "
            "WHERE voice_id='voice-vivian' AND revision='1'"
        )
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            unbacked = await client.post(
                "/v1/audio/speech",
                json={
                    "model": "asr-quality",
                    "voice": "voice-vivian",
                    "input": "synthetic unbacked",
                    "response_format": audio_format,
                    "nexus": {"workspace_id": "workspace-test"},
                },
            )
        assert unbacked.status_code == 404
        assert unbacked.json()["error"]["code"] == "voice_not_found"
        assert "qualification_source_unverified" in caplog.text, caplog.text
        assert "voice-vivian" in caplog.text
        db.query(
            "UPDATE speech_builtin_voice_qualification_provenance "
            "SET source_kind='controller_observed',evidence_kind='probe_authorization',"
            "probe_authorization_id='probe-auth-1' "
            "WHERE voice_id='voice-vivian' AND revision='1'"
        )
        # Control: the same request succeeds again once the unevidenced row is gone,
        # so the refusal came from the evidence row and not from the publication.
        assert db.query("SELECT count(*) AS n FROM admission_operations")[0]["n"] == 1
        db.query(
            "INSERT INTO speech_builtin_voice_revocations (approval_id,reason) "
            "VALUES ('approval-1','synthetic revocation')"
        )
        revoked = await client.post(
            "/v1/audio/speech",
            json={
                "model": "asr-quality",
                "voice": "voice-vivian",
                "input": "synthetic three",
                "response_format": audio_format,
                "nexus": {"workspace_id": "workspace-test"},
            },
        )
        assert revoked.status_code == 404
        assert revoked.json()["error"]["code"] == "voice_not_found"

        # Rebuild the supported recovery entry after revocation without a recipe or catalog.
        from speechnexus_backend.ops import recover_tts

        monkeypatch.setattr(recover_tts, "GatewayExecutionClient", lambda **kwargs: gateway)
        monkeypatch.setattr(recover_tts, "MinioExecutionResultObjects", lambda **kwargs: Results())
        recovery_settings = recover_tts.TtsRecoverySettings.model_validate(
            {
                "SPEECHNEXUS_DATABASE_URL": settings.database_url,
                "SPEECHNEXUS_DATABASE_SCHEMA": db.schema,
                "SPEECHNEXUS_EXECUTION_GATEWAY_BASE_URL": "http://127.0.0.1:9",
                "SPEECHNEXUS_EXECUTION_GATEWAY_COMPONENT_CREDENTIAL": "synthetic-gateway-token",
                "SPEECHNEXUS_OBJECT_STORAGE_ENDPOINT": "http://127.0.0.1:9",
                "SPEECHNEXUS_OBJECT_STORAGE_BUCKET": "synthetic-bucket",
                "SPEECHNEXUS_OBJECT_STORAGE_ACCESS_KEY": "synthetic-access",
                "SPEECHNEXUS_OBJECT_STORAGE_SECRET_KEY": "synthetic-secret",
            }
        )
        original_id = db.query(
            "SELECT request_document::jsonb->'plan'->>'request_id' AS id "
            "FROM admission_operations WHERE request_document::jsonb->>'kind'='tts_file'"
        )[0]["id"]
        before = db.query(
            "SELECT held_attempts, quarantined_attempts FROM workspace_quotas "
            "WHERE workspace_id='workspace-test'"
        )
        recovered_audio = recover_tts.recover(recovery_settings, original_id, timeout_seconds=2)
        output = tmp_path / "recovered.pcm"
        summary = recover_tts.write_private_audio(output, recovered_audio)
        assert output.read_bytes() == payload
        assert summary["sha256"] == hashlib.sha256(payload).hexdigest()
        assert summary["bytes"] == len(payload)
        assert (
            db.query(
                "SELECT held_attempts, quarantined_attempts FROM workspace_quotas "
                "WHERE workspace_id='workspace-test'"
            )
            == before
        )
        assert gateway.submits == 1
        assert gateway.request is not None
        assert gateway.request["max_output_audio_ms"] == 100
        original = db.query(
            "SELECT request_document::jsonb AS body FROM admission_operations "
            "WHERE operation_id=%s",
            (gateway.request["operation_id"],),
        )[0]["body"]
        assert original["plan"]["max_audio_ms"] == 100
        assert original["gateway_request"]["max_output_audio_ms"] == 100
        assert (
            original["gateway_request"]["max_output_audio_ms"] == original["plan"]["max_audio_ms"]
        )
        assert original["plan"]["max_source_pcm_bytes"] == 4800
        assert (
            db.query(
                "SELECT count(*) AS n FROM admission_leases WHERE operation_id=%s",
                (gateway.request["operation_id"],),
            )[0]["n"]
            == 1
        )
    assert response.status_code == 200, response.text
    if audio_format == "pcm":
        assert response.content == payload
    else:
        with wave.open(io.BytesIO(response.content), "rb") as audio:
            assert (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) == (
                1,
                2,
                24000,
            )
            assert audio.getnframes() == 2400
            assert audio.readframes(audio.getnframes()) == pcm
            assert audio.readframes(1) == b""
    assert gateway.request is not None
    assert gateway.request["max_output_audio_ms"] == 100
    assert gateway.request["command"]["parameters"]["response_format"] == audio_format
    assert gateway.request["command"]["parameters"]["language"] == "en"
    stored = db.query(
        "SELECT request_document::jsonb AS body FROM admission_operations "
        "WHERE request_document::jsonb->>'kind'='tts_file'"
    )[0]["body"]
    assert stored["gateway_request"]["max_output_audio_ms"] == 100
    assert stored["gateway_request"]["max_output_audio_ms"] == stored["plan"]["max_audio_ms"]
    assert stored["plan"]["max_audio_ms"] == 100
    assert stored["plan"]["gateway_policy_digest"] == "sha256:" + "1" * 64
    assert db.query("SELECT count(*) AS n FROM admission_operations")[0]["n"] == 1
    assert db.query("SELECT count(*) AS n FROM coordination_jobs")[0]["n"] == 1


def test_real_postgres_factory_stays_closed_without_qualification(
    admission_database: AdmissionDatabase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    class FakeSettlement:
        def __init__(self, settings: Any) -> None:
            pass

        def open(self) -> Any:
            return object()

        def close(self) -> None:
            pass

    monkeypatch.setattr(speech_runtime, "TtsSettlementRuntime", FakeSettlement)
    _seed(admission_database)
    db = admission_database.runtime.foundation.database
    for grant in speech_synthesis_reader_grants(
        db.schema, admission_database.runtime.foundation.speech_role
    ):
        db.query(grant)
    path = tmp_path / "tts.json"
    _recipe(path, admission_database.runtime.now() + 60_000_000)
    settings = _settings().model_copy(
        update={
            "database_url": SecretStr(
                make_conninfo(
                    db.url,
                    user=admission_database.runtime.foundation.speech_role,
                    password="synthetic_foundation_test",
                )
            ),
            "database_schema": db.schema,
            "speech_recipe_file": path,
            "speech_default_language": "en",
            "speech_settlement_database_url": SecretStr("postgresql://synthetic@127.0.0.1/test"),
            "execution_gateway_base_url": "http://127.0.0.1:9",
            "execution_gateway_component_credential": SecretStr("synthetic"),
            "object_storage_access_key": SecretStr("synthetic"),
            "object_storage_secret_key": SecretStr("synthetic"),
        }
    )

    def forbid(settings: Any) -> None:
        raise AssertionError("unqualified factory must not build a gateway")

    monkeypatch.setattr(GatewayExecutionClient, "from_settings", forbid)
    assert speech_runtime.build_speech(settings) is None


@pytest.mark.parametrize("blocking_lock", ["pool", "settlement"])
@pytest.mark.parametrize("expired_authority", ["qualification", "source"])
def test_tts_admission_rechecks_expiry_after_final_lock(
    admission_database: AdmissionDatabase,
    tmp_path: Path,
    blocking_lock: str,
    expired_authority: str,
) -> None:
    import time
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace

    from tests.unit.backend.test_tts_durable_intent import plan

    from speechnexus_backend.speech.application.admission import AdmissionService
    from speechnexus_backend.speech.application.speech_synthesis import SpeechUnavailableError
    from speechnexus_backend.speech.infrastructure.admission_postgres import (
        PostgresAdmissionTransactions,
    )
    from speechnexus_backend.speech.infrastructure.builtin_voice_qualification import (
        require_builtin_voice,
    )
    from speechnexus_backend.speech.infrastructure.tts_admission import (
        PostgresOriginalTtsCommands,
        PostgresTtsAdmission,
        PostgresTtsFacts,
        _identities,
    )
    from speechnexus_backend.speech.infrastructure.tts_cancel_barrier import (
        tts_cancel_lock_key,
    )
    from speechnexus_backend.speech.infrastructure.tts_recipe import load_tts_recipe
    from speechnexus_portable_sql.keyed_lock import bucket_for_key

    _voice(admission_database)
    db = admission_database.runtime.foundation.database
    path = tmp_path / "tts-expiry.json"
    _recipe(path, admission_database.runtime.now() + 60_000_000)
    pool = admission_database.runtime.pool
    assert pool is not None
    service = PostgresTtsAdmission(
        PostgresTtsFacts(pool, timeout_seconds=10),
        AdmissionService(
            PostgresAdmissionTransactions(
                pool,
                max_command_bytes=1_048_576,
                timeout_seconds=10,
                require_builtin_voice=require_builtin_voice,
            )
        ),
        PostgresOriginalTtsCommands(pool),
        load_tts_recipe(path),
    )
    selected = replace(
        plan(),
        model_id="asr-quality",
        voice_id="voice-vivian",
        voice_revision=1,
        voice_revision_id="voice-rev-1",
        native_speaker_id="Vivian",
        gateway_policy_digest="sha256:" + "1" * 64,
    )
    if expired_authority == "qualification":
        db.query(
            "UPDATE speech_builtin_voice_approvals SET expires_at=date_trunc('second', "
            "clock_timestamp()) + interval '5 seconds', facts=jsonb_set(facts,'{expires_at_us}', "
            "to_jsonb((extract(epoch from (date_trunc('second', clock_timestamp()) "
            "+ interval '5 seconds')) * 1000000)::bigint)) WHERE approval_id='approval-1'"
        )
        table, key = "speech_builtin_voice_approvals", "approval_id"
        value = "approval-1"
    else:
        db.query(
            "UPDATE speech_builtin_voice_source_approvals SET expires_at="
            "date_trunc('second', clock_timestamp()) + interval '5 seconds' "
            "WHERE source_approval_id='source-1'"
        )
        table, key = "speech_builtin_voice_source_approvals", "source_approval_id"
        value = "source-1"
    before = admission_database.snapshot()
    blocker = db.blocker()
    try:
        if blocking_lock == "pool":
            blocker.execute(
                "SELECT * FROM resource_pools WHERE pool_id=%s FOR UPDATE", (PLAN.binding.pool_id,)
            )
        else:
            # The operation's cancel/admission barrier is the ``coordination_keyed_locks``
            # row both sites take; holding the old advisory lock would no longer make the
            # admission wait, because a row lock and an advisory lock never contend.
            held = _identities(selected.request_id)[0].operation_id
            bucket = bucket_for_key(tts_cancel_lock_key(db.schema, held))
            blocker.execute(
                "INSERT INTO coordination_keyed_locks (bucket_no) VALUES (%s) "
                "ON CONFLICT (bucket_no) DO NOTHING",
                (bucket,),
            )
            blocker.execute(
                "SELECT bucket_no FROM coordination_keyed_locks WHERE bucket_no=%s FOR UPDATE",
                (bucket,),
            )
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(service.admit, selected)
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                if db.query(
                    "SELECT pid FROM pg_stat_activity WHERE %s=ANY(pg_blocking_pids(pid))",
                    (blocker.info.backend_pid,),
                ):
                    break
                if pending.done():
                    pending.result()
                    pytest.fail("admission finished without the expected lock wait")
                time.sleep(0.01)
            else:
                pytest.fail("admission did not wait on the expected lock")
            while not db.query(
                f"SELECT expires_at <= clock_timestamp() AS expired FROM {table} WHERE {key}=%s",
                (value,),
            )[0]["expired"]:
                if time.monotonic() >= deadline:
                    pytest.fail("authority did not expire while admission was blocked")
                time.sleep(0.02)
            blocker.commit()
            with pytest.raises(SpeechUnavailableError):
                pending.result(timeout=10)
        assert admission_database.snapshot() == before
        assert db.query("SELECT count(*) AS n FROM speech_tts_settlement")[0]["n"] == 0
    finally:
        blocker.close()


def test_shared_tts_slot_waits_for_older_operation_and_skips_its_cancellation(
    admission_database: AdmissionDatabase,
    tmp_path: Path,
    settlement_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace

    from tests.unit.backend.test_tts_durable_intent import plan

    from speechnexus_backend.speech.application.admission import AdmissionService
    from speechnexus_backend.speech.application.speech_synthesis import SpeechUnavailableError
    from speechnexus_backend.speech.infrastructure import admission_postgres
    from speechnexus_backend.speech.infrastructure.admission_grants import shared_tts_slot_grants
    from speechnexus_backend.speech.infrastructure.admission_postgres import (
        PostgresAdmissionTransactions,
    )
    from speechnexus_backend.speech.infrastructure.builtin_voice_qualification import (
        require_builtin_voice,
    )
    from speechnexus_backend.speech.infrastructure.postgres_pool import speech_pool
    from speechnexus_backend.speech.infrastructure.tts_admission import (
        PostgresOriginalTtsCommands,
        PostgresTtsAdmission,
        PostgresTtsFacts,
        _identities,
    )
    from speechnexus_backend.speech.infrastructure.tts_recipe import load_tts_recipe
    from speechnexus_backend.speech.infrastructure.tts_settlement_postgres import (
        PostgresTtsSettlementStore,
    )
    from speechnexus_backend.speech.infrastructure.tts_settlement_sql import insert_tts_settlement
    from speechnexus_backend.speech.infrastructure.tts_slot_queue import (
        PostgresTtsSlotQueue,
        SpeechSlotWaitingError,
        TtsSlotTicket,
    )

    _voice(admission_database)
    db = admission_database.runtime.foundation.database
    # Keep the quota from masking the race after the first admitted request.
    db.query("UPDATE workspace_quotas SET max_attempts=8 WHERE workspace_id='workspace-test'")
    for grant in shared_tts_slot_grants(
        db.schema, admission_database.runtime.foundation.speech_role
    ):
        db.query(grant)
    deadline = admission_database.runtime.now() + 60_000_000
    path = tmp_path / "tts-shared-slot.json"
    _recipe(path, deadline)
    pool = admission_database.runtime.pool
    assert pool is not None
    queue = PostgresTtsSlotQueue(pool)
    service = PostgresTtsAdmission(
        PostgresTtsFacts(pool),
        AdmissionService(
            PostgresAdmissionTransactions(
                pool,
                max_command_bytes=1_048_576,
                require_builtin_voice=require_builtin_voice,
                tts_slot_queue=queue,
            )
        ),
        PostgresOriginalTtsCommands(pool),
        load_tts_recipe(path),
        tts_slot_queue=queue,
    )
    older = TtsSlotTicket("older-tts", PLAN.binding.pool_id, "sha256:" + "7" * 64, deadline)
    assert queue.enroll(older) == deadline
    assert queue.enroll(replace(older, deadline_at_us=deadline + 1)) == deadline
    with pytest.raises(SpeechUnavailableError, match="enrollment"):
        queue.enroll(replace(older, intent_digest="sha256:" + "8" * 64))
    selected = replace(
        plan(),
        model_id="asr-quality",
        voice_id="voice-vivian",
        voice_revision=1,
        voice_revision_id="voice-rev-1",
        native_speaker_id="Vivian",
        gateway_policy_digest="sha256:" + "1" * 64,
    )
    before = admission_database.snapshot()
    with pytest.raises(SpeechSlotWaitingError):
        service.admit(selected)
    assert admission_database.snapshot() == before
    assert db.query("SELECT operation_id FROM tts_slot_waiters ORDER BY queue_order") == [
        {"operation_id": older.operation_id},
        {"operation_id": _identities(selected.request_id)[0].operation_id},
    ]

    with speech_pool(settlement_database_url, schema=db.schema) as settlement_pool:
        PostgresTtsSettlementStore(settlement_pool).request_cancellation(
            older.operation_id, "client_cancelled"
        )
    request = service.admit(selected)
    assert service.admit(selected) == request
    assert db.query("SELECT operation_id FROM speech_tts_settlement") == [
        {"operation_id": request["operation_id"]}
    ]

    # Inject cancellation between the queue check and the final keyed fence.
    # No lease, Job, or settlement from the losing transaction may survive.
    raced = replace(selected, request_id="shared-slot-cancel-at-commit")
    after_first = admission_database.snapshot()
    with speech_pool(settlement_database_url, schema=db.schema) as settlement_pool:
        cancellation = PostgresTtsSettlementStore(settlement_pool)

        def cancel_then_insert(cursor: Any, gateway: Any, deadline: int, **options: Any) -> None:
            cancellation.request_cancellation(gateway["operation_id"], "client_cancelled")
            insert_tts_settlement(cursor, gateway, deadline, **options)

        monkeypatch.setattr(admission_postgres, "insert_tts_settlement", cancel_then_insert)
        with pytest.raises(SpeechUnavailableError, match="admission outcome"):
            service.admit(raced)
    assert db.query(
        "SELECT reason FROM speech_tts_cancellation WHERE operation_id=%s",
        (_identities(raced.request_id)[0].operation_id,),
    ) == [{"reason": "client_cancelled"}]
    assert admission_database.snapshot() == after_first
    assert db.query("SELECT operation_id FROM speech_tts_settlement") == [
        {"operation_id": request["operation_id"]}
    ]


def test_original_tts_admission_replays_after_qualification_expires(
    admission_database: AdmissionDatabase, tmp_path: Path
) -> None:
    from dataclasses import replace

    from tests.unit.backend.test_tts_durable_intent import plan

    from speechnexus_backend.speech.application.admission import AdmissionService
    from speechnexus_backend.speech.domain.admission import AdmissionResult, AdmitRecipe
    from speechnexus_backend.speech.infrastructure.admission_postgres import (
        PostgresAdmissionTransactions,
    )
    from speechnexus_backend.speech.infrastructure.builtin_voice_qualification import (
        require_builtin_voice,
    )
    from speechnexus_backend.speech.infrastructure.tts_admission import (
        PostgresOriginalTtsCommands,
        PostgresTtsAdmission,
        PostgresTtsFacts,
    )
    from speechnexus_backend.speech.infrastructure.tts_recipe import load_tts_recipe

    _voice(admission_database)
    db = admission_database.runtime.foundation.database
    path = tmp_path / "tts-replay.json"
    _recipe(path, admission_database.runtime.now() + 60_000_000)
    pool = admission_database.runtime.pool
    assert pool is not None

    class RecordingAdmission(AdmissionService):
        command: AdmitRecipe | None = None

        def admit(self, command: AdmitRecipe) -> AdmissionResult:
            self.command = command
            return super().admit(command)

    admission = RecordingAdmission(
        PostgresAdmissionTransactions(
            pool, max_command_bytes=1_048_576, require_builtin_voice=require_builtin_voice
        )
    )
    service = PostgresTtsAdmission(
        PostgresTtsFacts(pool), admission, PostgresOriginalTtsCommands(pool), load_tts_recipe(path)
    )
    selected = replace(
        plan(),
        model_id="asr-quality",
        voice_id="voice-vivian",
        voice_revision=1,
        voice_revision_id="voice-rev-1",
        native_speaker_id="Vivian",
        gateway_policy_digest="sha256:" + "1" * 64,
    )
    service.admit(selected)
    assert admission.command is not None
    before = admission_database.snapshot()
    db.query(
        "UPDATE speech_builtin_voice_approvals SET "
        "expires_at=clock_timestamp()-interval '1 second' WHERE approval_id='approval-1'"
    )
    replay = admission.admit(admission.command)
    assert replay.outcome == "replayed"
    assert admission_database.snapshot() == before
    assert db.query("SELECT count(*) AS n FROM speech_tts_settlement")[0]["n"] == 1

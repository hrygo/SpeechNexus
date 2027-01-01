"""Play synthetic TTS through the production public HTTPS/WSS assembly and PostgreSQL."""

import asyncio
import base64
import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from threading import Event
from typing import Any, cast
from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from pydantic import SecretStr
from tests.integration.test_gateway_submit_http import TOKEN
from tests.integration.test_realtime_public_stream_pg import _command, _event, _public_client
from tests.integration.test_realtime_session_assembly_pg import _settings
from tests.integration.test_realtime_sessions_pg import Database
from tests.integration.test_realtime_sessions_pg import database as session_database
from tests.integration.test_realtime_tts_gateway_ws_pg import _write_private
from tests.integration.test_realtime_tts_public_admission_pg import RealtimeTtsAdmission
from tests.integration.test_realtime_tts_public_admission_pg import (
    realtime_tts_admission as realtime_tts_admission,
)
from tests.integration.test_realtime_tts_stream_pg import (
    _CHUNK,
    _TOKEN,
    NativeRequest,
    _native,
    _sse_response,
)
from tests.support.execution_reader_database import isolated_reader_database
from tests.support.runtime_controller_tls import tls_files
from tests.unit.gateway.test_vllm_tts import SPEECH_DONE, _speech_pcm
from websockets.exceptions import ConnectionClosedOK
from websockets.sync.client import connect
from websockets.typing import Origin

from speechnexus_backend.runtimes.settings import Settings
from speechnexus_backend.speech.application.realtime_session_cleanup import (
    CleanupSweep,
    RealtimeSessionCleanup,
)
from speechnexus_backend.speech.infrastructure.coordination_grants import (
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
from speechnexus_backend.speech.infrastructure.leases_postgres import PostgresLeaseTransactions
from speechnexus_backend.speech.infrastructure.postgres_pool import speech_pool
from speechnexus_backend.speech.infrastructure.realtime_cleanup_schema import (
    realtime_cleanup_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_session_fence_schema import (
    gateway_realtime_fence_grants,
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
from speechnexus_backend.speech.infrastructure.realtime_tts_profile_schema import (
    realtime_tts_profile_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_tts_text_schema import (
    gateway_realtime_tts_text_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_tts_unit_schema import (
    gateway_realtime_tts_unit_grants,
)
from speechnexus_gateway.app import create_app as create_gateway
from speechnexus_gateway.domain.tts import BuiltinVoiceBinding, RealtimeTtsExecutionTarget
from speechnexus_gateway.settings import Settings as GatewaySettings
from speechnexus_portable_sql.realtime_tts_unit import (
    REALTIME_TTS_DELIVERY_TABLE,
    REALTIME_TTS_RETIREMENT_TABLE,
)

pytestmark = pytest.mark.integration


@pytest.fixture
def database(monkeypatch: pytest.MonkeyPatch) -> Iterator[Database]:
    url = os.environ.get("SPEECHNEXUS_TEST_DATABASE_URL")
    if not url:
        pytest.fail("Configure an isolated PostgreSQL DSN; skip is not migration evidence")
    with isolated_reader_database(url) as reader_url, monkeypatch.context() as environment:
        name = conninfo_to_dict(reader_url)["dbname"]
        environment.setenv(
            "SPEECHNEXUS_TEST_DATABASE_URL", urlsplit(url)._replace(path=f"/{name}").geturl()
        )
        create_session_database: Callable[[], Iterator[Database]] = cast(
            Any, session_database
        ).__wrapped__
        yield from create_session_database()


@contextmanager
def _role(database: Database, purpose: str) -> Iterator[tuple[str, SecretStr]]:
    url = os.environ.get("SPEECHNEXUS_TEST_DATABASE_URL")
    if not url:
        pytest.fail("Configure an isolated PostgreSQL DSN; skip is not migration evidence")
    role = f"{database.schema}_{purpose}"
    password = "synthetic-realtime-tts-public"
    principal = sql.Identifier(role)
    database.admin.execute(
        sql.SQL("CREATE ROLE {} LOGIN NOINHERIT PASSWORD {}").format(
            principal, sql.Literal(password)
        )
    )
    try:
        yield role, SecretStr(make_conninfo(url, user=role, password=password))
    finally:
        database.admin.execute(sql.SQL("DROP OWNED BY {}").format(principal))
        database.admin.execute(sql.SQL("DROP ROLE {}").format(principal))


def _gateway(
    target: RealtimeTtsExecutionTarget,
    config: Path,
    directory: Path,
    schema: str,
    writer: SecretStr,
    reader: SecretStr,
) -> FastAPI:
    return create_gateway(
        settings=GatewaySettings(
            control_database_url=writer,
            control_query_database_url=reader,
            control_schema=schema,
            node_id=target.host_node_id,
            gateway_id=target.gateway_id,
            component_token=SecretStr(TOKEN),
            ingress_lock_directory=directory,
            realtime_tts_config_file=config,
        )
    )


@pytest.mark.parametrize("retire", [False, True], ids=["unconfirmed", "retired"])
async def test_public_tts_waits_for_native_retirement_before_settling(
    realtime_tts_admission: RealtimeTtsAdmission, tmp_path: Path, retire: bool
) -> None:
    evidence = realtime_tts_admission
    db = evidence.database
    recipe = evidence.recipe
    (stage,) = recipe.approved.stages
    tts = recipe.tts
    assert tts is not None
    binding = stage.runtime_plan.binding
    target = RealtimeTtsExecutionTarget(
        binding.target_node_id,
        binding.gateway_id,
        binding.pool_id,
        recipe.stage_pins[0].instance_id,
        1,
        binding.binding_revision_id,
    )
    policy = evidence.tts_policy
    voice = BuiltinVoiceBinding(
        tts.voice_id, tts.voice_revision, tts.voice_revision_id, policy.voice
    )
    recipe_path = tmp_path / "approved-tts.json"
    evidence.write_recipe(recipe_path)
    finish = Event()
    allow_retirement = Event()
    observations: list[str] = []
    spoken = "合成😀语音"

    def observe(request_id: str) -> bool:
        observations.append(request_id)
        return allow_retirement.is_set()

    async def respond(writer: asyncio.StreamWriter, request: NativeRequest) -> None:
        assert request.body["input"] == spoken
        writer.write(_sse_response(request) + _speech_pcm(_CHUNK))
        await writer.drain()
        assert await asyncio.to_thread(finish.wait, 5)
        writer.write(SPEECH_DONE)
        await writer.drain()

    def run_client(gateway: FastAPI, settings: Settings, cleanup_dsn: SecretStr) -> None:
        tls = tls_files(tmp_path / "tls")
        with _public_client(settings, gateway, tls) as client:
            created = client.post("/v1/nexus/realtime/sessions", json=evidence.request)
            assert created.status_code == 201, created.text
            session = created.json()
            assert session["effective_configuration"]["voice"]["id"] == tts.voice_id
            assert "input_credit_codepoints" not in session["limits"]
            origin = str(client.base_url).rstrip("/")
            with connect(
                origin.replace("https://", "wss://", 1) + session["connection_url"],
                ssl=tls.client_context(),
                origin=Origin(origin),
                proxy=None,
            ) as socket:
                _event(socket, "nexus.session.ready")
                _command(socket, "nexus.tts.start", "start", utterance_id="utterance-test")
                started = _event(socket, "nexus.tts.started")
                operation = started["operation_id"]
                _command(
                    socket,
                    "nexus.tts.append_text",
                    "append",
                    utterance_id="utterance-test",
                    text_seq=1,
                    text=spoken,
                )
                ack = _event(socket, "nexus.tts.text_ack")
                assert ack["text_credit"] == started["text_credit"] - len(spoken)
                _command(socket, "nexus.tts.finish_text", "finish", utterance_id="utterance-test")
                assert _event(socket, "nexus.tts.text_ack")["client_event_id"] == "finish"
                pcm = _event(socket, "nexus.tts.audio.delta")
                assert (pcm["operation_id"], pcm["chunk_seq"], pcm["start_sample"]) == (
                    operation,
                    1,
                    0,
                )
                assert base64.b64decode(pcm["audio"], validate=True) == _CHUNK
                reading = client.get(f"/v1/nexus/operations/{operation}")
                assert reading.status_code == 200
                assert reading.json()["kind"] == "tts" and reading.json()["status"] == "running"
                finish.set()
                deadline = time.monotonic() + 5
                for _ in range(100):
                    reading = client.get(f"/v1/nexus/realtime/sessions/{session['id']}")
                    assert reading.status_code == 200
                    if reading.json()["status"] == "draining" or time.monotonic() >= deadline:
                        break
                    time.sleep(0.05)
                assert reading.json()["status"] == "draining"
                assert reading.json()["cleanup_state"] == "pending"
                assert db.admin.execute("SELECT 1 FROM execution_stop_evidence").fetchone() is None
                if retire:
                    allow_retirement.set()
                    with speech_pool(cleanup_dsn.get_secret_value(), schema=db.schema) as pool:
                        cleanup = RealtimeSessionCleanup(
                            PostgresRealtimeSessions(pool, PostgresRealtimeSessionPolicy().resolve),
                            PostgresLeaseTransactions(pool),
                            deployment_id=evidence.deployment_id,
                        )
                        deadline = time.monotonic() + 6
                        result: tuple[CleanupSweep, ...] = ()
                        while time.monotonic() < deadline:
                            result = cleanup.run_once(limit=1)
                            if result == (CleanupSweep(session["id"], "settled"),):
                                break
                            time.sleep(0.05)
                        assert result == (CleanupSweep(session["id"], "settled"),)
                    done = _event(socket, "nexus.operation.done")
                    assert (done["operation_id"], done["status"], done["cleanup_state"]) == (
                        operation,
                        "succeeded",
                        "complete",
                    )
                    closed = _event(socket, "nexus.session.closed")
                    assert closed["status"] == "closed"
                    assert [item["operation_id"] for item in closed["operations"]] == [operation]
                    with pytest.raises(ConnectionClosedOK):
                        socket.recv(timeout=5)
                    reading = client.get(f"/v1/nexus/operations/{operation}")
                    assert reading.status_code == 200
                    assert reading.json()["status"] == "succeeded"

    with (
        _role(db, "tts_api") as (api, api_dsn),
        _role(db, "tts_writer") as (writer, writer_dsn),
        _role(db, "tts_reader") as (reader, reader_dsn),
        _role(db, "tts_cleanup") as (cleanup, cleanup_dsn),
    ):
        schema = db.schema
        for grant in (
            *realtime_session_grants(schema, api),
            *realtime_cleanup_grants(schema, cleanup),
            *coordination_runtime_grants(schema, speech_role=db.role, gateway_role=writer),
            *gateway_query_target_grants(schema, writer),
            *gateway_query_grants(schema, reader),
            *gateway_binding_barrier_grants(schema, writer),
            *gateway_abort_grants(schema, writer),
            *gateway_realtime_fence_grants(schema, writer),
            *gateway_realtime_stream_claim_grants(schema, writer),
            *realtime_tts_profile_grants(schema, writer),
            *gateway_realtime_tts_unit_grants(schema, writer),
            *gateway_realtime_tts_text_grants(schema, writer),
        ):
            db.admin.execute(grant)
        for table in (REALTIME_TTS_RETIREMENT_TABLE, REALTIME_TTS_DELIVERY_TABLE):
            qualified = f"{schema}.{table}"
            assert db.admin.execute(
                "SELECT has_table_privilege(%s, %s, 'UPDATE,DELETE,TRUNCATE') AS writer_mutates, "
                "has_table_privilege(%s, %s, 'SELECT,INSERT') AS reader_accesses, "
                "has_table_privilege(%s, %s, 'SELECT,INSERT') AS cleanup_accesses",
                (writer, qualified, reader, qualified, cleanup, qualified),
            ).fetchone() == {
                "writer_mutates": False,
                "reader_accesses": False,
                "cleanup_accesses": False,
            }
        settings = _settings(db, api_dsn.get_secret_value(), recipe_path, enabled="false")
        settings = settings.model_copy(
            update={
                "realtime_tts_enabled": "true",
                "realtime_tts_recipe_file": recipe_path,
                "realtime_deployment_id": evidence.deployment_id,
            }
        )
        async with _native(respond, retirement=observe) as (port, calls):
            endpoint = _write_private(
                tmp_path / "endpoint.json",
                {
                    "protocol": "vllm_api_key_v1",
                    "target": asdict(target),
                    "address": "127.0.0.1",
                    "port": port,
                    "served_model": "synthetic-tts",
                    "bearer_token": _TOKEN,
                },
            )
            config = _write_private(
                tmp_path / "engine.json",
                {
                    "protocol": "realtime_tts_v1",
                    "controlled_endpoint_file": str(endpoint),
                    "tts_policy": asdict(policy),
                    "builtin_voice_binding": asdict(voice),
                },
            )
            gateway = _gateway(target, config, tmp_path, schema, writer_dsn, reader_dsn)
            try:
                await asyncio.to_thread(run_client, gateway, settings, cleanup_dsn)
            finally:
                finish.set()
            assert len(calls) == 1
        if retire:
            assert set(observations) == {calls[0].request_id}
        assert db.admin.execute(
            "SELECT end_sample FROM gateway_realtime_tts_stream_deliveries"
        ).fetchone() == {"end_sample": len(_CHUNK) // 2}
        assert db.admin.execute(
            "SELECT COUNT(*) AS total FROM execution_stop_evidence"
        ).fetchone() == {"total": int(retire)}
        assert db.admin.execute(
            "SELECT COUNT(*) AS total FROM gateway_realtime_tts_unit_retirements"
        ).fetchone() == {"total": int(retire)}
        original = db.admin.execute("SELECT lease_state FROM admission_leases").fetchone()
        assert original is not None and (original["lease_state"] == "released") is retire

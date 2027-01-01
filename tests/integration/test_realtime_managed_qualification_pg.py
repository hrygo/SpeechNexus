"""Exercise the private managed PCM probe with PostgreSQL, TLS and scripted native TTS."""

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from threading import Event
from typing import Any, Literal

import pytest
from psycopg import sql
from psycopg.errors import InsufficientPrivilege
from psycopg.types.json import Jsonb
from pydantic import SecretStr
from tests.integration.test_gateway_submit_http import TOKEN
from tests.integration.test_operator_attested_qualification_pg import (
    BINDING,
    BINDING_REVISION,
    BINDING_REVISION_ID,
    FENCING,
    GATEWAY,
    GENERATION,
    HOST,
    INSTANCE,
    POLICY,
    REVISION,
    REVISION_ID,
    SOURCE,
    TEMPLATE,
    VOICE,
    WORKSPACE,
)
from tests.integration.test_realtime_public_stream_pg import _serve_tls
from tests.integration.test_realtime_sessions_pg import Database
from tests.integration.test_realtime_tts_gateway_ws_pg import _write_private
from tests.integration.test_realtime_tts_public_admission_pg import (
    _PROFILE,
    RealtimeTtsAdmission,
    _RealtimeLedger,
    _seed_profile,
)
from tests.integration.test_realtime_tts_public_stream_pg import _gateway, _role
from tests.integration.test_realtime_tts_public_stream_pg import database as database
from tests.integration.test_realtime_tts_stream_pg import (
    _CHUNK,
    _TOKEN,
    NativeRequest,
    _native,
    _sse_response,
)
from tests.support.runtime_controller_tls import tls_files
from tests.unit.gateway.test_vllm_tts import SPEECH_DONE, _speech_pcm

from speechnexus_backend.ops.realtime_pcm_observation import (
    RealtimePcmObservationUnknownError,
    observe_probe,
    query_probe_observation,
)
from speechnexus_backend.ops.realtime_qualification_probe import (
    PROBE_SECONDS,
    PROBE_TEXT,
    RealtimeQualificationProbe,
    RealtimeQualificationProbeError,
    probe_text_event_digests,
    query_probe,
    run_probe,
)
from speechnexus_backend.ops.run_realtime_tts_qualification import main as probe_cli
from speechnexus_backend.runtimes.realtime_cleanup_privileges import (
    verify_realtime_qualification_probe_role,
)
from speechnexus_backend.speech.application.realtime_session_cleanup import RealtimeSessionCleanup
from speechnexus_backend.speech.domain.public_jobs import canonical_digest
from speechnexus_backend.speech.domain.publications import Publication
from speechnexus_backend.speech.domain.realtime_sessions import (
    RealtimeSession,
    SessionPlan,
    SessionRejectedError,
)
from speechnexus_backend.speech.infrastructure.coordination_grants import (
    coordination_runtime_grants,
)
from speechnexus_backend.speech.infrastructure.gateway_abort_intent_schema import (
    gateway_abort_grants,
    gateway_binding_barrier_grants,
)
from speechnexus_backend.speech.infrastructure.gateway_execution_client import (
    GatewayExecutionClient,
)
from speechnexus_backend.speech.infrastructure.gateway_query_grants import (
    gateway_query_grants,
    gateway_query_target_grants,
)
from speechnexus_backend.speech.infrastructure.gateway_realtime_abort import (
    GatewayRealtimeAbortClient,
)
from speechnexus_backend.speech.infrastructure.gateway_realtime_stream import (
    GatewayRealtimeStreamClient,
    GatewayRealtimeStreamError,
)
from speechnexus_backend.speech.infrastructure.leases_postgres import PostgresLeaseTransactions
from speechnexus_backend.speech.infrastructure.postgres_pool import speech_pool
from speechnexus_backend.speech.infrastructure.qualification_admission_grants import (
    PCM_OBSERVATIONS,
    realtime_qualification_observer_grants,
    realtime_qualification_probe_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_admission_recipe import (
    realtime_admission_identity,
)
from speechnexus_backend.speech.infrastructure.realtime_cleanup_schema import (
    realtime_cleanup_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_recipe_file import load_realtime_tts_recipe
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
    realtime_tts_qualification_profile_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_tts_text_schema import (
    gateway_realtime_tts_text_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_tts_unit_schema import (
    gateway_realtime_tts_unit_grants,
)
from speechnexus_gateway.domain.tts import (
    BuiltinVoiceBinding,
    RealtimeTtsExecutionTarget,
    TtsEngineFormat,
    TtsPolicy,
)
from speechnexus_portable_sql.clock import to_epoch_us
from speechnexus_portable_sql.realtime_fence import QUALIFICATION_REALTIME_DEPLOYMENT_PREFIX

pytestmark = pytest.mark.integration

type Mode = Literal["full_pcm", "cancel_after_first_pcm"]
_TEMPLATE_DIGEST = "sha256:" + "2" * 64
_CONTROLLER_DIGEST = "sha256:" + "3" * 64


def _seed_native_ready(ledger: _RealtimeLedger) -> None:
    parameters = (INSTANCE, GENERATION)
    row = ledger.db.execute(
        "SELECT observation_document FROM runtime_instance_intents "
        "WHERE instance_id=%s AND instance_generation=%s AND action='prepare'",
        parameters,
    ).fetchone()
    assert row is not None
    observation = json.loads(row["observation_document"])
    observation["native_runtime_evidence"] = {
        "image_digest": ledger.image_digest,
        "template_digest": _TEMPLATE_DIGEST,
        "controller_artifact_digest": _CONTROLLER_DIGEST,
        "native_auth_kind": "vllm_api_key_v1",
        "observed_at": observation["updated_at"],
    }
    ledger.db.execute(
        "UPDATE runtime_instance_intents SET observation_document=%s "
        "WHERE instance_id=%s AND instance_generation=%s AND action='prepare'",
        (json.dumps(observation), *parameters),
    )


@pytest.fixture
def catalog(
    database: Database, tmp_path: Path, request: pytest.FixtureRequest
) -> tuple[RealtimeTtsAdmission, _RealtimeLedger]:
    database.admin.execute(
        sql.SQL("SET search_path TO {}, pg_catalog").format(sql.Identifier(database.schema))
    )
    ledger = _RealtimeLedger(
        database.admin,
        database.schema,
        realtime_voice_mode="chunked",
        realtime_binding_text_limit=getattr(request, "param", 400),
    )
    _seed_profile(database, ledger)
    _seed_native_ready(ledger)
    for grant in realtime_session_grants(database.schema, database.role):
        database.admin.execute(grant)
    policy = TtsPolicy(
        POLICY,
        "Vivian",
        engine_format=TtsEngineFormat.PCM,
        language="en",
        max_audio_ms=1000,
        timeout_seconds=8,
    )
    recipe_file = tmp_path / "reviewed-realtime-tts.json"
    ledger.write_recipe(recipe_file, policy)
    return RealtimeTtsAdmission(
        database,
        load_realtime_tts_recipe(recipe_file),
        {
            "workspace_id": WORKSPACE,
            "modalities": ["tts"],
            "profile": _PROFILE,
            "models": {"tts": {"id": BINDING, "revision": BINDING_REVISION}},
            "voice": {"id": VOICE, "revision": REVISION},
        },
        policy,
    ), ledger


def _approved_plan(catalog: RealtimeTtsAdmission) -> SessionPlan:
    policy = PostgresRealtimeSessionPolicy(
        tts_recipe=catalog.recipe, max_session_duration_ms=PROBE_SECONDS * 1000
    )
    candidate = Publication("voice", VOICE, int(REVISION), REVISION_ID, 1)
    # Build the signed test input from the production plan shape. Actual probe and
    # public session calls run after both fixture-only substitutions are restored.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(policy, "_voice", lambda *_: candidate)
        patch.setattr(policy, "_require_tts_qualification", lambda *_: None)
        with catalog.database.pool.connection() as connection, connection.cursor() as cursor:
            return policy.resolve(cursor, catalog.intent)


def _authorization(
    catalog: RealtimeTtsAdmission, ledger: _RealtimeLedger, mode: Mode
) -> dict[str, Any]:
    plan = _approved_plan(catalog)
    suffix = mode.replace("_", "-")
    connection_id = f"conn-{suffix}"
    session = RealtimeSession(
        "sess_" + ("1" if mode == "full_pcm" else "2") * 32,
        f"{QUALIFICATION_REALTIME_DEPLOYMENT_PREFIX}{suffix}",
        WORKSPACE,
        ledger.now,
        ledger.now + timedelta(seconds=PROBE_SECONDS),
        plan,
        "created",
    )
    identity = realtime_admission_identity(session, connection_id)
    recipe = catalog.recipe
    (stage,) = recipe.approved.stages
    return {
        "purpose": "builtin_voice_realtime_qualification",
        "authorization_id": f"probe-{suffix}",
        "source_approval_id": SOURCE,
        "voice_id": VOICE,
        "voice_revision": REVISION,
        "voice_revision_id": REVISION_ID,
        "native_speaker_id": catalog.tts_policy.voice,
        "binding_id": BINDING,
        "binding_revision_id": BINDING_REVISION_ID,
        "manifest_id": recipe.release.manifest_id,
        "policy_revision_id": POLICY,
        "gateway_policy_digest": catalog.tts_policy.digest,
        "host_node_id": HOST,
        "gateway_id": GATEWAY,
        "instance_id": INSTANCE,
        "instance_generation": GENERATION,
        "operation_id": identity.operation_id,
        "attempt_id": identity.attempt_id,
        "expires_at_us": to_epoch_us(ledger.now + timedelta(minutes=2)),
        "manifest_digest": ledger.manifest_digest,
        "report_id": recipe.release.report_id,
        "report_digest": ledger.report_digest,
        "model_artifact_digest": ledger.model_digest,
        "image_digest": ledger.image_digest,
        "template_id": TEMPLATE,
        "template_config_digest": stage.runtime_plan.binding.config_digest,
        "template_digest": _TEMPLATE_DIGEST,
        "controller_artifact_digest": _CONTROLLER_DIGEST,
        "controller_revision": "synthetic-controller-revision",
        "native_authority": True,
        "database": ledger.database,
        "schema": ledger.schema,
        "installation_id": ledger.installation_id,
        "deployment_id": session.deployment_id,
        "workspace_id": session.workspace_id,
        "connection_id": connection_id,
        "session_id": session.session_id,
        "fencing_token": FENCING,
        "mode": mode,
        "text_event_digests": probe_text_event_digests(mode),
        "session_plan": asdict(plan),
    }


def _issue(db: Database, auth: dict[str, Any]) -> None:
    # The approved document is the synthetic issuer's output. All consumers use the
    # real authorization, installation, source approval, receipt and readiness checks.
    db.admin.execute(
        "INSERT INTO speech_builtin_voice_probe_authorizations "
        "(authorization_id,source_approval_id,voice_id,intent) VALUES (%s,%s,%s,%s)",
        (auth["authorization_id"], SOURCE, VOICE, Jsonb(auth)),
    )


@pytest.fixture
def probe_dsn(database: Database) -> Iterator[SecretStr]:
    with _role(database, "qual_admission") as (role, dsn):
        for grant in realtime_qualification_probe_grants(database.schema, role):
            database.admin.execute(grant)
        yield dsn


@asynccontextmanager
async def _gateway_client(
    catalog: RealtimeTtsAdmission, directory: Path, port: int
) -> AsyncIterator[tuple[GatewayRealtimeStreamClient, GatewayRealtimeAbortClient, str, Path]]:
    db = catalog.database
    (stage,) = catalog.recipe.approved.stages
    binding = stage.runtime_plan.binding
    target = RealtimeTtsExecutionTarget(
        HOST, GATEWAY, binding.pool_id, INSTANCE, GENERATION, BINDING_REVISION_ID
    )
    endpoint = _write_private(
        directory / "native-endpoint.json",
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
        directory / "engine.json",
        {
            "protocol": "realtime_tts_v1",
            "controlled_endpoint_file": str(endpoint),
            "tts_policy": asdict(catalog.tts_policy),
            "builtin_voice_binding": asdict(
                BuiltinVoiceBinding(VOICE, REVISION, REVISION_ID, catalog.tts_policy.voice)
            ),
        },
    )
    tls = tls_files(directory / "tls")
    with (
        _role(db, "qual_gateway") as (writer, writer_dsn),
        _role(db, "qual_reader") as (reader, reader_dsn),
    ):
        schema = db.schema
        for grant in (
            *coordination_runtime_grants(schema, speech_role=db.role, gateway_role=writer),
            *gateway_query_target_grants(schema, writer),
            *gateway_query_grants(schema, reader),
            *gateway_binding_barrier_grants(schema, writer),
            *gateway_abort_grants(schema, writer),
            *gateway_realtime_fence_grants(schema, writer),
            *gateway_realtime_stream_claim_grants(schema, writer),
            *realtime_tts_profile_grants(schema, writer),
            *realtime_tts_qualification_profile_grants(schema, writer),
            *gateway_realtime_tts_unit_grants(schema, writer),
            *gateway_realtime_tts_text_grants(schema, writer),
        ):
            db.admin.execute(grant)
        gateway = _gateway(target, config, directory, schema, writer_dsn, reader_dsn)
        with _serve_tls(lambda _: gateway, tls) as origin:
            credential = SecretStr(TOKEN)

            def open_http() -> GatewayExecutionClient:
                return GatewayExecutionClient(
                    base_url=origin,
                    credential=credential,
                    timeout_seconds=5,
                    max_retries=0,
                    backoff_seconds=0,
                    ssl_context=tls.client_context(),
                )

            abort = GatewayRealtimeAbortClient(
                open_http, gateway_id=GATEWAY, host_node_id=HOST, realtime_only=True
            )
            async with open_http() as http:
                yield (
                    GatewayRealtimeStreamClient(
                        http,
                        base_url=origin,
                        credential=credential,
                        timeout_seconds=5,
                        ssl_context=tls.client_context(),
                        gateway_id=GATEWAY,
                        host_node_id=HOST,
                    ),
                    abort,
                    origin,
                    tls.certificate,
                )


@pytest.mark.parametrize("mode", ["full_pcm", "cancel_after_first_pcm"])
async def test_private_probe_settles_one_original_pcm_lease_without_voice_publication(
    catalog: tuple[RealtimeTtsAdmission, _RealtimeLedger],
    probe_dsn: SecretStr,
    tmp_path: Path,
    mode: Mode,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    setup, ledger = catalog
    db = setup.database
    auth = _authorization(setup, ledger, mode)
    probe = RealtimeQualificationProbe(auth, setup.recipe)
    session_scope = (probe.deployment_id, probe.session_id)
    close_mode = "drain" if mode == "full_pcm" else "abort"
    stop_native = asyncio.Event()
    native_response_finished = Event()
    allow_retirement = Event()
    retirement_checks: list[str] = []

    async def respond(writer: asyncio.StreamWriter, request: NativeRequest) -> None:
        assert request.body["input"] == PROBE_TEXT
        writer.write(_sse_response(request) + _speech_pcm(_CHUNK))
        if mode == "full_pcm":
            writer.write(SPEECH_DONE)
        await writer.drain()
        if mode == "cancel_after_first_pcm":
            await asyncio.wait_for(stop_native.wait(), timeout=8)
        native_response_finished.set()

    def observe_retirement(request_id: str) -> bool:
        retirement_checks.append(request_id)
        return native_response_finished.is_set() and allow_retirement.is_set()

    with pytest.raises(SessionRejectedError, match="voice_not_published"):
        setup.store().create(setup.intent)
    assert ledger.count("admission_leases") == 0
    _issue(db, auth)
    with (
        speech_pool(probe_dsn.get_secret_value(), schema=db.schema) as pool,
        _role(db, "qual_cleanup") as (cleanup_role, cleanup_dsn),
    ):
        verify_realtime_qualification_probe_role(pool, db.schema)
        store = probe.session_store(pool)
        assert query_probe(probe, store)["status"] == "uncreated"
        for grant in realtime_cleanup_grants(db.schema, cleanup_role):
            db.admin.execute(grant)
        async with (
            _native(respond, retirement=observe_retirement) as (port, native_calls),
            _gateway_client(setup, tmp_path, port) as (client, abort, _, _),
        ):
            with speech_pool(cleanup_dsn.get_secret_value(), schema=db.schema) as cleanup_pool:
                cleanup = RealtimeSessionCleanup(
                    PostgresRealtimeSessions(cleanup_pool),
                    PostgresLeaseTransactions(cleanup_pool),
                    deployment_id=probe.deployment_id,
                    abort_gateways=(abort,),
                )
                running = asyncio.create_task(run_probe(probe, store, client, cleanup))
                try:
                    async with asyncio.timeout(6):
                        while True:
                            close = db.admin.execute(
                                "SELECT close_mode,settled_at "
                                "FROM speech_realtime_session_closures "
                                "WHERE deployment_id=%s AND session_id=%s",
                                session_scope,
                            ).fetchone()
                            if close is not None:
                                break
                            if running.done():
                                await running
                                pytest.fail("The probe returned before its durable close")
                            await asyncio.sleep(0.02)
                    assert close == {"close_mode": close_mode, "settled_at": None}
                    [lease] = db.admin.execute(
                        "SELECT lease_id,attempt_id,operation_id,lease_state,budget_released_at_us "
                        "FROM admission_leases"
                    ).fetchall()
                    assert lease["lease_state"] in ("reserved", "executing", "stopping")
                    assert lease["budget_released_at_us"] is None
                    assert ledger.count("execution_stop_evidence") == 0
                    assert len(native_calls) == 1
                    stop_native.set()
                    allow_retirement.set()
                    result = await asyncio.wait_for(running, timeout=12)
                finally:
                    stop_native.set()
                    allow_retirement.set()
                    if not running.done():
                        running.cancel()
                        await asyncio.gather(running, return_exceptions=True)
            assert len(native_calls) == 1
            assert set(retirement_checks) == {native_calls[0].request_id}
        connection = db.admin.execute(
            "SELECT admission_request_digest FROM speech_realtime_session_connections"
        ).fetchone()
        assert connection is not None
        receipt = db.admin.execute(
            "SELECT authorization_id,operation_id,attempt_id,request_digest "
            "FROM speech_builtin_voice_probe_admissions"
        ).fetchall()
        assert receipt == [
            {
                "authorization_id": probe.authorization_id,
                "operation_id": auth["operation_id"],
                "attempt_id": auth["attempt_id"],
                "request_digest": connection["admission_request_digest"],
            }
        ]
        assert db.admin.execute(
            "SELECT lease_id,attempt_id,operation_id,lease_state,budget_released_at_us "
            "FROM admission_leases"
        ).fetchall() == [
            lease
            | {
                "lease_state": "released",
                "budget_released_at_us": result.budget_released_at_us,
            }
        ]
        assert (lease["attempt_id"], lease["operation_id"]) == (
            auth["attempt_id"],
            auth["operation_id"],
        )
        assert (result.mode, result.session_id, result.connection_id) == (
            mode,
            probe.session_id,
            probe.connection_id,
        )
        assert (result.operation_id, result.attempt_id, result.lease_id) == (
            lease["operation_id"],
            lease["attempt_id"],
            lease["lease_id"],
        )
        assert result.pcm_samples == len(_CHUNK) // 2
        assert result.pcm_sha256 == "sha256:" + sha256(_CHUNK).hexdigest()
        assert result.execution_state == ("succeeded" if mode == "full_pcm" else "aborted")
        assert db.admin.execute(
            "SELECT submit_intent_id,generated_pcm_samples FROM submit_intents WHERE lease_id=%s",
            (lease["lease_id"],),
        ).fetchall() == [
            {
                "submit_intent_id": result.submit_intent_id,
                "generated_pcm_samples": result.pcm_samples,
            }
        ]
        assert db.admin.execute(
            "SELECT submit_intent_id,evidence_digest,observed_at_us FROM execution_stop_evidence",
        ).fetchall() == [
            {
                "submit_intent_id": result.submit_intent_id,
                "evidence_digest": result.stop_evidence_digest,
                "observed_at_us": result.stopped_at_us,
            }
        ]
        assert result.budget_released_at_us >= result.stopped_at_us
        authorization_file = _write_private(tmp_path / "approved-probe.json", auth)
        monkeypatch.setenv(
            "SPEECHNEXUS_REALTIME_QUALIFICATION_ADMISSION_DATABASE_URL",
            probe_dsn.get_secret_value(),
        )
        probe_cli(
            [
                "--schema",
                db.schema,
                "--authorization-file",
                str(authorization_file),
                "--recipe-file",
                str(tmp_path / "reviewed-realtime-tts.json"),
                "--status",
            ]
        )
        recovered = json.loads(capsys.readouterr().out)
        assert recovered["status"] == "closed" and recovered["cleanup_complete"] is True
        assert recovered["submit_intent_id"] == result.submit_intent_id
        assert recovered["lease_id"] == result.lease_id
        assert recovered["stop_evidence_digest"] == result.stop_evidence_digest
        assert recovered["budget_released_at_us"] == result.budget_released_at_us
        assert ledger.count("gateway_realtime_stream_claims") == 1
        assert ledger.count("gateway_realtime_tts_unit_terminals") == int(mode == "full_pcm")
        assert ledger.count("gateway_realtime_tts_unit_retirements") == 1
    with pytest.raises(SessionRejectedError, match="voice_not_published"):
        setup.store().create(setup.intent)


@pytest.mark.parametrize(
    ("mode", "operator_only"),
    [
        pytest.param("full_pcm", False, id="observer-full"),
        pytest.param("cancel_after_first_pcm", False, id="observer-cancel"),
        pytest.param("full_pcm", True, id="operator-execute"),
    ],
)
async def test_independent_observer_records_only_original_pcm_after_release(
    catalog: tuple[RealtimeTtsAdmission, _RealtimeLedger],
    probe_dsn: SecretStr,
    tmp_path: Path,
    mode: Mode,
    operator_only: bool,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    setup, ledger = catalog
    db = setup.database
    auth = _authorization(setup, ledger, mode)
    probe = RealtimeQualificationProbe(auth, setup.recipe)
    _issue(db, auth)
    allow_retirement = Event()
    native_finished = Event()
    stop_native = asyncio.Event()

    async def respond(writer: asyncio.StreamWriter, request: NativeRequest) -> None:
        assert request.body["input"] == PROBE_TEXT
        response = _sse_response(request) + _speech_pcm(_CHUNK)
        writer.write(response + SPEECH_DONE if mode == "full_pcm" else response)
        await writer.drain()
        if mode == "cancel_after_first_pcm":
            await asyncio.wait_for(stop_native.wait(), timeout=8)
        native_finished.set()

    def observe_retirement(_request_id: str) -> bool:
        return native_finished.is_set() and allow_retirement.is_set()

    schema = db.schema
    with (
        _role(db, "observer") as (observer_role, observer_dsn),
        _role(db, "observer_cleanup") as (cleanup_role, cleanup_dsn),
        speech_pool(probe_dsn.get_secret_value(), schema=schema) as admission_pool,
    ):
        for grant in (
            *realtime_qualification_observer_grants(schema, observer_role),
            *realtime_cleanup_grants(schema, cleanup_role),
        ):
            db.admin.execute(grant)
        store = probe.session_store(admission_pool)
        async with (
            _native(respond, retirement=observe_retirement) as (port, native_calls),
            _gateway_client(setup, tmp_path, port) as (client, abort, origin, ca_file),
        ):
            with speech_pool(cleanup_dsn.get_secret_value(), schema=schema) as cleanup_pool:
                cleanup = RealtimeSessionCleanup(
                    PostgresRealtimeSessions(cleanup_pool),
                    PostgresLeaseTransactions(cleanup_pool),
                    deployment_id=probe.deployment_id,
                    abort_gateways=(abort,),
                )
                if operator_only:
                    authorization = _write_private(tmp_path / "operator-approval.json", auth)
                    for key, value in {
                        "SPEECHNEXUS_REALTIME_QUALIFICATION_ADMISSION_DATABASE_URL": (
                            probe_dsn.get_secret_value()
                        ),
                        "SPEECHNEXUS_REALTIME_CLEANUP_DATABASE_URL": cleanup_dsn.get_secret_value(),
                        "SPEECHNEXUS_REALTIME_GATEWAY_BASE_URL": origin,
                        "SPEECHNEXUS_EXECUTION_GATEWAY_COMPONENT_CREDENTIAL": TOKEN,
                        "SPEECHNEXUS_REALTIME_GATEWAY_CA_FILE": str(ca_file),
                    }.items():
                        monkeypatch.setenv(key, value)
                    monkeypatch.delenv("SPEECHNEXUS_REALTIME_GATEWAY_ROUTES", raising=False)

                observer_url = observer_dsn.get_secret_value()
                if mode == "full_pcm" and not operator_only:
                    table = sql.Identifier(schema, PCM_OBSERVATIONS)
                    role = sql.Identifier(observer_role)
                    db.admin.execute(
                        sql.SQL("REVOKE INSERT (evidence) ON {} FROM {}").format(table, role)
                    )
                    try:
                        with (
                            speech_pool(observer_url, schema=schema) as writer,
                            pytest.raises(
                                RealtimeQualificationProbeError,
                                match="probe_pcm_observation_writer_unavailable",
                            ),
                        ):
                            await observe_probe(probe, store, client, cleanup, writer)
                        assert ledger.count("speech_realtime_sessions") == 0
                        assert ledger.count("speech_builtin_voice_probe_admissions") == 0
                        assert ledger.count("admission_leases") == 0
                        assert native_calls == []
                    finally:
                        db.admin.execute(
                            sql.SQL("GRANT INSERT (evidence) ON {} TO {}").format(table, role)
                        )

                async def first_run() -> None:
                    if operator_only:
                        try:
                            await asyncio.to_thread(
                                probe_cli,
                                [
                                    "--schema",
                                    db.schema,
                                    "--authorization-file",
                                    str(authorization),
                                    "--recipe-file",
                                    str(tmp_path / "reviewed-realtime-tts.json"),
                                    "--execute",
                                ],
                            )
                        except SystemExit as error:
                            pytest.fail(f"Probe CLI exited with status {error.code}")
                    else:
                        with speech_pool(observer_url, schema=schema) as writer:
                            # Deliberately discard the response after its database commit.
                            await observe_probe(probe, store, client, cleanup, writer)

                running = asyncio.create_task(first_run())
                try:
                    async with asyncio.timeout(6):
                        while not ledger.count("speech_realtime_session_closures"):
                            if running.done():
                                await running
                                pytest.fail("The probe returned before durable close")
                            await asyncio.sleep(0.02)
                    assert ledger.count("execution_stop_evidence") == 0
                    assert ledger.count(PCM_OBSERVATIONS) == 0
                    assert len(native_calls) == 1 and not running.done()
                    stop_native.set()
                    allow_retirement.set()
                    await asyncio.wait_for(asyncio.shield(running), timeout=12)
                finally:
                    stop_native.set()
                    allow_retirement.set()
                    if not running.done():
                        if not operator_only:
                            running.cancel()
                        await asyncio.gather(running, return_exceptions=True)

                with speech_pool(observer_url, schema=schema) as reopened:
                    if operator_only:
                        document = json.loads(capsys.readouterr().out)
                        assert document["pcm_samples"] == len(_CHUNK) // 2
                        assert document["pcm_sha256"] == "sha256:" + sha256(_CHUNK).hexdigest()
                        assert query_probe_observation(probe, reopened) is None
                        # A valid operator result still needs the independent writer's authority.
                        with (
                            pytest.raises(InsufficientPrivilege),
                            admission_pool.connection() as conn,
                        ):
                            conn.execute(
                                f"INSERT INTO {PCM_OBSERVATIONS} "
                                "(authorization_id,mode,submit_intent_id,evidence,evidence_digest,"
                                "recorded_at_us) VALUES (?,?,?,?,?,?)",
                                (
                                    probe.authorization_id,
                                    mode,
                                    document["submit_intent_id"],
                                    Jsonb(document),
                                    canonical_digest(document),
                                    document["budget_released_at_us"],
                                ),
                            )
                        with pytest.raises(RealtimePcmObservationUnknownError):
                            await observe_probe(probe, store, client, cleanup, reopened)
                        assert ledger.count(PCM_OBSERVATIONS) == 0
                    else:
                        observation_query = f"SELECT * FROM {PCM_OBSERVATIONS}"
                        records = db.admin.execute(observation_query).fetchall()
                        assert len(records) == 1
                        (recorded,) = records
                        replayed = await observe_probe(probe, store, client, cleanup, reopened)
                        assert query_probe_observation(probe, reopened) == replayed
                        assert (recorded["authorization_id"], recorded["mode"]) == (
                            probe.authorization_id,
                            mode,
                        )
                        assert recorded["submit_intent_id"] == replayed.submit_intent_id
                        assert recorded["evidence"] == asdict(replayed)
                        assert recorded["evidence_digest"] == canonical_digest(asdict(replayed))
                        assert recorded["recorded_at_us"] >= replayed.budget_released_at_us
                        assert replayed.pcm_samples == len(_CHUNK) // 2
                        assert replayed.pcm_sha256 == "sha256:" + sha256(_CHUNK).hexdigest()
                        assert db.admin.execute(observation_query).fetchall() == [recorded]
                        assert db.admin.execute(
                            "SELECT lease_state,budget_released_at_us FROM admission_leases "
                            "WHERE lease_id=%s",
                            (replayed.lease_id,),
                        ).fetchall() == [
                            {
                                "lease_state": "released",
                                "budget_released_at_us": replayed.budget_released_at_us,
                            }
                        ]
                        assert db.admin.execute(
                            "SELECT evidence_digest,observed_at_us FROM execution_stop_evidence "
                            "WHERE submit_intent_id=%s",
                            (replayed.submit_intent_id,),
                        ).fetchall() == [
                            {
                                "evidence_digest": replayed.stop_evidence_digest,
                                "observed_at_us": replayed.stopped_at_us,
                            }
                        ]
                assert len(native_calls) == 1
            assert ledger.count("speech_builtin_voice_probe_admissions") == 1
            assert ledger.count("gateway_realtime_stream_claims") == 1


async def test_private_probe_rejects_missing_scope_and_same_length_text_substitution(
    catalog: tuple[RealtimeTtsAdmission, _RealtimeLedger],
    probe_dsn: SecretStr,
    tmp_path: Path,
) -> None:
    setup, ledger = catalog
    auth = _authorization(setup, ledger, "full_pcm")
    probe = RealtimeQualificationProbe(auth, setup.recipe)
    db = setup.database
    scope = (probe.deployment_id, probe.session_id, probe.connection_id)
    intent = probe.create_intent()
    with speech_pool(probe_dsn.get_secret_value(), schema=db.schema) as pool:
        store = probe.session_store(pool)
        with pool.connection() as connection:
            role = connection.execute("SELECT current_user AS role").fetchone()
        assert role is not None
        table = sql.Identifier(db.schema, "speech_builtin_voice_source_approvals")
        identity = sql.Identifier(role["role"])
        verify_realtime_qualification_probe_role(pool, db.schema)
        db.admin.execute(sql.SQL("GRANT UPDATE (expires_at) ON {} TO {}").format(table, identity))
        try:
            with pytest.raises(
                ValueError, match=r"speech_builtin_voice_source_approvals\.expires_at"
            ):
                verify_realtime_qualification_probe_role(pool, db.schema)
        finally:
            db.admin.execute(
                sql.SQL("REVOKE UPDATE (expires_at) ON {} FROM {}").format(table, identity)
            )
        with pytest.raises(SessionRejectedError, match="policy_or_resource_disabled"):
            store.create(intent)
        assert ledger.count("speech_realtime_sessions") == 0
        assert ledger.count("admission_leases") == 0
        _issue(db, auth)
        wrong_installation = RealtimeQualificationProbe(
            auth | {"schema": "different_schema"}, setup.recipe
        )
        with pytest.raises(SessionRejectedError, match="policy_or_resource_disabled"):
            wrong_installation.session_store(pool).create(wrong_installation.create_intent())
        with pytest.raises(SessionRejectedError, match="policy_or_resource_disabled"):
            setup.store().create(intent)
        assert store.create(intent).session_id == probe.session_id
        with pytest.raises(SessionRejectedError, match="policy_or_resource_disabled"):
            store.reserve_connection(probe.deployment_id, probe.session_id, "different-connection")
        assert ledger.count("speech_builtin_voice_probe_admissions") == 0
        assert ledger.count("admission_leases") == 0
        original, consumed = store.reserve_probe_connection(*scope)
        assert consumed is True
        assert store.reserve_probe_connection(*scope) == (original, False)
        assert ledger.count("speech_builtin_voice_probe_admissions") == 1
        handoff = store.read_stream_handoff(*scope)

        async def forbidden_native(writer: asyncio.StreamWriter, request: NativeRequest) -> None:
            # If the gate admits an unauthorized unit, give it a valid response
            # so the negative check fails at the protocol and durable side effects.
            writer.write(_sse_response(request) + _speech_pcm(_CHUNK) + SPEECH_DONE)
            await writer.drain()

        async with (
            _native(forbidden_native) as (port, native_calls),
            _gateway_client(setup, tmp_path, port) as (client, _, _, _),
            client.open(handoff) as stream,
        ):
            with pytest.raises(GatewayRealtimeStreamError):
                async with client.open(handoff):
                    pytest.fail("The original handoff yielded two simultaneous consumers")
            altered = "X" + PROBE_TEXT[1:]
            assert altered != PROBE_TEXT and len(altered) == len(PROBE_TEXT)
            await stream.append_text(0, 0, altered)
            await stream.finish_text(1, len(PROBE_TEXT))
            append = await asyncio.wait_for(stream.receive_tts(), timeout=5)
            finish = await asyncio.wait_for(stream.receive_tts(), timeout=5)
            assert isinstance(append, dict) and append["type"] == "stream.error"
            assert append["error"]["code"] == "text_conflict"
            assert isinstance(finish, dict) and finish["type"] == "stream.error"
            assert finish["error"]["code"] == "text_gap"
            assert ledger.count("gateway_realtime_tts_text_events") == 0
            assert ledger.count("gateway_realtime_tts_units") == 0
        assert native_calls == []
        assert ledger.count("gateway_realtime_stream_claims") == 1
        assert ledger.count("speech_builtin_voice_probe_admissions") == 1

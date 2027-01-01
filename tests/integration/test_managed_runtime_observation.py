"""Managed TTS preparation over native controller TLS and production PostgreSQL."""

import asyncio
import hashlib
import json
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import httpx
import psycopg
import pytest
from fastapi import FastAPI
from psycopg.conninfo import make_conninfo
from pydantic import SecretStr
from speechnexus_contracts.runtime_http import validate_response
from tests.fake.kubernetes_cluster import NAMESPACE, FakeClock, api_for
from tests.fake.runtime_controller import TLS_COMMAND, TLS_HOST, TLS_PLAN, TLS_REQUEST
from tests.integration.test_production_runtime_intents import RuntimeDatabase
from tests.integration.test_production_runtime_intents import foundation as foundation
from tests.integration.test_production_runtime_intents import runtime_database as runtime_database
from tests.integration.test_realtime_public_stream_pg import _serve_tls
from tests.integration.test_realtime_tts_gateway_ws_pg import _write_private
from tests.integration.test_realtime_tts_stream_pg import _POLICY, _VOICE
from tests.integration.test_runtime_controller_client import held
from tests.integration.test_runtime_controller_client import tls_runtime as tls_runtime
from tests.support import runtime_controller_tls
from tests.support.execution_reader_database import reader_aware_database
from tests.support.execution_reader_database import (
    reader_query_database_url as reader_query_database_url,
)
from tests.support.runtime_controller_tls import TLSFiles, controller_server
from tests.support.runtime_controller_tls import controller_tls as controller_tls
from tests.unit.controller.test_kubernetes_runtime import (
    _NATIVE_WARMUP_BODY,
    _SYNTHETIC_CREDENTIALS,
    _native_warmup_template,
    _WarmupCluster,
    _WarmupEngine,
)
from tests.unit.controller.test_kubernetes_runtime import warmup_engine as warmup_engine

from speechnexus_backend.ops.managed_runtime_observation import (
    ManagedPrepareEvidence,
    main,
    observe_managed_prepare,
)
from speechnexus_backend.ops.managed_runtime_renewal import main as renew_main
from speechnexus_backend.ops.managed_runtime_renewal import renew_managed_readiness
from speechnexus_backend.speech.application.runtime_intents import RuntimeService
from speechnexus_backend.speech.domain.runtime_controller import ControllerObservation
from speechnexus_backend.speech.domain.runtime_intents import (
    CreateRuntimeIntent,
    RuntimeRecord,
    RuntimeResult,
)
from speechnexus_backend.speech.domain.runtime_observations import (
    ObserveRuntimeIntent,
    VerifiedRuntimeReadiness,
)
from speechnexus_backend.speech.infrastructure.admission_sql import _runtime
from speechnexus_backend.speech.infrastructure.effective_readiness import readiness_receipt_digest
from speechnexus_backend.speech.infrastructure.gateway_abort_intent_schema import (
    gateway_abort_grants,
    gateway_binding_barrier_grants,
)
from speechnexus_backend.speech.infrastructure.gateway_execution_client import (
    GatewayExecutionClient,
)
from speechnexus_backend.speech.infrastructure.postgres_pool import SpeechPool, speech_pool
from speechnexus_backend.speech.infrastructure.readiness_renewal import (
    PostgresReadinessRenewals,
    RenewalIntent,
)
from speechnexus_backend.speech.infrastructure.readiness_renewal_grants import (
    readiness_renewal_writer_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_session_fence_schema import (
    gateway_realtime_fence_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_tts_unit_schema import (
    gateway_realtime_tts_unit_grants,
)
from speechnexus_backend.speech.infrastructure.runtime_controller_http import (
    HttpRuntimeController,
    RuntimeControllerEndpoint,
)
from speechnexus_backend.speech.infrastructure.runtime_observation_codec import (
    decode_observation,
    readiness_from_document,
    readiness_to_document,
)
from speechnexus_backend.speech.infrastructure.runtime_observation_sql import (
    managed_runtime_prepare_grants,
)
from speechnexus_gateway.app import create_app as create_gateway
from speechnexus_gateway.settings import Settings as GatewaySettings
from speechnexus_node_controller.domain.intents import (
    RuntimeActionKind as NodeRuntimeAction,
)
from speechnexus_node_controller.domain.intents import (
    RuntimeInstanceIntent as NodeRuntimeIntent,
)
from speechnexus_node_controller.infrastructure.kubernetes_runtime import (
    KubernetesNodeRuntime,
    KubernetesRuntimeSettings,
)
from speechnexus_node_controller.infrastructure.native_evidence import (
    controller_artifact_digest,
    template_digest,
)
from speechnexus_node_controller.infrastructure.sqlite_intent_store import SqliteIntentStore

pytestmark = [
    pytest.mark.integration,
    pytest.mark.parametrize("database", ["postgresql"], indirect=True),
]
database = reader_aware_database

BATCH_BINDING = replace(TLS_REQUEST.binding, pool_id="tts-batch")
BATCH_PLAN = replace(
    TLS_PLAN, binding=BATCH_BINDING, service_class="batch", realtime_reserved_slots=0
)
BATCH_REQUEST = replace(TLS_REQUEST, binding=BATCH_BINDING)
BATCH_COMMAND = replace(TLS_COMMAND, request=BATCH_REQUEST, approved_plan=BATCH_PLAN)
WRONG_DIGEST = "sha256:" + "f" * 64
_PREVIEW_INSTANCE_ID = "instance-asr-preview"
_PREVIEW_MODEL = "synthetic-asr-preview"
_PREVIEW_KEY = "b" * 64


@dataclass(frozen=True)
class ManagedRuntime:
    database: RuntimeDatabase = field(repr=False)
    service: RuntimeService
    controller: HttpRuntimeController = field(repr=False)
    prepare: RuntimeRecord = field(repr=False)
    ready: ControllerObservation = field(repr=False)
    evidence: ManagedPrepareEvidence = field(repr=False)
    receipt: VerifiedRuntimeReadiness = field(repr=False)
    endpoint: RuntimeControllerEndpoint = field(repr=False)
    controller_ca_file: Path
    methods: list[str]
    node_store: SqliteIntentStore = field(repr=False)
    native_key: str = field(repr=False)
    served_model: str

    async def observe(
        self,
        evidence: ManagedPrepareEvidence,
        *,
        instance_version: int = 1,
        intent_version: int = 1,
    ) -> RuntimeResult:
        return await observe_managed_prepare(
            self.service,
            self.controller,
            identity=self.prepare.identity,
            request_digest=self.prepare.request_digest,
            instance_version=instance_version,
            intent_version=intent_version,
            owner_id=BATCH_COMMAND.owner_id,
            evidence=evidence,
            now_us=self.database.now,
        )


@pytest.fixture
async def managed_runtime(
    request: pytest.FixtureRequest,
    tls_runtime: RuntimeDatabase,
    controller_tls: TLSFiles,
    tmp_path: Path,
    warmup_engine: _WarmupEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[ManagedRuntime]:
    database = tls_runtime.foundation.database
    pool_id = getattr(request, "param", BATCH_BINDING.pool_id)
    binding = replace(TLS_REQUEST.binding, pool_id=pool_id)
    original_pool = TLS_REQUEST.binding.pool_id
    plan = (
        replace(BATCH_PLAN, binding=binding)
        if pool_id.endswith("-batch")
        else replace(TLS_PLAN, binding=binding, loading_policy="resident")
    )
    if pool_id != original_pool:
        database.query(
            "INSERT INTO resource_pools (pool_id, service_class, pool_state, owner_id, "
            "fencing_token, owner_expires_at_us, owner_state) "
            "SELECT %s, %s, pool_state, owner_id, fencing_token, "
            "owner_expires_at_us, owner_state FROM resource_pools WHERE pool_id = %s",
            (pool_id, plan.service_class, original_pool),
        )
    service = RuntimeService(tls_runtime.port)
    command = replace(
        TLS_COMMAND, request=replace(TLS_REQUEST, binding=binding), approved_plan=plan
    )
    created = service.create(command)
    assert created.outcome == "committed" and created.fact is not None
    original = created.fact.request

    asr = pool_id.startswith("asr-")
    template = replace(
        _native_warmup_template(tmp_path, warmup_engine),
        template_id=binding.approved_template_id,
        allowed_pool_ids=frozenset({pool_id}),
        variant_slot=None if asr else "synthetic-tts",
        container_memory_limit_bytes=TLS_PLAN.steady.values[0],
    )
    body = _NATIVE_WARMUP_BODY
    model = "synthetic-asr" if asr else "synthetic-tts"
    if asr:
        multipart = httpx.Request(
            "POST",
            "http://127.0.0.1",
            data={"model": model},
            files={"file": ("warmup.wav", b"synthetic warmup", "audio/wav")},
        )
        body = multipart.read()
        path = tmp_path / "asr-warmup.multipart"
        path.write_bytes(body)
        warmup = template.readiness.warmup
        assert warmup is not None
        template = replace(
            template,
            readiness=replace(
                template.readiness,
                warmup=replace(
                    warmup,
                    path="/v1/audio/transcriptions",
                    content_type=multipart.headers["Content-Type"],
                    body_path=str(path),
                    body_sha256="sha256:" + hashlib.sha256(body).hexdigest(),
                ),
            ),
        )
    # Use the approved template for the selected pool in the TLS controller.
    monkeypatch.setattr(runtime_controller_tls, "REQUEST", original)
    monkeypatch.setattr(runtime_controller_tls, "build_template", lambda **_: template)
    cluster = _WarmupCluster()
    api = api_for(tmp_path, cluster)
    clock = FakeClock()

    def runtime_factory(store: SqliteIntentStore) -> KubernetesNodeRuntime:
        return KubernetesNodeRuntime(
            api=api,
            node_id=binding.target_node_id,
            stop_checkpoints=store,
            engine_credentials=_SYNTHETIC_CREDENTIALS,
            settings=KubernetesRuntimeSettings(namespace=NAMESPACE),
            sleep=clock.sleep,
            monotonic=clock.monotonic,
        )

    key = _SYNTHETIC_CREDENTIALS.for_target(
        host_node_id=binding.target_node_id,
        gateway_id=binding.gateway_id,
        pool_id=pool_id,
        instance_id=original.instance_id,
        instance_generation=original.instance_generation,
        binding_revision_id=binding.binding_revision_id,
    )
    warmup = template.readiness.warmup
    assert warmup is not None
    expected_warmup = (
        warmup.path,
        f"Bearer {key}",
        warmup.content_type,
        body,
    )
    warmup_engine.reply = lambda: 200 if warmup_engine.requests[-1] == expected_warmup else 401

    with (
        closing(api),
        controller_server(
            tmp_path / "node", controller_tls, runtime_factory=runtime_factory
        ) as node,
    ):
        async with HttpRuntimeController(
            node.endpoint, timeout_seconds=2, ssl_context=node.tls.client_context()
        ) as controller:
            pending = await controller.submit(original)
            assert pending.observation.observed_instance_state == "warming_up"
            assert pending.observation.native_runtime_evidence is None
            await asyncio.to_thread(
                node.service.reconcile_instance, original.instance_id, original.instance_generation
            )
            ready = await controller.query(original)
            assert warmup_engine.requests == [expected_warmup, expected_warmup]
            assert ready.observation.observed_instance_state == "ready"
            assert ready.observation.native_runtime_evidence is not None

            # The external qualification fixture pins the committed plan and its
            # independently reviewed provenance. Node warmup grants no receipt.
            verified_at = tls_runtime.now()
            receipt = VerifiedRuntimeReadiness(
                binding,
                original.instance_id,
                original.instance_generation,
                original.fencing_token,
                plan.topology_digest,
                plan.qualification_digest,
                "sha256:" + "e" * 64,
                verified_at,
                verified_at + 60_000_000,
            )
            document = decode_observation(ready.original_document)
            evidence = ManagedPrepareEvidence(
                image_digest=template.image_digest,
                template_digest=template_digest(template),
                controller_artifact_digest=controller_artifact_digest(),
                observation_digest="sha256:"
                + hashlib.sha256(document.semantic_document.encode()).hexdigest(),
                readiness_document=readiness_to_document(receipt),
            )
            yield ManagedRuntime(
                tls_runtime,
                service,
                controller,
                created.fact,
                ready,
                evidence,
                receipt,
                node.endpoint,
                controller_tls.certificate,
                node.methods,
                node.store,
                key,
                model,
            )


@pytest.mark.parametrize("managed_runtime", ("tts-batch", "asr-batch"), indirect=True)
async def test_managed_ready_persists_first_receipt_once_and_releases_peak(
    managed_runtime: ManagedRuntime,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    runtime = managed_runtime
    request = runtime.prepare.request
    plan = runtime.prepare.approved_plan
    before = runtime.database.snapshot()
    assert held(runtime.database) == TLS_HOST.held.add(plan.peak).values

    health_only = json.loads(runtime.ready.original_document)
    del health_only["native_runtime_evidence"]
    document = decode_observation(json.dumps(health_only))

    async def query_health_only(*_args: object) -> ControllerObservation:
        return ControllerObservation(document.observation, document.document)

    with monkeypatch.context() as injected:
        injected.setattr(runtime.controller, "query", query_health_only)
        unproven = await runtime.observe(
            replace(
                runtime.evidence,
                observation_digest="sha256:"
                + hashlib.sha256(document.semantic_document.encode()).hexdigest(),
            )
        )
    assert (unproven.outcome, unproven.error_code) == ("rejected", "reconciliation_required")
    assert runtime.database.snapshot() == before

    wrong_receipt = replace(runtime.receipt, qualification_digest=WRONG_DIGEST)
    for invalid in (
        replace(runtime.evidence, observation_digest=WRONG_DIGEST),
        replace(runtime.evidence, template_digest=WRONG_DIGEST),
        replace(runtime.evidence, readiness_document=readiness_to_document(wrong_receipt)),
    ):
        rejected = await runtime.observe(invalid)
        assert (rejected.outcome, rejected.error_code) == ("rejected", "reconciliation_required")
        assert runtime.database.snapshot() == before

    conflict = await runtime.observe(runtime.evidence, instance_version=2)
    assert (conflict.outcome, conflict.error_code) == ("conflict", "version_conflict")
    assert runtime.database.snapshot() == before
    conflict = await runtime.observe(runtime.evidence, intent_version=2)
    assert (conflict.outcome, conflict.error_code) == ("conflict", "version_conflict")
    assert runtime.database.snapshot() == before

    foundation = runtime.database.foundation
    db = foundation.database
    monkeypatch.setenv(
        "SPEECHNEXUS_MANAGED_PREPARE_DATABASE_URL",
        make_conninfo(db.url, user=foundation.speech_role, password="synthetic_foundation_test"),
    )
    monkeypatch.setenv(
        "SPEECHNEXUS_MANAGED_PREPARE_CONTROLLER_TOKEN", runtime.endpoint.bearer_token
    )
    evidence_path = tmp_path / "approved-evidence.json"
    evidence_path.touch(mode=0o600, exist_ok=False)
    evidence_path.write_text(
        json.dumps(
            {
                "image_digest": runtime.evidence.image_digest,
                "template_digest": runtime.evidence.template_digest,
                "controller_artifact_digest": runtime.evidence.controller_artifact_digest,
                "observation_digest": runtime.evidence.observation_digest,
                "readiness": json.loads(runtime.evidence.readiness_document),
            }
        ),
        encoding="utf-8",
    )
    identity = runtime.prepare.identity
    query_args = [
        "--database-schema",
        db.schema,
        "--target-node-id",
        identity.target_node_id,
        "--intent-id",
        identity.intent_id,
        "--request-digest",
        runtime.prepare.request_digest,
    ]
    applied = await asyncio.to_thread(
        main,
        [
            *query_args,
            "--expected-instance-version",
            "1",
            "--expected-intent-version",
            "1",
            "--owner-id",
            BATCH_COMMAND.owner_id,
            "--evidence-file",
            str(evidence_path),
            "--controller-address",
            runtime.endpoint.address,
            "--controller-port",
            str(runtime.endpoint.port),
            "--controller-ca-file",
            str(runtime.controller_ca_file),
        ],
    )
    assert applied == 0
    assert json.loads(capsys.readouterr().out) == {
        "outcome": "committed",
        "intent_state": "succeeded",
        "has_recorded_readiness": True,
        "error_code": None,
        "recovery": "none",
    }
    committed = runtime.service.query(identity).fact
    assert committed is not None
    assert committed.request == runtime.prepare.request
    assert committed.request_digest == runtime.prepare.request_digest
    assert committed.observation_document == runtime.ready.original_document
    assert committed.readiness_document is not None
    assert readiness_from_document(committed.readiness_document) == runtime.receipt
    assert held(runtime.database) == TLS_HOST.held.add(plan.steady).values
    assert db.query(
        "SELECT instance_state, base_budget_kind FROM engine_instances WHERE instance_id = %s",
        (request.instance_id,),
    ) == [{"instance_state": "ready", "base_budget_kind": "steady"}]

    snapshot = runtime.database.snapshot()
    methods_before_replay = list(runtime.methods)
    replay = await runtime.observe(runtime.evidence)
    assert replay.outcome == "replayed" and replay.fact == committed
    later_receipt = replace(runtime.receipt, evidence_digest=WRONG_DIGEST)
    changed = await runtime.observe(
        replace(runtime.evidence, readiness_document=readiness_to_document(later_receipt))
    )
    assert (changed.outcome, changed.error_code) == ("conflict", "intent_conflict")
    assert runtime.database.snapshot() == snapshot
    assert runtime.methods == methods_before_replay
    assert runtime.methods[0] == "POST"
    assert set(runtime.methods[1:]) == {"GET"}

    assert await asyncio.to_thread(main, [*query_args, "--query-only"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "outcome": "replayed",
        "intent_state": "succeeded",
        "instance_version": 2,
        "intent_version": 2,
        "has_recorded_readiness": True,
        "error_code": None,
        "recovery": "none",
    }
    assert runtime.database.snapshot() == snapshot


async def test_native_continuity_route_keeps_first_receipt_and_refuses_drift_and_stop(
    managed_runtime: ManagedRuntime, warmup_engine: _WarmupEngine, controller_tls: TLSFiles
) -> None:
    runtime = managed_runtime
    committed = await runtime.observe(runtime.evidence)
    assert committed.outcome == "committed"
    snapshot = runtime.database.snapshot()
    request = runtime.prepare.request
    record = runtime.node_store.get(request.intent_id)
    assert record is not None and record.native_runtime_identity is not None
    original = json.loads(runtime.ready.original_document)
    path = (
        f"/internal/v1/nodes/{request.binding.target_node_id}/instance-intents/"
        f"{request.intent_id}/continuity-observation"
    )
    headers = {"Authorization": f"Bearer {runtime.endpoint.bearer_token}"}
    async with httpx.AsyncClient(
        base_url=runtime.endpoint.base_url,
        verify=controller_tls.client_context(),
        trust_env=False,
        timeout=5,
    ) as client:
        assert (await client.get(path)).status_code == 401
        proof = await client.get(path, headers=headers)
        assert proof.status_code == 200, proof.text
        assert proof.headers["cache-control"] == "no-store"
        validate_response(
            "getRuntimeContinuityObservation",
            200,
            {"headers": dict(proof.headers), "body": proof.json()},
        )
        assert proof.json()["observation"] == original
        assert proof.json()["served_model"] == "synthetic-tts"
        assert proof.json()["verified_at"] > original["native_runtime_evidence"]["observed_at"]
        assert record.native_runtime_identity.sandbox_id not in proof.text
        assert record.native_runtime_identity.container_id not in proof.text
        assert len(warmup_engine.model_reads) == 1
        warmup_engine.model_reply = lambda: (
            200,
            b'{"object":"list","data":[{"object":"model","id":"wrong-model"}]}',
        )
        refused = await client.get(path, headers=headers)
        assert refused.status_code == 503
        assert refused.json()["error"]["code"] == "runtime_controller_unavailable"
        assert runtime.node_store.get(request.intent_id) == record
        assert runtime.database.snapshot() == snapshot
        assert len(warmup_engine.requests) == 2
        assert len(warmup_engine.model_reads) == 2

        # An accepted but unobserved stop prevents another probe, even if the
        # process is still physically running and its catalog would answer.
        stop = replace(
            record.request,
            intent_id="runtime-continuity-pending-stop",
            action=NodeRuntimeAction.STOP,
            fencing_token=record.request.fencing_token + 1,
        )
        runtime.node_store.add(
            NodeRuntimeIntent(
                request=stop, created_at=record.updated_at, updated_at=record.updated_at
            )
        )
        fenced = await client.get(path, headers=headers)
        assert fenced.status_code == 409
        assert fenced.json()["error"]["code"] == "intent_conflict"
        assert len(warmup_engine.model_reads) == 2
        assert runtime.node_store.get(request.intent_id) == record


@contextmanager
def _observer_login(
    runtime: ManagedRuntime,
    suffix: str,
    grants: Callable[[str, str], tuple[str, ...]],
) -> Iterator[str]:
    db = runtime.database.foundation.database
    role = db.schema + suffix
    db.query(f"CREATE ROLE \"{role}\" LOGIN NOINHERIT PASSWORD 'synthetic_readiness_test'")
    try:
        for statement in grants(db.schema, role):
            db.query(statement)
        yield make_conninfo(db.url, user=role, password="synthetic_readiness_test")
    finally:
        db.query(f'DROP OWNED BY "{role}"')
        db.query(f'DROP ROLE "{role}"')


@contextmanager
def _renewal_store(
    runtime: ManagedRuntime,
) -> Iterator[tuple[PostgresReadinessRenewals, SpeechPool]]:
    schema = runtime.database.foundation.database.schema
    with (
        _observer_login(runtime, "_managed_renewal", readiness_renewal_writer_grants) as dsn,
        closing(speech_pool(dsn, schema=schema, max_size=2)) as pool,
    ):
        pool.open()
        yield PostgresReadinessRenewals(pool), pool


def _renewal_intent(
    runtime: ManagedRuntime, receipt: VerifiedRuntimeReadiness, renewal_id: str
) -> RenewalIntent:
    return RenewalIntent(
        runtime.prepare.identity,
        renewal_id,
        BATCH_COMMAND.owner_id,
        runtime.prepare.request_digest,
        readiness_receipt_digest(receipt),
    )


def _gateway_evidence(*, generation: int | None = None) -> dict[str, object]:
    return {
        "pool_id": BATCH_BINDING.pool_id,
        "target_node_id": BATCH_BINDING.target_node_id,
        "gateway_id": BATCH_BINDING.gateway_id,
        "instance_id": BATCH_REQUEST.instance_id,
        "instance_generation": generation or BATCH_REQUEST.instance_generation,
        "binding_revision_id": BATCH_BINDING.binding_revision_id,
        "served_model": "synthetic-tts",
        "verified_at": datetime.now(UTC).isoformat(),
        "proof_kind": "vllm_gateway_model_directory_v1",
    }


def _projected_readiness(runtime: ManagedRuntime) -> VerifiedRuntimeReadiness:
    db = runtime.database.foundation.database
    parameters = runtime.prepare.request.instance_id, runtime.prepare.request.instance_generation
    rows = db.query(
        "SELECT * FROM engine_instances WHERE instance_id = %s AND instance_generation = %s",
        parameters,
    )
    head = db.query("SELECT * FROM runtime_instance_heads WHERE instance_id = %s", parameters[:1])[
        0
    ]
    assert runtime.database.pool is not None
    intent = db.query(
        "SELECT * FROM runtime_instance_intents WHERE target_node_id = %s AND intent_id = %s",
        (runtime.prepare.identity.target_node_id, runtime.prepare.identity.intent_id),
    )[0]
    with runtime.database.pool.connection() as connection, connection.cursor() as cursor:
        projected = _runtime(cursor, rows[0], head, intent)
    return projected.readiness


def _realtime_gateway(
    runtime: ManagedRuntime,
    reader: SecretStr,
    engine_port: int,
    directory: Path,
    *,
    generation: int,
    with_preview: bool = False,
) -> FastAPI:
    foundation = runtime.database.foundation
    db = foundation.database
    request = runtime.prepare.request
    binding = request.binding
    directory.mkdir()
    target = {
        "host_node_id": binding.target_node_id,
        "pool_id": binding.pool_id,
        "gateway_id": binding.gateway_id,
        "instance_id": request.instance_id,
        "instance_generation": generation,
        "binding_revision_id": binding.binding_revision_id,
    }
    descriptor = {
        "protocol": "vllm_api_key_v1",
        "target": target,
        "address": "127.0.0.1",
        "port": engine_port,
        "served_model": runtime.served_model,
        "bearer_token": runtime.native_key,
    }
    endpoint = _write_private(directory / "endpoint.json", descriptor)
    preview_endpoint = None
    if with_preview:
        assert binding.pool_id == "asr-realtime"
        preview_endpoint = _write_private(
            directory / "preview-endpoint.json",
            descriptor
            | {
                "target": target | {"instance_id": _PREVIEW_INSTANCE_ID},
                "served_model": _PREVIEW_MODEL,
                "bearer_token": _PREVIEW_KEY,
            },
        )
    config = None
    if binding.pool_id == "tts-realtime":
        config = _write_private(
            directory / "tts.json",
            {
                "protocol": "realtime_tts_v1",
                "controlled_endpoint_file": str(endpoint),
                "tts_policy": asdict(_POLICY),
                "builtin_voice_binding": asdict(_VOICE),
            },
        )
    return create_gateway(
        settings=GatewaySettings(
            control_database_url=SecretStr(
                make_conninfo(
                    db.url,
                    user=foundation.gateway_role,
                    password="synthetic_foundation_test",
                )
            ),
            control_query_database_url=reader,
            control_schema=db.schema,
            node_id=binding.target_node_id,
            gateway_id=binding.gateway_id,
            component_token=SecretStr("synthetic-managed-readiness-gateway"),
            ingress_lock_directory=directory,
            realtime_asr_endpoint_file=endpoint if config is None else None,
            realtime_asr_preview_endpoint_file=preview_endpoint,
            realtime_tts_config_file=config,
        )
    )


@pytest.mark.parametrize("managed_runtime", ["asr-realtime", "tts-realtime"], indirect=True)
async def test_realtime_readiness_requires_the_running_gateway_and_renews_original(
    managed_runtime: ManagedRuntime,
    reader_query_database_url: SecretStr,
    controller_tls: TLSFiles,
    warmup_engine: _WarmupEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    runtime = managed_runtime
    foundation = runtime.database.foundation
    db = foundation.database
    request = runtime.prepare.request
    role = foundation.gateway_role
    for statement in (
        *gateway_binding_barrier_grants(db.schema, role),
        *gateway_abort_grants(db.schema, role),
        *gateway_realtime_fence_grants(db.schema, role),
    ):
        db.query(statement)
    if request.binding.pool_id == "tts-realtime":
        for statement in gateway_realtime_tts_unit_grants(db.schema, role):
            db.query(statement)
    monkeypatch.setenv("SPEECHNEXUS_ENGINE_ALLOWED_ADDRESSES", "127.0.0.1")
    monkeypatch.setenv(
        "SPEECHNEXUS_MANAGED_RENEWAL_GATEWAY_TOKEN", "synthetic-managed-readiness-gateway"
    )
    monkeypatch.setenv(
        "SPEECHNEXUS_MANAGED_PREPARE_CONTROLLER_TOKEN", runtime.endpoint.bearer_token
    )
    document = asdict(runtime.evidence)
    document["readiness"] = json.loads(document.pop("readiness_document"))
    evidence = _write_private(tmp_path / "first-receipt.json", document)
    identity = [
        "--database-schema",
        db.schema,
        "--target-node-id",
        runtime.prepare.identity.target_node_id,
        "--intent-id",
        runtime.prepare.identity.intent_id,
        "--request-digest",
        runtime.prepare.request_digest,
    ]
    network = [
        "--controller-address",
        runtime.endpoint.address,
        "--controller-port",
        str(runtime.endpoint.port),
        "--controller-ca-file",
        str(runtime.controller_ca_file),
        "--gateway-ca-file",
        str(controller_tls.certificate),
    ]
    prepare = [
        *identity,
        "--owner-id",
        runtime.prepare.creator_id,
        "--expected-instance-version",
        "1",
        "--expected-intent-version",
        "1",
        "--evidence-file",
        str(evidence),
    ]
    scheduled = [
        "--database-schema",
        db.schema,
        "--target-node-id",
        runtime.prepare.identity.target_node_id,
        "--current-instance-id",
        request.instance_id,
    ]
    path = f"/internal/v1/realtime-readiness-observation/{request.binding.pool_id}"

    def catalogue(model: str) -> bytes:
        return json.dumps({"object": "list", "data": [{"object": "model", "id": model}]}).encode()

    def model_reply() -> tuple[int, bytes]:
        authorization = warmup_engine.model_reads[-1][1]
        if authorization == f"Bearer {runtime.native_key}":
            return 200, catalogue(runtime.served_model)
        if authorization == f"Bearer {_PREVIEW_KEY}":
            return 200, catalogue(_PREVIEW_MODEL)
        return 401, b"{}"

    retirement_mode = "private"

    def retirement_reply(path: str, authorization: str | None) -> tuple[int, bytes]:
        if retirement_mode != "public" and authorization != f"Bearer {runtime.native_key}":
            return 401, b'{"error":"Unauthorized"}'
        if retirement_mode == "missing":
            return 404, b"{}"
        request_id = path.split("/")[-2]
        return 200, json.dumps({"request_id": request_id, "retired": None}).encode()

    if request.binding.pool_id == "tts-realtime":
        warmup_engine.retirement_reply = retirement_reply
    warmup_engine.model_reply = model_reply
    original = runtime.database.snapshot()
    with (
        _observer_login(runtime, "_managed_prepare", managed_runtime_prepare_grants) as prepare_dsn,
        _observer_login(
            runtime, "_managed_renewal", readiness_renewal_writer_grants
        ) as renewal_dsn,
    ):
        monkeypatch.setenv("SPEECHNEXUS_MANAGED_PREPARE_DATABASE_URL", prepare_dsn)
        monkeypatch.setenv("SPEECHNEXUS_MANAGED_RENEWAL_DATABASE_URL", renewal_dsn)
        assert await asyncio.to_thread(main, [*identity, "--query-only"]) == 0
        pending = json.loads(capsys.readouterr().out)
        assert (pending["instance_version"], pending["intent_version"]) == (1, 1)

        wrong = _realtime_gateway(
            runtime,
            reader_query_database_url,
            warmup_engine.port,
            tmp_path / "wrong-gateway",
            generation=request.instance_generation + 1,
        )
        with _serve_tls(lambda _: wrong, controller_tls) as url:
            assert await asyncio.to_thread(main, [*prepare, *network, "--gateway-url", url]) == 3
            assert json.loads(capsys.readouterr().out)["error_code"] == "reconciliation_required"
        assert warmup_engine.model_reads[-3:] == [
            ("/v1/models", f"Bearer {runtime.native_key}"),
            ("/v1/models", None),
            ("/v1/models", f"Bearer {runtime.native_key}"),
        ]
        assert runtime.database.snapshot() == original

        gateway = _realtime_gateway(
            runtime,
            reader_query_database_url,
            warmup_engine.port,
            tmp_path / "serving-gateway",
            generation=request.instance_generation,
            with_preview=request.binding.pool_id == "asr-realtime",
        )
        with _serve_tls(lambda _: gateway, controller_tls) as url:
            async with httpx.AsyncClient(
                base_url=url, verify=controller_tls.client_context(), trust_env=False
            ) as client:
                assert (await client.get(path)).status_code == 401
                headers = {"Authorization": "Bearer synthetic-managed-readiness-gateway"}
                before_selection = list(warmup_engine.model_reads)
                if request.binding.pool_id == "asr-realtime":
                    assert (await client.get(path, headers=headers)).status_code == 503
                    unknown = await client.get(
                        path, headers=headers, params={"instance_id": "missing-instance"}
                    )
                    assert unknown.status_code == 503
                    invalid = await client.get(path, headers=headers, params={"instance_id": "a"})
                    assert invalid.status_code == 422
                    assert warmup_engine.model_reads == before_selection
                    preview = await client.get(
                        path, headers=headers, params={"instance_id": _PREVIEW_INSTANCE_ID}
                    )
                    assert preview.status_code == 200
                    assert preview.headers["cache-control"] == "no-store"
                    assert preview.json()["instance_id"] == _PREVIEW_INSTANCE_ID
                    assert preview.json()["served_model"] == _PREVIEW_MODEL
                    assert warmup_engine.model_reads[len(before_selection) :] == [
                        ("/v1/models", None),
                        ("/v1/models", f"Bearer {_PREVIEW_KEY}"),
                    ]
                else:
                    single = await client.get(path, headers=headers)
                    assert single.status_code == 200
                    assert single.json()["instance_id"] == request.instance_id
            warmup_engine.model_reply = lambda: (200, catalogue(runtime.served_model))
            assert await asyncio.to_thread(main, [*prepare, *network, "--gateway-url", url]) == 3
            assert json.loads(capsys.readouterr().out)["error_code"] == "reconciliation_required"
            assert runtime.database.snapshot() == original
            warmup_engine.model_reply = model_reply
            network_args = [*network, "--gateway-url", url]
            if request.binding.pool_id == "tts-realtime":
                for unavailable_mode in ("missing", "public"):
                    retirement_mode = unavailable_mode
                    assert await asyncio.to_thread(main, [*prepare, *network_args]) == 3
                    rejected = json.loads(capsys.readouterr().out)
                    assert rejected["error_code"] == "reconciliation_required"
                    assert runtime.database.snapshot() == original
                retirement_mode = "private"
            assert await asyncio.to_thread(main, [*prepare, *network_args]) == 0
            assert json.loads(capsys.readouterr().out)["outcome"] == "committed"
            assert _projected_readiness(runtime) == runtime.receipt
            assert held(runtime.database) == TLS_HOST.held.add(TLS_PLAN.steady).values
            prepared = runtime.database.snapshot()
            pool_id = request.binding.pool_id
            other_pool = "asr-realtime" if pool_id == "tts-realtime" else "tts-realtime"
            calls = list(runtime.methods)
            model_reads = list(warmup_engine.model_reads)
            assert (
                await asyncio.to_thread(
                    renew_main, [*scheduled, "--pool-id", other_pool, *network_args]
                )
                == 3
            )
            assert json.loads(capsys.readouterr().out) == {
                "outcome": "rejected",
                "error_code": "reconciliation_required",
            }
            assert runtime.methods == calls and warmup_engine.model_reads == model_reads
            assert db.query("SELECT renewal_id FROM engine_readiness_renewals") == []

            renew = [*scheduled, "--pool-id", pool_id, *network_args]
            if pool_id == "tts-realtime":
                retirement_mode = "missing"
                assert await asyncio.to_thread(renew_main, renew) == 3
                rejected = json.loads(capsys.readouterr().out)
                assert rejected["error_code"] == "readiness_unobserved"
                assert db.query("SELECT renewal_id FROM engine_readiness_renewals") == []
                assert runtime.database.snapshot() == prepared
                retirement_mode = "private"
            assert await asyncio.to_thread(renew_main, renew) == 0
            renewed = json.loads(capsys.readouterr().out)
            assert (renewed["outcome"], renewed["renewal_seq"]) == ("committed", 1)
            assert renewed["expires_at_us"] > runtime.receipt.expires_at_us
            assert runtime.database.snapshot() == prepared
            predecessor = readiness_receipt_digest(runtime.receipt)
            assert renewed["renewal_id"] == "scheduled-" + predecessor.removeprefix("sha256:")
            assert db.query(
                "SELECT initial_prepare_intent_id, previous_receipt_digest "
                "FROM engine_readiness_renewals"
            ) == [
                {
                    "initial_prepare_intent_id": runtime.prepare.identity.intent_id,
                    "previous_receipt_digest": predecessor,
                }
            ]
            calls = list(runtime.methods)
            model_reads = list(warmup_engine.model_reads)
            assert await asyncio.to_thread(renew_main, renew) == 0
            assert json.loads(capsys.readouterr().out) == {
                "outcome": "fresh",
                "expires_at_us": renewed["expires_at_us"],
            }
            assert runtime.methods == calls and warmup_engine.model_reads == model_reads
        effective = _projected_readiness(runtime)
        assert effective.expires_at_us == renewed["expires_at_us"]
        assert effective.qualification_digest == runtime.receipt.qualification_digest
        calls = list(runtime.methods)
        assert (
            await asyncio.to_thread(
                renew_main,
                [
                    *identity,
                    "--owner-id",
                    runtime.prepare.creator_id,
                    "--previous-receipt-digest",
                    predecessor,
                    "--renewal-id",
                    renewed["renewal_id"],
                    "--query-only",
                ],
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out)["outcome"] == "replayed"
        assert runtime.methods == calls


async def test_expired_managed_readiness_renews_with_original_budget_and_replay(
    managed_runtime: ManagedRuntime,
) -> None:
    runtime = managed_runtime
    original_receipt = replace(runtime.receipt, expires_at_us=runtime.database.now() + 800_000)
    recorded = await runtime.observe(
        replace(runtime.evidence, readiness_document=readiness_to_document(original_receipt))
    )
    assert recorded.outcome == "committed"
    db = runtime.database.foundation.database
    remaining = (original_receipt.expires_at_us - runtime.database.now()) / 1_000_000
    await asyncio.sleep(max(0, remaining) + 0.005)
    assert _projected_readiness(runtime).expiry_state(runtime.database.now()) == "expired"
    first_facts = runtime.database.snapshot()
    request_methods: list[str] = []
    fault: str | None = "generation"

    def gateway(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/internal/v1/tts-readiness-observation"
        assert request.headers["Authorization"] == "Bearer synthetic-renewal-gateway"
        request_methods.append(request.method)
        generation = BATCH_REQUEST.instance_generation + 1 if fault == "generation" else None
        observed = _gateway_evidence(generation=generation)
        if fault == "model":
            observed["served_model"] = "another-model"
        return httpx.Response(200, json=observed, headers={"Cache-Control": "no-store"})

    async with GatewayExecutionClient(
        base_url="http://127.0.0.1:8010",
        credential=SecretStr("synthetic-renewal-gateway"),
        timeout_seconds=2,
        max_retries=0,
        backoff_seconds=0,
        _transport=httpx.MockTransport(gateway),
    ) as client:
        with _renewal_store(runtime) as (store, pool):
            intent = _renewal_intent(runtime, original_receipt, "runtime-renew-first")
            refused = await renew_managed_readiness(
                runtime.service, store, intent, runtime.controller, client
            )
            assert refused.error_code == "reconciliation_required"
            assert store.query(intent).outcome == "absent"
            assert _projected_readiness(runtime).expiry_state(runtime.database.now()) == "expired"
            fault = "model"
            wrong_model = await renew_managed_readiness(
                runtime.service, store, intent, runtime.controller, client
            )
            assert wrong_model.error_code == "reconciliation_required"
            assert store.query(intent).outcome == "absent"
            fault = None
            renewed = await renew_managed_readiness(
                runtime.service, store, intent, runtime.controller, client
            )
            assert renewed.outcome == "committed"
            assert renewed.renewal is not None and renewed.renewal.sequence == 1
            assert _projected_readiness(runtime) == renewed.renewal.receipt
            assert _projected_readiness(runtime).expiry_state(runtime.database.now()) == "valid"
            persisted = db.query("SELECT * FROM engine_readiness_renewals")
            assert len(persisted) == 1
            assert persisted[0]["previous_receipt_digest"] == readiness_receipt_digest(
                original_receipt
            )
            command = json.loads(persisted[0]["request_document"])
            assert command["node"]["observation"] == json.loads(runtime.ready.original_document)
            assert command["gateway"]["served_model"] == "synthetic-tts"
            assert runtime.database.snapshot() == first_facts
            assert runtime.service.query(runtime.prepare.identity).fact == recorded.fact

            replay = await renew_managed_readiness(
                runtime.service, store, intent, runtime.controller, client
            )
            assert replay.outcome == "replayed" and replay.renewal == renewed.renewal
            assert request_methods == ["GET", "GET", "GET"]
            next_intent = _renewal_intent(runtime, renewed.renewal.receipt, "runtime-renew-second")
            latest = await renew_managed_readiness(
                runtime.service, store, next_intent, runtime.controller, client
            )
            assert latest.outcome == "committed"
            assert latest.renewal is not None and latest.renewal.sequence == 2
            assert _projected_readiness(runtime) == latest.renewal.receipt
            assert (
                await renew_managed_readiness(
                    runtime.service, store, intent, runtime.controller, client
                )
            ).renewal == renewed.renewal
            assert request_methods == ["GET", "GET", "GET", "GET"]
            assert runtime.database.snapshot() == first_facts
            reused = replace(intent, owner_id="another-runtime-owner")
            assert store.query(reused).error_code == "intent_conflict"
            assert (
                store.query(intent, request_digest="sha256:" + "f" * 64).error_code
                == "intent_conflict"
            )
            assert store.query(replace(intent, renewal_id="runtime-renew-next")).outcome == "absent"
            for forbidden in (
                "UPDATE engine_readiness_renewals SET renewal_seq = 200",
                "DELETE FROM engine_readiness_renewals",
                "UPDATE engine_instances SET ready_at_us = 1",
            ):
                with pytest.raises(psycopg.errors.InsufficientPrivilege), pool.connection() as conn:
                    conn.execute(forbidden)


async def test_managed_renewal_refuses_late_capable_proof_after_stop_authority(
    managed_runtime: ManagedRuntime,
) -> None:
    runtime = managed_runtime
    recorded = await runtime.observe(runtime.evidence)
    assert recorded.outcome == "committed"
    first = runtime.prepare.request
    proof = await runtime.controller.query_native_continuity(first, runtime.ready)
    gateway = json.dumps(_gateway_evidence())
    db = runtime.database.foundation.database
    version = db.query(
        "SELECT version FROM runtime_instance_heads WHERE instance_id = %s",
        (first.instance_id,),
    )[0]["version"]
    stop = replace(first, intent_id="runtime-renewal-stopped", action="stop")
    stopped = runtime.service.create(
        CreateRuntimeIntent(stop, version, None, BATCH_COMMAND.owner_id)
    )
    assert stopped.outcome == "committed", stopped
    after_stop = runtime.database.snapshot()
    with _renewal_store(runtime) as (store, _):
        intent = _renewal_intent(runtime, runtime.receipt, "runtime-renew-late")
        late = store.commit(intent, node_document=proof.original_document, gateway_document=gateway)
        assert late.error_code == "reconciliation_required"
        assert store.query(intent).outcome == "absent"
    assert runtime.database.snapshot() == after_stop


async def test_two_managed_renewals_contend_for_one_predecessor(
    managed_runtime: ManagedRuntime,
) -> None:
    runtime = managed_runtime
    recorded = await runtime.observe(runtime.evidence)
    assert recorded.outcome == "committed"
    proof = await runtime.controller.query_native_continuity(runtime.prepare.request, runtime.ready)
    gateway = json.dumps(_gateway_evidence())
    db = runtime.database.foundation.database
    original = runtime.database.snapshot()

    def wait_for_both() -> None:
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            waiters = db.query(
                "SELECT count(*) AS n FROM pg_stat_activity WHERE usename = %s "
                "AND cardinality(pg_blocking_pids(pid)) > 0",
                (db.schema + "_managed_renewal",),
            )
            if waiters[0]["n"] == 2:
                return
            time.sleep(0.01)
        pytest.fail("Both renewal writes must wait on the actual PostgreSQL pool lock")

    with _renewal_store(runtime) as (store, _), closing(db.blocker()) as blocker:
        blocker.execute("SELECT * FROM resource_pools WHERE pool_id = ? FOR UPDATE", ("tts-batch",))
        tasks = [
            asyncio.create_task(
                asyncio.to_thread(
                    store.commit,
                    _renewal_intent(runtime, runtime.receipt, key),
                    node_document=proof.original_document,
                    gateway_document=gateway,
                )
            )
            for key in ("runtime-renewal-race-alpha", "runtime-renewal-race-bravo")
        ]
        try:
            await asyncio.to_thread(wait_for_both)
        finally:
            blocker.rollback()
            results = await asyncio.gather(*tasks)
    assert sorted(result.outcome for result in results) == ["committed", "rejected"]
    assert [result.error_code for result in results if result.outcome == "rejected"] == [
        "version_conflict"
    ]
    assert db.query("SELECT renewal_seq FROM engine_readiness_renewals") == [{"renewal_seq": 1}]
    assert runtime.database.snapshot() == original


async def test_managed_renewal_reads_same_id_after_real_commit_and_lost_ack(
    managed_runtime: ManagedRuntime,
) -> None:
    runtime = managed_runtime
    assert (await runtime.observe(runtime.evidence)).outcome == "committed"
    node = await runtime.controller.query_native_continuity(runtime.prepare.request, runtime.ready)
    gateway = json.dumps(_gateway_evidence())
    intent = _renewal_intent(runtime, runtime.receipt, "runtime-renewal-lost-ack")
    db = runtime.database.foundation.database
    with _renewal_store(runtime) as (store, pool):

        class DropCommitReply:
            failed = False
            transactions = 0

            @contextmanager
            def connection(self, *, timeout: float) -> Iterator[Any]:
                self.transactions += 1
                with pool.connection(timeout=timeout) as conn:
                    yield conn
                if not self.failed:
                    self.failed = True
                    # Verify that PostgreSQL committed before simulating a lost reply.
                    assert db.query("SELECT renewal_id FROM engine_readiness_renewals") == [
                        {"renewal_id": intent.renewal_id}
                    ]
                    raise psycopg.OperationalError("synthetic lost commit acknowledgement")

        broken_pool = DropCommitReply()
        adapter = PostgresReadinessRenewals(cast(SpeechPool, broken_pool))
        result = adapter.commit(
            intent, node_document=node.original_document, gateway_document=gateway
        )
        assert broken_pool.transactions == 2
        assert result.outcome == "replayed" and result.renewal is not None
        assert store.query(intent) == result


async def test_managed_ready_cannot_cross_the_pending_stop(managed_runtime: ManagedRuntime) -> None:
    runtime = managed_runtime
    db = runtime.database.foundation.database
    new_fence = runtime.prepare.request.fencing_token + 1
    db.query(
        "UPDATE resource_pools SET fencing_token = %s, owner_state = 'reconciling_takeover' "
        "WHERE pool_id = %s",
        (new_fence, BATCH_BINDING.pool_id),
    )
    # The new fence records the old READY as terminal controller evidence, while
    # quarantine holds the entire old budget and the old epoch receives no receipt.
    superseded = runtime.service.observe(
        ObserveRuntimeIntent(
            runtime.ready.observation,
            1,
            1,
            BATCH_COMMAND.owner_id,
            runtime.ready.original_document,
        )
    )
    assert superseded.outcome == "committed" and superseded.fact is not None
    assert superseded.fact.intent_state == "succeeded"
    assert superseded.fact.readiness_document is None
    head = db.query(
        "SELECT version FROM runtime_instance_heads WHERE instance_id = %s",
        (BATCH_REQUEST.instance_id,),
    )[0]
    stop = replace(
        runtime.prepare.request,
        intent_id="runtime-managed-stop",
        action="stop",
        fencing_token=new_fence,
    )
    result = runtime.service.create(
        CreateRuntimeIntent(stop, head["version"], None, BATCH_COMMAND.owner_id)
    )
    assert result.outcome == "committed" and result.fact is not None, result
    assert result.fact.intent_state == "pending"
    instance = db.query(
        "SELECT version FROM engine_instances WHERE instance_id = %s AND instance_generation = %s",
        (BATCH_REQUEST.instance_id, BATCH_REQUEST.instance_generation),
    )[0]
    original = runtime.service.query(runtime.prepare.identity).fact
    assert original == superseded.fact

    snapshot = runtime.database.snapshot()
    refused = await runtime.observe(
        runtime.evidence,
        instance_version=instance["version"],
        intent_version=superseded.fact.version,
    )
    assert (refused.outcome, refused.error_code) == ("rejected", "reconciliation_required")
    assert runtime.database.snapshot() == snapshot
    assert held(runtime.database) == TLS_HOST.held.values
    assert db.query(
        "SELECT base_budget_kind FROM engine_instances WHERE instance_id = %s",
        (BATCH_REQUEST.instance_id,),
    ) == [{"base_budget_kind": "q_peak"}]
    assert db.query(
        "SELECT readiness_document FROM runtime_instance_intents WHERE intent_id = %s",
        (BATCH_REQUEST.intent_id,),
    ) == [{"readiness_document": None}]
    assert runtime.methods[0] == "POST"
    assert set(runtime.methods[1:]) == {"GET"}

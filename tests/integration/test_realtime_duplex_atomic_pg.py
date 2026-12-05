"""Reserve both lanes of an explicitly approved duplex session in PostgreSQL."""

from __future__ import annotations

import json
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from psycopg import sql
from psycopg.errors import LockNotAvailable
from psycopg.rows import dict_row
from tests.fake.runtime_intents import COMMAND, HOST, PLAN, REQUEST
from tests.integration.test_realtime_session_admission_pg import _wait_for_blocker
from tests.integration.test_realtime_sessions_http_pg import (
    _BINDING,
    _DIGEST,
    _PROFILE,
    _seed_reviewed_catalogue,
)
from tests.integration.test_realtime_tts_public_admission_pg import RealtimeTtsAdmission, _dsn
from tests.integration.test_realtime_tts_public_admission_pg import database as database
from tests.integration.test_realtime_tts_public_admission_pg import (
    realtime_tts_admission as realtime_tts_admission,
)
from tests.support.portable_pg import connect as portable_pg_connect

from speechnexus_backend.speech.application.profile_documents import encode_document
from speechnexus_backend.speech.domain.configuration import document_digest
from speechnexus_backend.speech.domain.public_jobs import canonical_digest
from speechnexus_backend.speech.domain.realtime_sessions import (
    RealtimeTtsSlotWaitingError,
    SessionConflictError,
    SessionCreateIntent,
    SessionNotFoundError,
    SessionRejectedError,
    deferred_tts_connection_id,
)
from speechnexus_backend.speech.domain.runtime_intents import ApprovedRuntimePlan
from speechnexus_backend.speech.domain.runtime_observations import (
    ObserveRuntimeIntent,
    VerifiedRuntimeReadiness,
)
from speechnexus_backend.speech.infrastructure.coordination_grants import DIMENSIONS
from speechnexus_backend.speech.infrastructure.postgres_pool import speech_pool
from speechnexus_backend.speech.infrastructure.realtime_admission_facts_postgres import (
    PostgresRealtimeAdmissionPlanner,
)
from speechnexus_backend.speech.infrastructure.realtime_admission_recipe import (
    ApprovedRealtimeDuplexRecipe,
    RealtimeStagePin,
    realtime_admission_identity,
)
from speechnexus_backend.speech.infrastructure.realtime_recipe_file import (
    load_realtime_asr_recipe,
    load_realtime_duplex_recipe,
)
from speechnexus_backend.speech.infrastructure.realtime_session_policy import (
    PostgresRealtimeSessionPolicy,
)
from speechnexus_backend.speech.infrastructure.realtime_sessions_postgres import (
    PostgresRealtimeSessions,
)
from speechnexus_backend.speech.infrastructure.realtime_submit import build_realtime_submit_requests
from speechnexus_backend.speech.infrastructure.runtime_codec import request_to_wire
from speechnexus_backend.speech.infrastructure.runtime_observation_codec import prepare_observation
from speechnexus_backend.speech.infrastructure.runtime_postgres import PostgresRuntimeTransactions
from speechnexus_backend.speech.infrastructure.tts_slot_queue import (
    PostgresTtsSlotQueue,
    TtsSlotTicket,
)
from speechnexus_portable_sql.clock import to_epoch_us

pytestmark = pytest.mark.integration

_ASR_BINDING = replace(
    REQUEST.binding,
    target_node_id="host-asr",
    pool_id="asr-realtime",
    gateway_id="gateway-asr",
    binding_revision_id="binding-stream-asr-8",
    manifest_id="manifest-realtime",
)
_ASR_PLAN = replace(
    PLAN,
    binding=_ASR_BINDING,
    qualification_digest=_DIGEST,
    loading_policy="resident",
    per_slot=replace(PLAN.per_slot, cpu_decode_millicores=17),
)
_ASR_OWNER = "scheduler-asr"
_ASR_FENCE = 11
_ASR_STAGE = RealtimeStagePin("stage-review", "asr_review", "instance-asr")
_DUPLEX_PROFILE = {"id": "realtime-reviewed-duplex", "revision": "1"}
_CONNECTION = "conn-duplex"
_TABLES = (
    "speech_realtime_session_connections",
    "admission_operations",
    "admission_attempts",
    "admission_requests",
    "admission_leases",
    "resource_pools",
    "workspace_quotas",
    "host_nodes",
    "engine_instances",
    "coordination_jobs",
    "coordination_outbox",
)


def _publish_asr_runtime(
    setup: RealtimeTtsAdmission,
    now: datetime,
    expiry: datetime,
    plan: ApprovedRuntimePlan,
    *,
    shared_host: bool,
) -> None:
    db = setup.database
    binding = plan.binding
    db.admin.execute(
        "INSERT INTO resource_pools (pool_id, service_class, pool_state, owner_id, "
        "fencing_token, owner_state, owner_expires_at_us) VALUES "
        "(%s, 'realtime', 'active', %s, %s, 'active', %s)",
        (binding.pool_id, _ASR_OWNER, _ASR_FENCE, to_epoch_us(expiry)),
    )
    if not shared_host:
        columns = (
            "host_node_id",
            "memory_architecture",
            "node_state",
            "topology_digest",
            *("allocatable_" + dimension for dimension in DIMENSIONS),
        )
        db.admin.execute(
            sql.SQL("INSERT INTO host_nodes ({}) VALUES ({})").format(
                sql.SQL(", ").join(map(sql.Identifier, columns)),
                sql.SQL(", ").join(sql.Placeholder() for _ in columns),
            ),
            (
                binding.target_node_id,
                HOST.memory_architecture,
                HOST.node_state,
                plan.topology_digest,
                *HOST.capacity.values,
            ),
        )
    request = replace(
        REQUEST,
        intent_id="prepare-asr",
        binding=binding,
        instance_id=_ASR_STAGE.instance_id,
        fencing_token=_ASR_FENCE,
    )
    with speech_pool(_dsn(), schema=db.schema) as pool:
        runtime = PostgresRuntimeTransactions(pool)
        created = runtime.create_runtime_intent(
            replace(COMMAND, request=request, approved_plan=plan, owner_id=_ASR_OWNER)
        )
        assert created.outcome == "committed", created
        wire = request_to_wire(request)
        del wire["deadline_at"]
        wire.update(
            intent_state="succeeded",
            observed_instance_state="ready",
            created_at=now.isoformat(),
            updated_at=now.isoformat(),
        )
        prepared = prepare_observation(wire)
        observed = runtime.observe_runtime(
            ObserveRuntimeIntent(
                prepared.observation,
                1,
                1,
                _ASR_OWNER,
                prepared.document,
                VerifiedRuntimeReadiness(
                    binding,
                    request.instance_id,
                    request.instance_generation,
                    request.fencing_token,
                    plan.topology_digest,
                    plan.qualification_digest,
                    "sha256:" + "e" * 64,
                    to_epoch_us(now),
                    to_epoch_us(expiry),
                ),
            )
        )
        assert observed.outcome == "committed", observed


def _seed_duplex_profile(setup: RealtimeTtsAdmission) -> None:
    db = setup.database.admin
    profiles = {}
    for lane, ref in (("asr", _PROFILE), ("tts", setup.request["profile"])):
        row = db.execute(
            "SELECT definition_json FROM speech_profile_revisions "
            "WHERE profile_id = %s AND revision = %s",
            (ref["id"], ref["revision"]),
        ).fetchone()
        assert row is not None
        profiles[lane] = json.loads(row["definition_json"])
    asr, tts = profiles["asr"], profiles["tts"]
    profile_id, revision = _DUPLEX_PROFILE["id"], _DUPLEX_PROFILE["revision"]
    profile = encode_document(
        {
            **tts,
            "profile_id": profile_id,
            "revision": revision,
            "kind": "duplex",
            "parameters": {
                "asr": asr["parameters"]["asr"],
                "tts": tts["parameters"]["tts"],
                "output": asr["parameters"]["output"] | tts["parameters"]["output"],
            },
            "required_capabilities": asr["required_capabilities"] + tts["required_capabilities"],
            "override_allowlist": asr["override_allowlist"],
            "override_ranges": asr["override_ranges"],
        }
    )
    validation = encode_document(
        {
            "profile_id": profile_id,
            "revision": revision,
            "validation_report_id": "duplex-profile-reviewed",
            "validated_at": "2026-12-02T00:00:00Z",
            "status": "production",
            "evidence_digest": _DIGEST,
        }
    )
    db.execute(
        "INSERT INTO speech_profile_families (profile_id, latest_revision) VALUES (%s, %s)",
        (profile_id, revision),
    )
    db.execute(
        "INSERT INTO speech_profile_revisions (profile_id, revision, definition_json, "
        "definition_digest, request_digest, created_at_us) VALUES (%s, %s, %s, %s, %s, 1)",
        (profile_id, revision, profile.decode(), document_digest(profile), _DIGEST),
    )
    db.execute(
        "INSERT INTO speech_profile_publications (profile_id, revision, validation_json, "
        "validation_digest, authority_digest, published_at_us, status) "
        "VALUES (%s, %s, %s, %s, %s, 1, 'published')",
        (profile_id, revision, validation.decode(), document_digest(validation), _DIGEST),
    )


@dataclass(frozen=True)
class DuplexAdmission:
    setup: RealtimeTtsAdmission
    recipe: ApprovedRealtimeDuplexRecipe
    recipe_paths: tuple[Path, Path, Path]

    @property
    def intent(self) -> SessionCreateIntent:
        request = {
            **self.setup.request,
            "profile": _DUPLEX_PROFILE,
            "modalities": ["asr", "tts"],
            "models": {"asr": _BINDING, **self.setup.request["models"]},
        }
        return replace(self.setup.intent, request=request, request_digest=canonical_digest(request))

    def store(
        self, *, installed: bool = True, shared_tts_slot: bool = False
    ) -> PostgresRealtimeSessions:
        policy = PostgresRealtimeSessionPolicy(
            tts_recipe=self.setup.recipe, duplex_recipe=self.recipe
        )
        recipes = (
            (self.recipe.asr, self.recipe.tts, self.recipe) if shared_tts_slot else (self.recipe,)
        )
        return PostgresRealtimeSessions(
            self.setup.database.pool,
            policy.resolve,
            check_workspace=policy.check_workspace,
            prepare_connection=PostgresRealtimeAdmissionPlanner(
                recipes if installed else (), max_command_bytes=65_536
            ),
            timeout_seconds=10,
            shared_tts_slot=shared_tts_slot,
        )

    def snapshot(self) -> dict[str, list[dict[str, Any]]]:
        return {
            table: self.setup.database.admin.execute(
                sql.SQL("SELECT * FROM {} ORDER BY 1, 2").format(sql.Identifier(table))
            ).fetchall()
            for table in _TABLES
        }


def test_deferred_duplex_preserves_asr_when_queued_pcm_is_cancelled(
    public_duplex_admission: DuplexAdmission,
) -> None:
    duplex = public_duplex_admission
    store = duplex.store(shared_tts_slot=True)
    parent = store.create(duplex.intent)
    scope = (parent.deployment_id, parent.session_id, _CONNECTION)
    asr = store.reserve_connection(*scope)
    assert [s.stage.pool_id for s in asr.fact.reservations] == ["asr-realtime"]
    assert [s.stage_role for s in store.read_stream_handoff(*scope).stages] == ["asr_review"]
    assert [op.kind for op in store.get(*scope[:2]).public_operations] == ["asr"]

    command = {"event_id": "start-speech", "utterance_id": "utterance-1"}
    child = store.begin_duplex_tts(*scope, command)
    assert store.begin_duplex_tts(*scope, command) == child
    with pytest.raises(SessionConflictError):
        store.begin_duplex_tts(*scope, {**command, "utterance_id": "another"})
    with pytest.raises(SessionNotFoundError):
        store.get(child.deployment_id, child.session_id)

    older_file = TtsSlotTicket(
        "waiting-file", "tts-realtime", "sha256:" + "7" * 64, to_epoch_us(child.expires_at)
    )
    PostgresTtsSlotQueue(duplex.setup.database.pool).enroll(older_file)
    with pytest.raises(RealtimeTtsSlotWaitingError):
        store.reserve_connection(
            child.deployment_id, child.session_id, deferred_tts_connection_id(child.session_id)
        )
    tts_operation_id = asr.fact.identity.operation_id + "-tts"
    assert store.get_operation(parent.deployment_id, tts_operation_id).status == "accepted"
    key = canonical_digest("cancel-original")
    cancelled = store.cancel_tts_operation(
        parent.deployment_id, tts_operation_id, key, connection_id=_CONNECTION
    )
    assert cancelled.accepted
    assert store.cancel_tts_operation(parent.deployment_id, tts_operation_id, key) == cancelled
    projected = store.get_operation(parent.deployment_id, tts_operation_id)
    assert (projected.status, projected.cleanup_state) == ("cancelled", "complete")
    assert projected.receipt is None
    assert store.query_connection(*scope) == asr
    assert store.get(*scope[:2]).close_mode is None
    assert [row["pool_id"] for row in duplex.snapshot()["admission_leases"]] == ["asr-realtime"]


@pytest.fixture
def duplex_admission(
    realtime_tts_admission: RealtimeTtsAdmission, tmp_path: Path
) -> DuplexAdmission:
    return _duplex(setup=realtime_tts_admission, recipes=tmp_path, shared_host=False)


@pytest.fixture
def public_duplex_admission(
    realtime_tts_admission: RealtimeTtsAdmission, tmp_path: Path
) -> DuplexAdmission:
    return _duplex(setup=realtime_tts_admission, recipes=tmp_path, shared_host=True)


def _duplex(*, setup: RealtimeTtsAdmission, recipes: Path, shared_host: bool) -> DuplexAdmission:
    _seed_reviewed_catalogue(setup.database, stage_roles=("asr_review",))
    row = setup.database.admin.execute("SELECT clock_timestamp() AS now").fetchone()
    assert row is not None
    now = row["now"]
    expiry = now + timedelta(minutes=5)
    tts = setup.recipe
    plan = _ASR_PLAN
    if shared_host:
        talker = tts.approved.stages[0].runtime_plan
        plan = replace(
            _ASR_PLAN,
            topology_digest=talker.topology_digest,
            binding=replace(
                _ASR_BINDING,
                target_node_id=talker.binding.target_node_id,
                gateway_id=talker.binding.gateway_id,
            ),
        )
    _publish_asr_runtime(setup, now, expiry, plan, shared_host=shared_host)
    _seed_duplex_profile(setup)
    asr_path, duplex_path = recipes / "asr.json", recipes / "duplex.json"
    asr_document = {
        "protocol": "realtime_asr_admission_v1",
        "workspace_id": tts.workspace_id,
        "workspace_policy_revision": tts.workspace_policy_revision,
        "recipe_revision": "7",
        "binding_revision_id": plan.binding.binding_revision_id,
        "manifest_id": plan.binding.manifest_id,
        "manifest_digest": _DIGEST,
        "report_id": "reviewed-release",
        "report_digest": _DIGEST,
        "config_bundle_digest": plan.binding.config_digest,
        "qualified_at_us": to_epoch_us(now - timedelta(minutes=1)),
        "qualification_expires_at_us": to_epoch_us(expiry),
        "admission_expires_at_us": to_epoch_us(expiry),
        "policy_revision_id": tts.approved.policy_revision_id,
        "quota_dimensions": sorted(tts.approved.quota_dimensions),
        "topology_digest": plan.topology_digest,
        "host_node_id": plan.binding.target_node_id,
        "stages": [
            {
                **asdict(_ASR_STAGE),
                "minimum_slots": 1,
                "model_digest": _DIGEST,
                "engine_kind": "vllm",
                "image_digest": _DIGEST,
                "runtime_version": "test",
                "runtime_plan": asdict(plan),
            }
        ],
    }
    asr_path.touch(mode=0o600)
    asr_path.write_text(
        json.dumps({**asr_document, "recipe_digest": canonical_digest(asr_document)})
    )
    asr = load_realtime_asr_recipe(asr_path)
    duplex_path.touch(mode=0o600)
    duplex_path.write_text(
        json.dumps(
            {
                "protocol": "realtime_duplex_admission_v1",
                "profile": _DUPLEX_PROFILE,
                "asr_recipe_digest": asr.approved.recipe_digest,
                "tts_recipe_digest": tts.approved.recipe_digest,
            }
        )
    )
    assert setup.recipe_file is not None
    return DuplexAdmission(
        setup,
        load_realtime_duplex_recipe(duplex_path, asr=asr, tts=tts),
        (asr_path, setup.recipe_file, duplex_path),
    )


def test_duplex_reserves_both_pools_once_and_replays_original_identity(
    duplex_admission: DuplexAdmission,
) -> None:
    db = duplex_admission
    store = db.store()
    session = store.create(db.intent)
    address = (session.deployment_id, session.session_id, _CONNECTION)
    before = db.snapshot()
    receipt = store.reserve_connection(*address)
    identity = realtime_admission_identity(session, _CONNECTION)
    assert receipt.fact.identity == identity
    assert receipt.stream_epoch == 1
    assert session.created_at <= receipt.admitted_at < session.expires_at

    after = db.snapshot()
    [pin] = after["speech_realtime_session_connections"]
    [operation] = after["admission_operations"]
    [attempt] = after["admission_attempts"]
    [request] = after["admission_requests"]
    [job] = after["coordination_jobs"]
    [outbox] = [
        row for row in after["coordination_outbox"] if row not in before["coordination_outbox"]
    ]
    assert operation["initial_attempt_id"] == operation["current_attempt_id"] == identity.attempt_id
    assert operation["operation_id"] == identity.operation_id
    assert pin["admission_request_digest"] == request["request_digest"] == attempt["request_digest"]
    assert (pin["session_id"], pin["connection_id"], pin["stream_epoch"], pin["admitted_at"]) == (
        session.session_id,
        _CONNECTION,
        receipt.stream_epoch,
        receipt.admitted_at,
    )
    assert outbox["event_id"] == job["initial_event_id"]
    assert outbox["job_id"] == job["job_id"] == identity.operation_id
    for row in (pin, attempt, request, job, *after["admission_leases"]):
        assert (row["operation_id"], row["attempt_id"]) == (
            identity.operation_id,
            identity.attempt_id,
        )
    assert (
        after["workspace_quotas"][0]["held_attempts"]
        == before["workspace_quotas"][0]["held_attempts"] + 1
    )

    pools = {row["pool_id"]: row for row in before["resource_pools"]}
    assert len(pools) == 2
    assert after["resource_pools"] == before["resource_pools"]
    envelope = json.loads(request["request_document"])
    assert envelope["recipe_digest"] == attempt["recipe_digest"] == db.recipe.approved.recipe_digest
    assert envelope["authorities"] == [
        {key: pool[key] for key in ("pool_id", "owner_id", "fencing_token")}
        for pool in pools.values()
    ]
    leases = {row["stage_id"]: row for row in after["admission_leases"]}
    pins = {row.stage.stage_id: row.stage.lease_id for row in receipt.fact.reservations}
    assert len(after["admission_leases"]) == len(leases) == len(pins) == 2
    body = json.loads(operation["request_document"])
    assert len(body["stage_roles"]) == 2
    assert json.loads(attempt["required_stage_ids"]) == sorted(pins)

    restarted = db.store(installed=False)
    assert restarted.query_connection(*address) == receipt
    assert restarted.reserve_connection(*address) == receipt
    handoff = restarted.read_stream_handoff(*address)
    requests = build_realtime_submit_requests(handoff)
    submits = {item["stage_id"]: item for item in requests}
    assert len(requests) == 2 and submits.keys() == leases.keys()
    for recipe in (db.recipe.asr, db.recipe.tts):
        (stage,) = recipe.approved.stages
        (stage_pin,) = recipe.stage_pins
        runtime = stage.runtime_plan
        binding = runtime.binding
        lease = leases[stage.stage_id]
        assert body["stage_roles"][stage.stage_id] == stage_pin.stage_role
        assert lease["lease_id"] == pins[stage.stage_id]
        assert (
            lease["pool_id"],
            lease["host_node_id"],
            lease["gateway_id"],
            lease["instance_id"],
        ) == (
            binding.pool_id,
            binding.target_node_id,
            binding.gateway_id,
            stage_pin.instance_id,
        )
        assert lease["fencing_token"] == pools[binding.pool_id]["fencing_token"]
        assert (lease["lease_state"], lease["reserved_slots"]) == ("reserved", 1)
        submit: Mapping[str, object] = submits[stage.stage_id]
        authority_fields = (
            "operation_id",
            "attempt_id",
            "lease_id",
            "pool_id",
            "host_node_id",
            "gateway_id",
            "instance_id",
            "instance_generation",
            "fencing_token",
        )
        assert {key: submit[key] for key in authority_fields} == {
            key: lease[key] for key in authority_fields
        }
        assert submit["binding_revision_id"] == binding.binding_revision_id
        old_instance = next(
            row for row in before["engine_instances"] if row["instance_id"] == stage_pin.instance_id
        )
        new_instance = next(
            row for row in after["engine_instances"] if row["instance_id"] == stage_pin.instance_id
        )
        assert lease["instance_generation"] == old_instance["instance_generation"]
        assert new_instance["held_slots"] == old_instance["held_slots"] + 1
        old_host = next(
            row for row in before["host_nodes"] if row["host_node_id"] == binding.target_node_id
        )
        new_host = next(
            row for row in after["host_nodes"] if row["host_node_id"] == binding.target_node_id
        )
        for dimension, per_slot in zip(DIMENSIONS, runtime.per_slot.values, strict=True):
            assert lease["reserved_" + dimension] == per_slot
            assert new_host["held_" + dimension] == old_host["held_" + dimension] + per_slot

    asr = submits[_ASR_STAGE.stage_id]["command"]
    assert asr["kind"] == "asr" and asr["stage_role"] == "asr_review"
    assert asr["audio"] == {"stream_id": _CONNECTION, "stream_epoch": receipt.stream_epoch}
    (tts_stage,) = db.recipe.tts.stage_pins
    tts = submits[tts_stage.stage_id]
    assert tts["command"] == body["submit_commands"][tts_stage.stage_id]
    assert tts["command_digest"] == body["submit_command_digests"][tts_stage.stage_id]
    tts_command = tts["command"]
    assert tts_command["kind"] == "tts" and tts_command["stage_role"] == "tts_talker"
    assert tts_command["resources"]["voice"] == db.intent.request["voice"]
    assert tts_command["text_stream"] == {
        "stream_id": _CONNECTION,
        "stream_epoch": receipt.stream_epoch,
    }
    with pytest.raises(SessionConflictError):
        restarted.reserve_connection(session.deployment_id, session.session_id, "conn-competing")
    assert db.snapshot() == after


def test_duplex_waits_for_second_pool_and_leaves_no_writes_when_capacity_fails(
    duplex_admission: DuplexAdmission,
) -> None:
    db = duplex_admission
    store = db.store()
    session = store.create(db.intent)
    address = (session.deployment_id, session.session_id, _CONNECTION)
    admin = db.setup.database.admin
    (stage,) = db.recipe.tts.approved.stages
    second = stage.runtime_plan.binding
    changed = admin.execute(
        "UPDATE host_nodes SET allocatable_cpu_decode_millicores = "
        "held_cpu_decode_millicores + quarantined_cpu_decode_millicores "
        "WHERE host_node_id = %s",
        (second.target_node_id,),
    )
    assert changed.rowcount == 1
    before = db.snapshot()
    assert before["admission_operations"] == []
    assert before["speech_realtime_session_connections"] == []

    pools = sql.Identifier(db.setup.database.schema, "resource_pools")
    with (
        ThreadPoolExecutor(max_workers=1) as writer,
        portable_pg_connect(_dsn(), row_factory=dict_row, autocommit=True) as blocker,
    ):
        with blocker.transaction():
            rows = blocker.execute(
                sql.SQL("SELECT pool_id FROM {} WHERE pool_id = %s FOR UPDATE").format(pools),
                (second.pool_id,),
            ).fetchall()
            assert rows == [{"pool_id": second.pool_id}]
            waiting = writer.submit(store.reserve_connection, *address)
            _wait_for_blocker(
                db.setup.database, blocker.info.backend_pid, relation="resource_pools"
            )
            with pytest.raises(LockNotAvailable):
                admin.execute(
                    "SELECT pool_id FROM resource_pools WHERE pool_id = %s FOR UPDATE NOWAIT",
                    (_ASR_BINDING.pool_id,),
                )
            assert db.snapshot() == before
        with pytest.raises(SessionRejectedError, match=r"^capacity_exhausted$"):
            waiting.result(timeout=6)
    assert store.get(session.deployment_id, session.session_id).status == "created"
    assert db.snapshot() == before

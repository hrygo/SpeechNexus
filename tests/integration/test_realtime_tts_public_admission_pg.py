"""Exercise public TTS admission against independently published builtin voice facts."""

import json
import os
from collections.abc import Iterator
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import pytest
from psycopg import sql
from tests.fake.runtime_intents import COMMAND, PLAN, REQUEST
from tests.fake.runtime_intents import HOST as SYNTHETIC_HOST
from tests.integration.test_operator_attested_qualification_pg import (
    APPROVAL,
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
    TEMPLATE,
    VOICE,
    WORKSPACE,
    Ledger,
)
from tests.integration.test_realtime_sessions_pg import Database
from tests.integration.test_realtime_sessions_pg import database as database

from speechnexus_backend.speech.application.profile_documents import encode_document
from speechnexus_backend.speech.domain.configuration import document_digest
from speechnexus_backend.speech.domain.public_jobs import canonical_digest
from speechnexus_backend.speech.domain.realtime_sessions import (
    SessionCreateIntent,
    SessionRejectedError,
)
from speechnexus_backend.speech.domain.runtime_intents import RuntimeBinding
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
    ApprovedRealtimeRecipe,
)
from speechnexus_backend.speech.infrastructure.realtime_recipe_file import load_realtime_tts_recipe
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
from speechnexus_backend.speech.infrastructure.runtime_codec import request_to_wire
from speechnexus_backend.speech.infrastructure.runtime_observation_codec import prepare_observation
from speechnexus_backend.speech.infrastructure.runtime_postgres import PostgresRuntimeTransactions
from speechnexus_gateway.domain.tts import TtsEngineFormat, TtsPolicy
from speechnexus_portable_sql.clock import to_epoch_us

pytestmark = pytest.mark.integration

_DEPLOYMENT_ID = "test-deployment"
_PROFILE = {"id": "realtime-tts-explicit", "revision": "1"}
_CONNECTION = "conn-original"
_MAX_COMMAND_BYTES = 65_536


class _RealtimeLedger(Ledger):
    def _registration(self) -> None:
        manifest = json.loads(self.raw_manifest)
        topology = manifest["topology_ref"]["topology_digest"]
        self.runtime_plan = replace(
            PLAN,
            topology_digest=topology,
            qualification_digest=self.report_digest,
            loading_policy="resident",
            binding=RuntimeBinding(
                HOST,
                manifest["pool_id"],
                GATEWAY,
                TEMPLATE,
                BINDING_REVISION_ID,
                manifest["manifest_id"],
                manifest["qualification"]["config_bundle_digest"],
            ),
        )
        host = replace(SYNTHETIC_HOST, node_id=HOST, topology_digest=topology)
        expiry = self.now + timedelta(minutes=10)
        self.db.execute(
            "INSERT INTO resource_pools (pool_id, service_class, pool_state, owner_id, "
            "fencing_token, owner_state, owner_expires_at_us) VALUES "
            "(%s, 'realtime', 'active', %s, %s, 'active', %s)",
            (manifest["pool_id"], COMMAND.owner_id, FENCING, to_epoch_us(expiry)),
        )
        self.db.execute(
            "INSERT INTO workspace_quotas (workspace_id, max_attempts, policy_revision) "
            "VALUES (%s, 4, %s)",
            (WORKSPACE, POLICY),
        )
        self.db.execute(
            "INSERT INTO speech_workspaces (workspace_id, display_name, workspace_state, "
            "created_at_us) VALUES (%s, %s, 'active', %s)",
            (WORKSPACE, WORKSPACE, to_epoch_us(self.now)),
        )
        columns = ["host_node_id", "memory_architecture", "node_state", "topology_digest"]
        values: tuple[object, ...] = (HOST, host.memory_architecture, host.node_state, topology)
        for prefix, resources in (
            ("allocatable_", host.capacity),
            ("held_", host.held),
            ("quarantined_", host.quarantined),
        ):
            columns.extend(prefix + dimension for dimension in DIMENSIONS)
            values += resources.values
        self.db.execute(
            sql.SQL("INSERT INTO host_nodes ({}) VALUES ({})").format(
                sql.SQL(", ").join(map(sql.Identifier, columns)),
                sql.SQL(", ").join(sql.Placeholder() for _ in values),
            ),
            values,
        )
        runtime_request = replace(REQUEST, binding=self.runtime_plan.binding, instance_id=INSTANCE)
        with speech_pool(_dsn(), schema=self.schema) as pool:
            runtime = PostgresRuntimeTransactions(pool)
            created = runtime.create_runtime_intent(
                replace(COMMAND, request=runtime_request, approved_plan=self.runtime_plan)
            )
            assert created.outcome == "committed", created
            wire = request_to_wire(runtime_request)
            del wire["deadline_at"]
            wire.update(
                intent_state="succeeded",
                observed_instance_state="ready",
                created_at=self.now.isoformat(),
                updated_at=self.now.isoformat(),
            )
            prepared = prepare_observation(wire)
            readiness = VerifiedRuntimeReadiness(
                self.runtime_plan.binding,
                INSTANCE,
                GENERATION,
                FENCING,
                topology,
                self.report_digest,
                self.digest,
                to_epoch_us(self.now),
                to_epoch_us(expiry),
            )
            observed = runtime.observe_runtime(
                ObserveRuntimeIntent(
                    prepared.observation, 1, 1, COMMAND.owner_id, prepared.document, readiness
                )
            )
            assert observed.outcome == "committed", observed

    def write_recipe(self, path: Path, tts_policy: TtsPolicy) -> None:
        manifest = json.loads(self.raw_manifest)
        report = json.loads(self.raw_report)
        stage = manifest["stage_graph"][0]
        document = {
            "protocol": "realtime_tts_admission_v1",
            "workspace_id": WORKSPACE,
            "workspace_policy_revision": "1",
            "recipe_revision": self.definition["execution_recipe"]["recipe_revision"],
            "binding_revision_id": BINDING_REVISION_ID,
            "manifest_id": manifest["manifest_id"],
            "manifest_digest": self.manifest_digest,
            "report_id": report["report_id"],
            "report_digest": self.report_digest,
            "config_bundle_digest": manifest["qualification"]["config_bundle_digest"],
            "qualified_at_us": to_epoch_us(datetime.fromisoformat(report["qualified_at"])),
            "qualification_expires_at_us": to_epoch_us(
                datetime.fromisoformat(report["expires_at"])
            ),
            "admission_expires_at_us": to_epoch_us(self.now + timedelta(minutes=10)),
            "policy_revision_id": POLICY,
            "quota_dimensions": ["concurrent_attempts"],
            "topology_digest": self.runtime_plan.topology_digest,
            "host_node_id": HOST,
            "stages": [
                {
                    "stage_id": stage["stage_id"],
                    "stage_role": "tts_talker",
                    "instance_id": INSTANCE,
                    "minimum_slots": 1,
                    "model_digest": self.model_digest,
                    "engine_kind": stage["engine_kind"],
                    "image_digest": self.image_digest,
                    "runtime_version": report["software"]["engine_components"][stage["stage_id"]][
                        "runtime_version"
                    ],
                    "runtime_plan": asdict(self.runtime_plan),
                }
            ],
            "tts": {
                "voice_id": VOICE,
                "voice_revision": REVISION,
                "voice_revision_id": REVISION_ID,
                "gateway_policy_digest": tts_policy.digest,
                "max_output_audio_ms": tts_policy.max_audio_ms,
            },
        }
        path.touch(mode=0o600)
        path.write_text(json.dumps({**document, "recipe_digest": canonical_digest(document)}))


def _dsn() -> str:
    url = os.environ.get("SPEECHNEXUS_TEST_DATABASE_URL")
    if not url:
        pytest.fail("Configure an isolated PostgreSQL DSN; skip is not migration evidence")
    return url


def _seed_profile(db: Database, ledger: _RealtimeLedger) -> None:
    profile = encode_document(
        {
            "schema_version": "1.0.0",
            "profile_id": _PROFILE["id"],
            "revision": _PROFILE["revision"],
            "display_name": "Synthetic realtime TTS",
            "kind": "tts",
            "release_tier": "production",
            "execution_classes": ["realtime"],
            "parameters": {
                "tts": {
                    "language": "en",
                    "text_commit_mode": "explicit",
                    "audio_delivery": "chunked",
                    "speed": 1,
                    "planner": {"max_chars": 120, "max_wait_ms": 500},
                },
                "output": {"audio_format": "pcm", "save_artifacts": False},
            },
            "required_capabilities": [{"capability": "audio.pcm_stream", "required": True}],
            "override_allowlist": [],
            "override_ranges": {},
            "slo_ref": "slo/realtime-test",
        }
    )
    validation = encode_document(
        {
            "profile_id": _PROFILE["id"],
            "revision": _PROFILE["revision"],
            "validation_report_id": "tts-profile-reviewed",
            "validated_at": ledger.now.isoformat(),
            "status": "production",
            "evidence_digest": ledger.digest,
        }
    )
    profile_id, revision = _PROFILE["id"], _PROFILE["revision"]
    db.admin.execute(
        "INSERT INTO speech_profile_families (profile_id, latest_revision) VALUES (%s, %s)",
        (profile_id, revision),
    )
    db.admin.execute(
        "INSERT INTO speech_profile_revisions (profile_id, revision, definition_json, "
        "definition_digest, request_digest, created_at_us) VALUES (%s, %s, %s, %s, %s, 1)",
        (profile_id, revision, profile.decode(), document_digest(profile), ledger.digest),
    )
    db.admin.execute(
        "INSERT INTO speech_profile_publications (profile_id, revision, validation_json, "
        "validation_digest, authority_digest, published_at_us, status) "
        "VALUES (%s, %s, %s, %s, %s, 1, 'published')",
        (profile_id, revision, validation.decode(), document_digest(validation), ledger.digest),
    )


@dataclass(frozen=True)
class RealtimeTtsAdmission:
    database: Database
    recipe: ApprovedRealtimeRecipe
    request: dict[str, Any]
    tts_policy: TtsPolicy
    deployment_id: str = _DEPLOYMENT_ID
    recipe_file: Path | None = None

    def write_recipe(self, path: Path) -> None:
        assert self.recipe_file is not None
        path.touch(mode=0o600)
        path.write_bytes(self.recipe_file.read_bytes())

    def store(self, *, shared_tts_slot: bool = False) -> PostgresRealtimeSessions:
        policy = PostgresRealtimeSessionPolicy(tts_recipe=self.recipe)
        return PostgresRealtimeSessions(
            self.database.pool,
            policy.resolve,
            check_workspace=policy.check_workspace,
            prepare_connection=PostgresRealtimeAdmissionPlanner(
                (self.recipe,), max_command_bytes=_MAX_COMMAND_BYTES
            ),
            shared_tts_slot=shared_tts_slot,
        )

    @property
    def intent(self) -> SessionCreateIntent:
        return SessionCreateIntent(
            self.deployment_id, WORKSPACE, None, canonical_digest(self.request), 30, self.request
        )


@pytest.fixture
def realtime_tts_admission(
    database: Database, tmp_path: Path, request: pytest.FixtureRequest
) -> Iterator[RealtimeTtsAdmission]:
    voice_mode: Literal["chunked", "complete"] = getattr(request, "param", "chunked")
    tts_policy = TtsPolicy(
        POLICY,
        "Vivian",
        engine_format=TtsEngineFormat.PCM,
        language="en",
        max_audio_ms=1000,
        timeout_seconds=8,
    )
    database.admin.execute(
        sql.SQL("SET search_path TO {}, pg_catalog").format(sql.Identifier(database.schema))
    )
    ledger = _RealtimeLedger(database.admin, database.schema, realtime_voice_mode=voice_mode)
    _publish_voice(ledger, database.role + "_pub", tts_policy)
    _seed_profile(database, ledger)
    for grant in realtime_session_grants(database.schema, database.role):
        database.admin.execute(grant)
    recipe_file = tmp_path / "reviewed-realtime-tts.json"
    ledger.write_recipe(recipe_file, tts_policy)
    yield RealtimeTtsAdmission(
        database,
        load_realtime_tts_recipe(recipe_file),
        {
            "workspace_id": WORKSPACE,
            "modalities": ["tts"],
            "profile": _PROFILE,
            "models": {"tts": {"id": BINDING, "revision": BINDING_REVISION}},
            "voice": {"id": VOICE, "revision": REVISION},
        },
        tts_policy,
        recipe_file=recipe_file,
    )


def _publish_voice(ledger: _RealtimeLedger, publisher_role: str, tts_policy: TtsPolicy) -> None:
    ledger.db.execute(sql.SQL("CREATE ROLE {}").format(sql.Identifier(publisher_role)))
    try:
        operator = ledger.writer(publisher_role)
        evidence = ledger.gateway_evidence(gateway_policy_digest=tts_policy.digest)
        assert ledger.attest(operator, gateway_evidence=evidence)["outcome"] == "committed"
        publisher = ledger.publisher(publisher_role)
        assert ledger.publish(publisher, approval_id=APPROVAL)["status"] == "created"
    finally:
        for pool in ledger.pools:
            pool.close()
        for name in (publisher_role + "_oa", publisher_role):
            role = sql.Identifier(name)
            if ledger.db.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (name,)).fetchone():
                ledger.db.execute(sql.SQL("DROP OWNED BY {}").format(role))
                ledger.db.execute(sql.SQL("DROP ROLE {}").format(role))


def test_admission_exposes_the_original_pcm_command_to_gateway(
    realtime_tts_admission: RealtimeTtsAdmission,
) -> None:
    setup = realtime_tts_admission
    store = setup.store()
    session = store.create(setup.intent)
    assert session.plan.supports_public_tts
    assert session.plan.public_limits["input_credit_samples"] == 0
    assert "input_credit_codepoints" not in session.plan.public_limits
    assert setup.database.admin.execute(
        "SELECT count(*) AS n FROM admission_leases"
    ).fetchone() == {"n": 0}
    original = store.reserve_connection(setup.deployment_id, session.session_id, _CONNECTION)
    assert (
        store.reserve_connection(setup.deployment_id, session.session_id, _CONNECTION) == original
    )
    handoff = store.read_stream_handoff(setup.deployment_id, session.session_id, _CONNECTION)
    (submit,) = build_realtime_submit_requests(handoff)
    command = submit["command"]
    assert command["kind"] == "tts" and command["task_kind"] == "tts_realtime"
    assert command["resources"]["voice"] == setup.request["voice"]
    assert command["text_stream"] == {"stream_id": _CONNECTION, "stream_epoch": 1}
    assert command["parameters"]["audio_delivery"] == "chunked"
    profile = setup.database.admin.execute("SELECT * FROM gateway_realtime_tts_profiles").fetchone()
    assert profile == {
        "lease_id": submit["lease_id"],
        "sample_rate_hz": 24_000,
        "max_output_audio_ms": setup.tts_policy.max_audio_ms,
        "max_message_bytes": 16_384,
        "max_session_duration_ms": 600_000,
        "input_credit_codepoints": 120,
        "output_credit_samples": 24_000,
        "voice_revision_id": REVISION_ID,
        "gateway_policy_digest": setup.tts_policy.digest,
        "command_digest": canonical_digest(command),
    }


def test_pcm_uses_the_shared_file_queue_and_cancels_without_a_lease(
    realtime_tts_admission: RealtimeTtsAdmission,
) -> None:
    from speechnexus_backend.speech.domain.realtime_sessions import RealtimeTtsSlotWaitingError
    from speechnexus_backend.speech.infrastructure.tts_slot_queue import (
        PostgresTtsSlotQueue,
        TtsSlotTicket,
    )

    setup = realtime_tts_admission
    store = setup.store(shared_tts_slot=True)
    queued = store.create(setup.intent)
    successor = store.create(setup.intent)
    file_deadline = to_epoch_us(queued.expires_at)
    older_file = TtsSlotTicket(
        "older-file-tts", "tts-realtime", "sha256:" + "7" * 64, file_deadline
    )
    PostgresTtsSlotQueue(setup.database.pool).enroll(older_file)

    with pytest.raises(RealtimeTtsSlotWaitingError):
        store.reserve_connection(setup.deployment_id, queued.session_id, _CONNECTION)
    assert setup.database.admin.execute(
        "SELECT count(*) AS n FROM admission_leases"
    ).fetchone() == {"n": 0}
    assert store.cancel(setup.deployment_id, queued.session_id, "abort", None).status == "closed"
    setup.database.admin.execute(
        "INSERT INTO speech_tts_cancellation (operation_id, reason, requested_at_us) "
        "VALUES (%s, 'client_cancelled', %s)",
        (older_file.operation_id, to_epoch_us(queued.created_at)),
    )
    original = store.reserve_connection(setup.deployment_id, successor.session_id, _CONNECTION)
    assert (
        store.query_connection(setup.deployment_id, successor.session_id, _CONNECTION) == original
    )
    handoff = store.read_stream_handoff(setup.deployment_id, successor.session_id, _CONNECTION)
    (submit,) = build_realtime_submit_requests(handoff)
    assert submit["pool_id"] == "tts-realtime"
    assert submit["command"]["task_kind"] == "tts_realtime"
    assert setup.database.admin.execute(
        "SELECT count(*) AS n FROM admission_leases"
    ).fetchone() == {"n": 1}


@pytest.mark.parametrize("realtime_tts_admission", ["complete"], indirect=True)
def test_complete_file_qualification_cannot_open_pcm_chunked_session(
    realtime_tts_admission: RealtimeTtsAdmission,
) -> None:
    with pytest.raises(SessionRejectedError, match="voice_not_published"):
        realtime_tts_admission.store().create(realtime_tts_admission.intent)
    assert realtime_tts_admission.database.admin.execute(
        "SELECT count(*) AS n FROM admission_leases"
    ).fetchone() == {"n": 0}


def test_revoked_voice_cannot_reserve_previously_created_session(
    realtime_tts_admission: RealtimeTtsAdmission,
) -> None:
    setup = realtime_tts_admission
    store = setup.store()
    session = store.create(setup.intent)
    setup.database.admin.execute(
        "INSERT INTO speech_builtin_voice_revocations (approval_id, reason) VALUES (%s, %s)",
        (APPROVAL, "Synthetic test revocation"),
    )
    with pytest.raises(SessionRejectedError, match="policy_or_resource_disabled"):
        store.reserve_connection(setup.deployment_id, session.session_id, _CONNECTION)
    assert setup.database.admin.execute(
        "SELECT count(*) AS n FROM admission_leases"
    ).fetchone() == {"n": 0}

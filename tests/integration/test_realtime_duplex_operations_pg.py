"""Verify durable duplex Operation identities through the public REST routes."""

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, TypedDict

import pytest
from fastapi.testclient import TestClient
from tests.integration.test_realtime_duplex_atomic_pg import DuplexAdmission
from tests.integration.test_realtime_duplex_atomic_pg import (
    public_duplex_admission as public_duplex_admission,
)
from tests.integration.test_realtime_session_admission_pg import _stream_open
from tests.integration.test_realtime_session_assembly_pg import _settings
from tests.integration.test_realtime_sessions_pg import Database
from tests.integration.test_realtime_sessions_pg import database as database
from tests.integration.test_realtime_tts_public_admission_pg import (
    realtime_tts_admission as realtime_tts_admission,
)
from tests.integration.test_realtime_tts_public_stream_pg import _role

from speechnexus_backend.composition.app import create_app
from speechnexus_backend.speech.domain.realtime_sessions import RealtimeSession
from speechnexus_backend.speech.infrastructure.coordination_grants import (
    coordination_runtime_grants,
)
from speechnexus_backend.speech.infrastructure.gateway_abort_intent_schema import (
    gateway_abort_grants,
    gateway_binding_barrier_grants,
)
from speechnexus_backend.speech.infrastructure.leases_postgres import PostgresLeaseTransactions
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
from speechnexus_backend.speech.infrastructure.realtime_sessions_postgres import (
    PostgresRealtimeSessions,
)
from speechnexus_backend.speech.infrastructure.realtime_submit import build_realtime_submit_requests
from speechnexus_backend.speech.infrastructure.realtime_tts_profile_schema import (
    realtime_tts_profile_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_tts_unit_schema import (
    gateway_realtime_tts_unit_grants,
)
from speechnexus_gateway.application.realtime_asr_segments import RealtimeAsrSegmentIntent
from speechnexus_gateway.domain.asr import AsrPolicy
from speechnexus_gateway.domain.submission import (
    ExecutionState,
    SubmissionIdentity,
    SubmissionIntent,
)
from speechnexus_gateway.infrastructure.postgres_pool import gateway_pool
from speechnexus_gateway.infrastructure.submit_postgres import PostgresSubmissionLedger
from speechnexus_gateway.interfaces.execution_payloads import (
    derived_stream_id_for,
    submit_request_from_payload,
)

pytestmark = pytest.mark.integration

_SESSIONS = "/v1/nexus/realtime/sessions"
_OPERATIONS = "/v1/nexus/operations"


class _GatewayScope(TypedDict):
    gateway_id: str
    host_node_id: str


def _target(identity: SubmissionIdentity) -> _GatewayScope:
    return {"gateway_id": identity.gateway_id, "host_node_id": identity.host_node_id}


@dataclass(frozen=True)
class DuplexOperations:
    client: TestClient
    db: Database
    store: PostgresRealtimeSessions
    ledger: PostgresSubmissionLedger
    session: RealtimeSession
    asr: SubmissionIdentity
    tts: SubmissionIdentity

    @property
    def session_path(self) -> str:
        return f"{_SESSIONS}/{self.session.session_id}"

    def operation_path(self, kind: str) -> str:
        return f"{_OPERATIONS}/{self.asr.operation_id}-{kind}"

    def get(self, path: str) -> dict[str, Any]:
        response = self.client.get(path)
        assert response.status_code == 200, response.text
        data: dict[str, Any] = response.json()
        return data

    def reconcile(self) -> RealtimeSession:
        return self.store.reconcile_closure(
            self.session.deployment_id,
            self.session.session_id,
            PostgresLeaseTransactions(self.db.pool),
        )


@pytest.fixture
def duplex_operations(public_duplex_admission: DuplexAdmission) -> Iterator[DuplexOperations]:
    duplex = public_duplex_admission
    db = duplex.setup.database
    asr_recipe, tts_recipe, duplex_recipe = duplex.recipe_paths
    with (
        _role(db, "operations_api") as (api, api_dsn),
        _role(db, "operations_gateway") as (gateway, gateway_dsn),
    ):
        for grant in (
            *realtime_session_grants(db.schema, api),
            *realtime_cleanup_grants(db.schema, db.role),
            *coordination_runtime_grants(db.schema, speech_role=db.role, gateway_role=gateway),
            *gateway_binding_barrier_grants(db.schema, gateway),
            *gateway_abort_grants(db.schema, gateway),
            *gateway_realtime_fence_grants(db.schema, gateway),
            *gateway_realtime_pcm_profile_grants(db.schema, gateway),
            *gateway_realtime_stream_claim_grants(db.schema, gateway),
            *gateway_realtime_asr_segment_grants(db.schema, gateway),
            *realtime_tts_profile_grants(db.schema, gateway),
            *gateway_realtime_tts_unit_grants(db.schema, gateway),
        ):
            db.admin.execute(grant)
        settings = _settings(db, api_dsn.get_secret_value(), asr_recipe).model_copy(
            update={
                "realtime_tts_enabled": "true",
                "realtime_tts_recipe_file": tts_recipe,
                "realtime_duplex_recipe_file": duplex_recipe,
                "realtime_deployment_id": duplex.setup.deployment_id,
            }
        )
        pool = gateway_pool(gateway_dsn.get_secret_value(), schema=db.schema)
        with pool, TestClient(create_app(settings=settings), base_url="http://localhost") as client:
            created = client.post(_SESSIONS, json=duplex.intent.request)
            assert created.status_code == 201, created.text
            store = duplex.store()
            sid = created.json()["id"]
            address = (duplex.setup.deployment_id, sid, "conn-operations")
            admission = store.reserve_connection(*address)
            bodies = build_realtime_submit_requests(store.read_stream_handoff(*address))
            asr, tts = (
                submit_request_from_payload(body, output_stream_id=derived_stream_id_for(body))
                for body in bodies
            )
            ledger = PostgresSubmissionLedger(pool, enforce_binding_barrier=True)
            for request in (asr, tts):
                at = admission.admitted_at
                intent = SubmissionIntent(
                    request.identity,
                    at,
                    at,
                    request.request_digest,
                    output_stream_id=request.output_stream_id,
                )
                assert ledger.add(intent, request_document=request.request_document) is None

            session = store.get(duplex.setup.deployment_id, sid)
            opening = _stream_open(asr.identity, admission)
            scope = _target(asr.identity)
            claim = ledger.claim_realtime_stream(opening, **scope)
            parameters = session.plan.effective_configuration["parameters"]["asr"]
            segment = RealtimeAsrSegmentIntent(
                segment_seq=0,
                start_sample=0,
                end_sample=claim.pcm.sample_rate_hz // 10,
                sample_rate_hz=claim.pcm.sample_rate_hz,
                wire_pcm_digest="sha256:" + "a" * 64,
                native_pcm_digest="sha256:" + "b" * 64,
                native_sample_count=1600,
                policy=AsrPolicy(
                    asr.identity.policy_revision_id,
                    language=parameters["language"],
                    timeout_seconds=parameters["final_deadline_ms"] / 1000,
                ),
                served_model="synthetic-asr",
            )
            dispatch = ledger.begin_realtime_asr_segment(opening, claim, segment, **scope)
            ledger.record_realtime_asr_segment_terminal(
                dispatch,
                engine_request_id=dispatch.engine_request_id,
                policy_digest=dispatch.intent.policy.digest,
                **scope,
            )
            yield DuplexOperations(client, db, store, ledger, session, asr.identity, tts.identity)


@pytest.mark.parametrize("other_status", ["cancelled", "failed"])
def test_duplex_rest_resolves_both_original_stage_operations(
    duplex_operations: DuplexOperations, other_status: str
) -> None:
    duplex = duplex_operations
    private = duplex.asr.operation_id
    assert private == duplex.tts.operation_id
    assert duplex.client.get(f"{_OPERATIONS}/{private}").status_code == 404
    for lane, status in (("asr", "running"), ("tts", "accepted")):
        operation = duplex.get(duplex.operation_path(lane))
        assert (operation["kind"], operation["status"], operation["session_id"]) == (
            lane,
            status,
            duplex.session.session_id,
        )

    close = duplex.client.post(f"{duplex.session_path}/cancellations", json={"mode": "drain"})
    assert close.status_code == 202, close.text
    stopped = duplex.ledger.finalize_realtime_asr(
        duplex.asr.submit_intent_id, **_target(duplex.asr)
    )
    assert stopped is not None and stopped.execution_state is ExecutionState.SUCCEEDED
    assert duplex.reconcile().status == "draining"
    success = duplex.get(duplex.operation_path("asr"))
    draining = duplex.get(duplex.session_path)
    assert (draining["status"], draining["cleanup_state"]) == ("draining", "pending")
    assert (success["status"], success["cleanup_state"]) == ("succeeded", "complete")
    assert draining["terminal_operations"] == [
        {
            "operation_id": f"{private}-asr",
            "kind": "asr",
            "status": "succeeded",
            "cleanup_state": "complete",
            "receipt_id": success["receipt"]["receipt_id"],
        }
    ]

    if other_status == "cancelled":
        abort = duplex.client.post(f"{duplex.session_path}/cancellations", json={"mode": "abort"})
        assert abort.status_code == 202, abort.text
        fenced = duplex.ledger.finalize_realtime_tts(
            duplex.tts.submit_intent_id, **_target(duplex.tts)
        )
        assert fenced is not None and fenced.error_code is not None
        assert fenced.error_code.value == "gateway_barrier_fenced"
    else:
        # Inject a deterministic rejection of the original TTS submit before any native send.
        assert (
            duplex.db.admin.execute(
                "UPDATE submit_intents SET execution_state = 'failed', "
                "cleanup_state = 'not_required', error_code = 'invalid_execution_request', "
                "version = version + 1 WHERE submit_intent_id = %s "
                "AND execution_state = 'submitting' AND dispatched_at_us IS NULL",
                (duplex.tts.submit_intent_id,),
            ).rowcount
            == 1
        )

    assert duplex.reconcile().cleanup_complete
    final = duplex.get(duplex.session_path)
    assert final["status"] == ("closed" if other_status == "cancelled" else "failed")
    assert final["cleanup_state"] == "complete"
    assert final["terminal_operations"] == [
        draining["terminal_operations"][0],
        {
            "operation_id": f"{private}-tts",
            "kind": "tts",
            "status": other_status,
            "cleanup_state": "complete",
            "receipt_id": None,
        },
    ]
    assert duplex.get(duplex.operation_path("asr")) == success
    operation = duplex.get(duplex.operation_path("tts"))
    assert (operation["id"], operation["status"], operation["cleanup_state"]) == (
        f"{private}-tts",
        other_status,
        "complete",
    )
    assert operation["receipt"] is None


def test_duplex_rest_rejects_execution_evidence_from_another_epoch(
    duplex_operations: DuplexOperations,
) -> None:
    duplex = duplex_operations
    before = duplex.get(duplex.operation_path("asr"))
    parameters = (duplex.asr.submit_intent_id,)
    mutate_epoch = (
        "UPDATE gateway_realtime_asr_segments SET stream_epoch = %s WHERE submit_intent_id = %s"
    )
    assert duplex.db.admin.execute(mutate_epoch, (2, *parameters)).rowcount == 1
    try:
        operation = duplex.client.get(duplex.operation_path("asr"))
        assert operation.status_code == 503, operation.text
        assert operation.json()["error"]["code"] == "operation_unavailable"
        session = duplex.client.get(duplex.session_path)
        assert session.status_code == 503, session.text
        assert session.json()["error"]["code"] == "realtime_session_unavailable"
    finally:
        assert duplex.db.admin.execute(mutate_epoch, (1, *parameters)).rowcount == 1
    assert duplex.get(duplex.operation_path("asr")) == before

"""Audited capacity changes use the original managed runtime transaction rows."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace

import pytest
from psycopg.conninfo import make_conninfo
from tests.fake.admission import COMMAND as ADMIT
from tests.fake.runtime_intents import COMMAND, HOST, PLAN, REQUEST
from tests.integration.test_coordination_foundation import foundation as foundation
from tests.integration.test_production_runtime_intents import RuntimeDatabase
from tests.integration.test_production_runtime_intents import runtime_database as runtime_database
from tests.integration.test_runtime_observations import _command, _receipt, _wire
from tests.integration.test_tts_durable_pg import database as database

from speechnexus_backend.speech.domain.runtime_intents import (
    RuntimeCapacityBudget,
    runtime_timestamp_us,
)
from speechnexus_backend.speech.infrastructure.admission_postgres import (
    PostgresAdmissionTransactions,
)
from speechnexus_backend.speech.infrastructure.postgres_pool import speech_pool
from speechnexus_backend.speech.infrastructure.runtime_budget_amendment import (
    BudgetAmendment,
    BudgetProcessIdentity,
    NativeBudgetObservation,
    PostgresRuntimeBudgetAmendments,
    runtime_budget_amendment_grants,
)
from speechnexus_backend.speech.infrastructure.runtime_codec import _sha
from speechnexus_backend.speech.infrastructure.runtime_observation_codec import prepare_observation

pytestmark = pytest.mark.integration


@pytest.fixture
def budget_store(runtime_database: RuntimeDatabase) -> Iterator[PostgresRuntimeBudgetAmendments]:
    db = runtime_database.foundation.database
    role = db.schema + "_budget"
    db.query(f"""CREATE ROLE "{role}" LOGIN PASSWORD 'synthetic_budget_test'""")
    pool = speech_pool(
        make_conninfo(db.url, user=role, password="synthetic_budget_test"), schema=db.schema
    )
    try:
        for statement in runtime_budget_amendment_grants(db.schema, role):
            db.query(statement)
        pool.open()
        yield PostgresRuntimeBudgetAmendments(pool)
    finally:
        pool.close()
        db.query(f'DROP OWNED BY "{role}"')
        db.query(f'DROP ROLE "{role}"')


@pytest.mark.parametrize("next_to_revision", ["stop", "already_admitted", "admit_after"])
def test_budget_revision_preserves_original_prepare_and_lease_identity(
    runtime_database: RuntimeDatabase,
    budget_store: PostgresRuntimeBudgetAmendments,
    next_to_revision: str,
) -> None:
    runtime = runtime_database
    db = runtime.foundation.database
    assert runtime.pool is not None
    plan = replace(PLAN, max_slots=1, realtime_reserved_slots=0)
    created = runtime.port.create_runtime_intent(replace(COMMAND, approved_plan=plan))
    assert created.outcome == "committed" and created.fact is not None
    wire = _wire(runtime)
    wire["native_runtime_evidence"] = {
        "image_digest": "sha256:" + "1" * 64,
        "template_digest": "sha256:" + "2" * 64,
        "controller_artifact_digest": "sha256:" + "3" * 64,
        "native_auth_kind": "vllm_api_key_v1",
        "observed_at": wire["updated_at"],
    }
    ready = runtime.port.observe_runtime(_command(wire, receipt=_receipt(runtime)))
    assert ready.outcome == "committed" and ready.fact is not None
    admission = PostgresAdmissionTransactions(runtime.pool, max_command_bytes=1048576)
    expires = runtime.now() + 60_000_000
    command = replace(
        ADMIT,
        request=replace(ADMIT.request, deadline_at_us=expires),
        approved_recipe=replace(
            ADMIT.approved_recipe,
            admission_expires_at_us=expires,
            stages=(replace(ADMIT.approved_recipe.stages[0], runtime_plan=plan),),
        ),
    )
    initial_version = 2
    original_lease = None
    if next_to_revision == "already_admitted":
        admitted = admission.admit_recipe(command)
        assert admitted.fact is not None
        assert admitted.fact.reservations[0].physical == plan.per_slot
        original_lease = db.query("SELECT * FROM admission_leases")
        initial_version += 1
    budget = RuntimeCapacityBudget(
        replace(plan.steady, unified_physical_memory_bytes=8),
        replace(plan.per_slot, cpu_decode_millicores=10),
    )
    intent = BudgetAmendment(
        "lower-single-slot",
        REQUEST.identity,
        ready.fact.request_digest,
        COMMAND.owner_id,
        expected_instance_version=initial_version,
        budget=budget,
    )
    target = BudgetProcessIdentity(
        "starting-pod-uid", "starting-container-id", runtime_timestamp_us(wire["created_at"])
    )
    proof = NativeBudgetObservation(
        _sha(prepare_observation(wire).semantic_document),
        target,
        target,
        memory_max_bytes=11,
        cpu_max_millicores=110,
        verified_at_us=runtime.now(),
    )
    store = budget_store
    snapshot = runtime.snapshot()
    for bad, expected in (
        (replace(proof, observed=replace(target, pod_uid="other-pod")), "reconciliation_required"),
        (
            replace(proof, observed=replace(target, container_id="other-container")),
            "reconciliation_required",
        ),
        (replace(proof, memory_max_bytes=12), "capacity_exhausted"),
        (replace(proof, cpu_max_millicores=111), "capacity_exhausted"),
    ):
        assert store.commit(intent, bad).error_code == expected
        assert runtime.snapshot() == snapshot

    assert (
        store.commit(replace(intent, expected_instance_version=1), proof).error_code
        == "version_conflict"
    )
    assert store.commit(intent, proof).outcome == "committed"
    assert store.commit(intent, proof).outcome == "replayed"
    assert (
        store.commit(intent, replace(proof, cpu_max_millicores=109)).error_code == "intent_conflict"
    )
    assert runtime.port.query_runtime_intent(REQUEST.identity).fact == ready.fact
    before_slot = plan.per_slot.unified_physical_memory_bytes if original_lease else 0
    assert db.query("SELECT held_unified_physical_memory_bytes AS memory FROM host_nodes") == [
        {"memory": HOST.held.unified_physical_memory_bytes + 8 + before_slot}
    ]
    assert db.query(
        "SELECT steady_unified_physical_memory_bytes AS memory, "
        "per_slot_cpu_decode_millicores AS cpu "
        "FROM engine_instances WHERE instance_id = %s",
        (REQUEST.instance_id,),
    ) == [{"memory": 8, "cpu": 10}]
    if next_to_revision == "already_admitted":
        assert db.query("SELECT * FROM admission_leases") == original_lease
        assert admission.admit_recipe(command).outcome == "replayed"
        return
    if next_to_revision == "admit_after":
        stage = replace(command.request.stages[0], expected_instance_version=initial_version + 1)
        updated = replace(command, request=replace(command.request, stages=(stage,)))
        admitted = admission.admit_recipe(updated)
        assert admitted.fact is not None
        assert admitted.fact.reservations[0].physical == budget.per_slot
        return
    stop = replace(
        COMMAND,
        request=replace(REQUEST, action="stop", intent_id="runtime-stop"),
        expected_head_version=1,
        approved_plan=None,
    )
    assert runtime.port.create_runtime_intent(stop).outcome == "committed"
    result = runtime.port.observe_runtime(
        _command(_wire(runtime, stop.request, observed="stopped"), instance_version=4)
    )
    assert result.outcome == "committed"
    assert db.query("SELECT held_unified_physical_memory_bytes AS memory FROM host_nodes") == [
        {"memory": HOST.held.unified_physical_memory_bytes}
    ]
    assert db.query("SELECT revision_id FROM runtime_budget_revisions") == [
        {"revision_id": "lower-single-slot"}
    ]

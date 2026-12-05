"""Complete resource decisions and canonical context; no scheduler/GPU qualification."""

from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from speechnexus_contracts import ContractValidationError

from speechnexus_backend.speech.domain.admission import (
    AdmissionDecision,
    AdmissionFact,
    AdmissionIdentity,
    AdmissionRejectedError,
    AdmissionResult,
    AdmitRecipe,
    ApprovedAdmissionRecipe,
    ApprovedDuplexAdmissionRecipe,
    ApprovedStage,
    OriginalBusinessCommand,
    decide_admission,
    require_live_authority,
    unknown,
)
from speechnexus_backend.speech.domain.capacity import PhysicalResources
from speechnexus_backend.speech.domain.owners import MAX_VERSION
from speechnexus_backend.speech.domain.runtime_observations import (
    DEFAULT_READINESS_FRESHNESS_US,
    READINESS_VALID,
)
from speechnexus_backend.speech.infrastructure.admission_codec import (
    business_command_from_value,
    prepare_admission,
    request_from_wire,
    request_to_wire,
    validate_business_command,
)
from tests.fake.admission import (
    ADMISSION,
    APPROVED,
    BUSINESS,
    COMMAND,
    DOCUMENT,
    HOSTS,
    POOLS,
    QUOTA,
    RUNTIMES,
    STAGE,
)
from tests.fake.runtime_intents import NOW, PLAN


def _decide(command: AdmitRecipe = COMMAND, **changes: Any) -> AdmissionDecision:
    facts: dict[str, Any] = {
        "quota": QUOTA,
        "pools": POOLS,
        "hosts": HOSTS,
        "runtimes": RUNTIMES,
        "now_us": NOW,
    }
    facts.update(changes)
    return decide_admission(command, **facts)


def test_reserves_only_stage_increments_and_preserves_baseline_and_quarantine() -> None:
    decision = _decide()
    assert decision.reservations[0].physical == PLAN.per_slot
    assert decision.host_held == (("host-test", HOSTS[0].held.add(PLAN.per_slot)),)
    assert decision.instance_held_slots == ((STAGE.instance_key, 1),)
    assert HOSTS[0].held != PLAN.per_slot and HOSTS[0].quarantined.values[0] == 7


def test_expired_readiness_rejects_new_admission_even_when_instance_remains_ready() -> None:
    expiry = NOW + 100
    runtime = replace(RUNTIMES[0], readiness=replace(RUNTIMES[0].readiness, expires_at_us=expiry))

    fresh = _decide(runtimes=(runtime,), now_us=expiry - 1)
    assert fresh.reservations[0].stage == STAGE

    # A ready instance and its earlier observation are not a renewed receipt.
    # Elapsed validity keeps its own code: the instance is still the right one, so
    # re-signing the receipt admits the same request (#828).
    assert runtime.instance.instance_state == "ready"
    for now_us in (expiry, expiry + 1):
        with pytest.raises(AdmissionRejectedError, match="readiness_expired"):
            _decide(runtimes=(runtime,), now_us=now_us)
    # A receipt for another instance generation is a different fact: only a fresh
    # observation reconciles it, so it must not borrow the recoverable code.
    stale = replace(RUNTIMES[0], readiness=replace(RUNTIMES[0].readiness, fencing_token=99))
    with pytest.raises(AdmissionRejectedError, match="reconciliation_required"):
        _decide(runtimes=(stale,), now_us=NOW)


def test_all_stages_sharing_generation_accumulate_every_dimension_once() -> None:
    second = replace(
        STAGE, stage_id="stage-review", lease_id="lease-admit-review", reserved_slots=2
    )
    command = replace(
        COMMAND,
        request=replace(ADMISSION, stages=(second, STAGE)),
        approved_recipe=replace(
            APPROVED, stages=(*APPROVED.stages, ApprovedStage(second.stage_id, 2, PLAN))
        ),
    )
    decision = _decide(command)
    assert [r.stage.stage_id for r in decision.reservations] == ["stage-main", "stage-review"]
    assert decision.host_held == (("host-test", HOSTS[0].held.add(PLAN.per_slot.scaled(3))),)
    assert decision.instance_held_slots == ((STAGE.instance_key, 3),)


@pytest.fixture
def asr_recipe() -> ApprovedAdmissionRecipe:
    binding = replace(
        PLAN.binding,
        binding_revision_id="binding-asr",
        manifest_id="manifest-asr",
        pool_id="asr-realtime",
        target_node_id="host-asr",
        gateway_id="gateway-asr",
    )
    return replace(
        APPROVED,
        binding_revision_id=binding.binding_revision_id,
        manifest_id=binding.manifest_id,
        recipe_digest="sha256:" + "a" * 64,
        stages=(ApprovedStage("stage-review", 1, replace(PLAN, binding=binding)),),
    )


def test_duplex_admits_independent_stage_pins_with_one_attempt(
    asr_recipe: ApprovedAdmissionRecipe,
) -> None:
    tts_recipe = replace(APPROVED, admission_expires_at_us=NOW + 100)
    duplex = ApprovedDuplexAdmissionRecipe(asr=asr_recipe, tts=tts_recipe)
    asr_stage = asr_recipe.stages[0]
    asr_plan = asr_stage.runtime_plan
    asr_binding = asr_plan.binding
    assert duplex.stages == (asr_stage, APPROVED.stages[0])
    assert duplex.stages[0] is asr_stage
    assert duplex.stages[1] is APPROVED.stages[0]
    assert (
        duplex.recipe_digest == ApprovedDuplexAdmissionRecipe(asr_recipe, tts_recipe).recipe_digest
    )
    for component in ("asr", "tts"):
        changed_component = replace(getattr(duplex, component), recipe_digest="sha256:" + "b" * 64)
        assert (
            replace(duplex, **{component: changed_component}).recipe_digest != duplex.recipe_digest
        )

    asr_allocation = replace(
        STAGE,
        stage_id=asr_stage.stage_id,
        lease_id="lease-admit-review",
        pool_id=asr_binding.pool_id,
        host_node_id=asr_binding.target_node_id,
        gateway_id=asr_binding.gateway_id,
        instance_id="instance-asr",
    )
    asr_authority = replace(ADMISSION.authorities[0], pool_id=asr_binding.pool_id)
    request = replace(
        ADMISSION,
        binding_revision_id=asr_recipe.binding_revision_id,
        manifest_id=asr_recipe.manifest_id,
        recipe_digest=duplex.recipe_digest,
        stages=(STAGE, asr_allocation),
        authorities=(*ADMISSION.authorities, asr_authority),
    )
    command = AdmitRecipe(request, BUSINESS, duplex)
    tts_runtime = RUNTIMES[0]
    asr_runtime = replace(
        tts_runtime,
        instance=replace(
            tts_runtime.instance, instance_id=asr_allocation.instance_id, plan=asr_plan
        ),
        head=replace(tts_runtime.head, instance_id=asr_allocation.instance_id),
        observation=replace(
            tts_runtime.observation, binding=asr_binding, instance_id=asr_allocation.instance_id
        ),
        readiness=replace(
            tts_runtime.readiness, binding=asr_binding, instance_id=asr_allocation.instance_id
        ),
    )
    asr_host = replace(HOSTS[0], node_id=asr_allocation.host_node_id)
    facts = {
        "pools": (
            *POOLS,
            replace(POOLS[0], ownership=replace(POOLS[0].ownership, pool_id=asr_binding.pool_id)),
        ),
        "hosts": (*HOSTS, asr_host),
    }
    decision = _decide(command, runtimes=(tts_runtime, asr_runtime), **facts)
    assert tuple(reservation.stage for reservation in decision.reservations) == (
        STAGE,
        asr_allocation,
    )
    assert decision.instance_held_slots == (
        (asr_allocation.instance_key, 1),
        (STAGE.instance_key, 1),
    )
    assert decision.host_held == (
        (asr_host.node_id, asr_host.held.add(asr_plan.per_slot)),
        (HOSTS[0].node_id, HOSTS[0].held.add(PLAN.per_slot)),
    )
    assert decision.quota_held_attempts == QUOTA.held_attempts + 1

    wrong_tts_binding = replace(
        PLAN.binding,
        binding_revision_id=asr_recipe.binding_revision_id,
        manifest_id=asr_recipe.manifest_id,
    )
    wrong_tts_runtime = replace(
        tts_runtime,
        instance=replace(tts_runtime.instance, plan=replace(PLAN, binding=wrong_tts_binding)),
        observation=replace(tts_runtime.observation, binding=wrong_tts_binding),
        readiness=replace(tts_runtime.readiness, binding=wrong_tts_binding),
    )
    with pytest.raises(AdmissionRejectedError, match="recipe_mismatch"):
        _decide(command, runtimes=(wrong_tts_runtime, asr_runtime), **facts)
    with pytest.raises(AdmissionRejectedError, match="policy_or_resource_disabled"):
        _decide(command, runtimes=(tts_runtime, asr_runtime), now_us=NOW + 100, **facts)


@pytest.mark.parametrize(
    "change", ["class", "stage-class", "pool", "policy", "quota", "duplicate-stage", "stage-limit"]
)
def test_duplex_rejects_incompatible_component_approvals(
    asr_recipe: ApprovedAdmissionRecipe, change: str
) -> None:
    tts_stage = APPROVED.stages[0]
    invalid = {
        "class": replace(APPROVED, service_class="interactive"),
        "stage-class": replace(
            APPROVED,
            stages=(replace(tts_stage, runtime_plan=replace(PLAN, service_class="interactive")),),
        ),
        "pool": replace(
            APPROVED,
            stages=(
                replace(
                    tts_stage,
                    runtime_plan=replace(
                        PLAN, binding=replace(PLAN.binding, pool_id="asr-realtime")
                    ),
                ),
            ),
        ),
        "policy": replace(APPROVED, policy_revision_id="other-policy"),
        "quota": replace(APPROVED, quota_dimensions=frozenset({"concurrent_attempts", "audio_ms"})),
        "duplicate-stage": replace(APPROVED, stages=(replace(tts_stage, stage_id="stage-review"),)),
        "stage-limit": replace(
            APPROVED, stages=tuple(replace(tts_stage, stage_id=f"stage-tts-{i}") for i in range(64))
        ),
    }[change]
    with pytest.raises(ValueError, match="Duplex admission"):
        ApprovedDuplexAdmissionRecipe(asr_recipe, invalid)


def test_single_recipe_rejects_mixed_binding_revisions(asr_recipe: ApprovedAdmissionRecipe) -> None:
    with pytest.raises(ValueError, match="Stage plan does not belong to the approved recipe"):
        replace(APPROVED, stages=(*APPROVED.stages, *asr_recipe.stages))


@pytest.mark.parametrize("change", ["missing", "extra", "digest", "binding", "policy", "class"])
def test_recipe_must_match_exact_approved_stage_set_and_revision(change: str) -> None:
    approved = {
        "missing": replace(
            APPROVED, stages=(*APPROVED.stages, ApprovedStage("stage-review", 1, PLAN))
        ),
        "extra": replace(APPROVED, stages=(ApprovedStage("stage-other", 1, PLAN),)),
        "digest": replace(APPROVED, recipe_digest="sha256:" + "a" * 64),
        "binding": replace(
            APPROVED,
            manifest_id="other-manifest",
            stages=(
                ApprovedStage(
                    "stage-main",
                    1,
                    replace(PLAN, binding=replace(PLAN.binding, manifest_id="other-manifest")),
                ),
            ),
        ),
        "policy": replace(APPROVED, policy_revision_id="other-policy"),
        "class": replace(APPROVED, service_class="batch"),
    }[change]
    with pytest.raises(AdmissionRejectedError, match="recipe_mismatch"):
        _decide(replace(COMMAND, approved_recipe=approved))


@pytest.mark.parametrize("dimension", ["generated_samples", "input_bytes", "audio_duration_us"])
def test_unknown_business_quota_dimension_is_never_treated_as_zero(dimension: str) -> None:
    command = replace(
        COMMAND,
        approved_recipe=replace(
            APPROVED, quota_dimensions=frozenset({"concurrent_attempts", dimension})
        ),
    )
    with pytest.raises(AdmissionRejectedError, match="policy_or_resource_disabled"):
        _decide(command)


@pytest.mark.parametrize("dimension", [0, 3, 4, 5])
def test_each_unified_host_dimension_includes_quarantined_occupancy(dimension: int) -> None:
    host = HOSTS[0]
    values = list(host.capacity.values)
    values[dimension] = (
        host.held.values[dimension]
        + host.quarantined.values[dimension]
        + PLAN.per_slot.values[dimension]
        - 1
    )
    host = replace(host, capacity=PhysicalResources(*values))
    with pytest.raises(AdmissionRejectedError, match="capacity_exhausted"):
        _decide(hosts=(host,))


@pytest.mark.parametrize("dimension", [1, 2, 3, 4, 5])
def test_discrete_memory_and_auxiliary_dimensions_are_independent(dimension: int) -> None:
    peak = PhysicalResources(0, 20, 10, 200, 10, 50)
    steady = PhysicalResources(0, 10, 5, 100, 5, 25)
    per_slot = PhysicalResources(0, 3, 2, 20, 2, 5)
    plan = replace(
        PLAN,
        memory_architecture="discrete_device_memory",
        peak=peak,
        steady=steady,
        per_slot=per_slot,
    )
    held, quarantined = steady, PhysicalResources(0, 7, 3, 20, 2, 3)
    limits = [0, 100, 100, 2000, 100, 1000]
    limits[dimension] = (
        held.values[dimension] + quarantined.values[dimension] + per_slot.values[dimension] - 1
    )
    host = replace(
        HOSTS[0],
        memory_architecture="discrete_device_memory",
        capacity=PhysicalResources(*limits),
        held=held,
        quarantined=quarantined,
    )
    runtime = RUNTIMES[0]
    runtime = replace(
        runtime,
        instance=replace(runtime.instance, plan=plan),
        observation=replace(
            runtime.observation, reserved_memory=plan.memory, observed_peak_memory=plan.memory.peak
        ),
    )
    command = replace(
        COMMAND, approved_recipe=replace(APPROVED, stages=(ApprovedStage("stage-main", 1, plan),))
    )
    with pytest.raises(AdmissionRejectedError, match="capacity_exhausted"):
        _decide(command, hosts=(host,), runtimes=(runtime,))


def test_batch_floor_is_not_charged_again_when_realtime_occupies_it() -> None:
    runtime = replace(RUNTIMES[0], instance=replace(RUNTIMES[0].instance, held_slots=1))
    command = replace(
        COMMAND,
        request=replace(
            ADMISSION, service_class="batch", stages=(replace(STAGE, reserved_slots=3),)
        ),
        approved_recipe=replace(APPROVED, service_class="batch"),
    )
    assert _decide(command, runtimes=(runtime,)).instance_held_slots[0][1] == 4
    too_much = replace(
        command, request=replace(command.request, stages=(replace(STAGE, reserved_slots=4),))
    )
    with pytest.raises(AdmissionRejectedError, match="capacity_exhausted"):
        _decide(too_much)


def test_realtime_can_use_all_slots_but_quarantined_batch_keeps_its_charge() -> None:
    full = replace(COMMAND, request=replace(ADMISSION, stages=(replace(STAGE, reserved_slots=4),)))
    assert _decide(full).instance_held_slots[0][1] == 4
    runtime = replace(
        RUNTIMES[0], instance=replace(RUNTIMES[0].instance, quarantined_slots=1), batch_slots=1
    )
    batch = replace(
        COMMAND,
        request=replace(
            ADMISSION, service_class="batch", stages=(replace(STAGE, reserved_slots=3),)
        ),
        approved_recipe=replace(APPROVED, service_class="batch"),
    )
    with pytest.raises(AdmissionRejectedError, match="capacity_exhausted"):
        _decide(batch, runtimes=(runtime,))


def test_releasing_a_never_dispatched_lease_is_what_lets_the_next_batch_job_in() -> None:
    """#1248: the four counters are the admission's input, not a diagnostic.

    A batch instance whose slots are all held -- the shape a lease left behind by a
    Job that terminated before dispatch produces -- answers ``capacity_exhausted``.
    The same instance with the numbers a release returns admits the next Job. This
    is the decision side of the case; ``tests/integration/test_lease_reconciliation.py``
    proves the release really moves those numbers on PostgreSQL and InnoDB.
    """
    held, batch = 4, 4
    blocked = replace(
        RUNTIMES[0], instance=replace(RUNTIMES[0].instance, held_slots=held), batch_slots=batch
    )
    with pytest.raises(AdmissionRejectedError, match="capacity_exhausted"):
        _decide(runtimes=(blocked,))
    released = replace(
        RUNTIMES[0], instance=replace(RUNTIMES[0].instance, held_slots=0), batch_slots=0
    )
    assert _decide(runtimes=(released,)).instance_held_slots == ((STAGE.instance_key, 1),)


@pytest.mark.parametrize("part", ["owner", "approval", "readiness", "request"])
def test_authority_windows_are_rechecked_after_waits(part: str) -> None:
    command = replace(
        COMMAND,
        request=replace(ADMISSION, deadline_at_us=NOW + 120000000),
        approved_recipe=replace(APPROVED, admission_expires_at_us=NOW + 120000000),
    )
    pools = (
        replace(POOLS[0], ownership=replace(POOLS[0].ownership, expires_at_us=NOW + 120000000)),
    )
    runtime = replace(
        RUNTIMES[0], readiness=replace(RUNTIMES[0].readiness, expires_at_us=NOW + 120000000)
    )
    code = "readiness_expired"
    if part == "owner":
        pools = POOLS
        code = "stale_fencing_token"
    elif part == "approval":
        command = replace(command, approved_recipe=APPROVED)
        code = "policy_or_resource_disabled"
    elif part == "request":
        command = replace(command, request=replace(ADMISSION, deadline_at_us=NOW + 60000000))
        code = "lease_not_active"
    else:
        runtime = RUNTIMES[0]
    with pytest.raises(AdmissionRejectedError, match=code):
        require_live_authority(command, pools, (runtime,), NOW + 60000000)


def test_an_explicitly_voided_receipt_refuses_admission_and_names_the_generation() -> None:
    """#1286: the coordinator voided this generation's receipt, so it admits nothing.

    The receipt's own window still has hours left -- that gap between "the report says
    invalid" and "the create path says yes" is exactly what the void closes. The refusal
    names the generation, not ``readiness_expired``/``readiness_unobserved``: those would
    send the operator after a window that never elapsed.
    """
    receipt = RUNTIMES[0].readiness
    voided = replace(RUNTIMES[0], readiness_voided_at_us=receipt.verified_at_us)
    with pytest.raises(AdmissionRejectedError, match="instance_generation_mismatch"):
        require_live_authority(COMMAND, POOLS, (voided,), NOW)
    # The same instant without the void is admitted: the void is what refuses, not the window.
    require_live_authority(COMMAND, POOLS, (RUNTIMES[0],), NOW)


def test_a_voided_receipt_reports_the_generation_rather_than_an_expired_window() -> None:
    # Ordering matters: a receipt that is both voided and elapsed must answer the fact
    # the operator can act on (a generation disagreement), not the clock.
    receipt = replace(RUNTIMES[0].readiness, expires_at_us=NOW)
    runtime = replace(
        RUNTIMES[0], readiness=receipt, readiness_voided_at_us=receipt.verified_at_us + 1
    )
    with pytest.raises(AdmissionRejectedError, match="instance_generation_mismatch"):
        require_live_authority(COMMAND, POOLS, (runtime,), NOW)
    elapsed_only = replace(RUNTIMES[0], readiness=receipt)
    with pytest.raises(AdmissionRejectedError, match="readiness_expired"):
        require_live_authority(COMMAND, POOLS, (elapsed_only,), NOW)


def test_a_receipt_signed_after_the_void_is_admitted_again() -> None:
    """作废不是永久毒化:覆盖靠时间序,不靠撤销动作.

    A successful renewal signs a receipt after the void; the one rule
    (``voided_at_us >= receipt.verified_at_us``) stops applying it. Deleting the void
    row is not part of recovery, and there is no grant to do so.
    """
    receipt = RUNTIMES[0].readiness
    void = receipt.verified_at_us
    refreshed = replace(
        RUNTIMES[0],
        instance=replace(RUNTIMES[0].instance, ready_at_us=void + 5),
        readiness=replace(receipt, verified_at_us=void + 1),
        readiness_voided_at_us=void,
    )
    require_live_authority(COMMAND, POOLS, (refreshed,), NOW)


@pytest.mark.parametrize(
    "kind", ["generation", "version", "stop", "observation", "unready", "peak", "host", "template"]
)
def test_generation_state_and_server_plan_cannot_be_replaced_by_ready_string(kind: str) -> None:
    runtime = RUNTIMES[0]
    host = HOSTS[0]
    code = "policy_or_resource_disabled"
    if kind == "generation":
        runtime = replace(
            runtime, head=replace(runtime.head, current_generation=2, generation_high_water=2)
        )
        code = "recipe_mismatch"
    elif kind == "version":
        runtime = replace(runtime, instance=replace(runtime.instance, version=3))
        code = "version_conflict"
    elif kind == "stop":
        runtime = replace(runtime, head=replace(runtime.head, stop_intent_id="stop-pending"))
    elif kind == "observation":
        runtime = replace(runtime, head=replace(runtime.head, prepare_intent_id="other-prepare"))
        code = "recipe_mismatch"
    elif kind == "unready":
        runtime = replace(runtime, instance=replace(runtime.instance, instance_state="warming_up"))
    elif kind == "peak":
        runtime = replace(runtime, instance=replace(runtime.instance, base_budget_kind="peak"))
    elif kind == "host":
        host = replace(host, node_state="quarantined")
    else:
        runtime = replace(
            runtime,
            instance=replace(
                runtime.instance, plan=replace(PLAN, per_slot=PLAN.per_slot.scaled(2))
            ),
        )
        code = "recipe_mismatch"
    with pytest.raises(AdmissionRejectedError, match=code):
        _decide(runtimes=(runtime,), hosts=(host,))


@pytest.mark.parametrize("field", ["quota", "instance", "host"])
def test_exhausted_versions_do_not_wrap(field: str) -> None:
    changes: dict[str, Any] = {}
    command = COMMAND
    if field == "quota":
        changes["quota"] = replace(QUOTA, version=MAX_VERSION)
        command = replace(COMMAND, request=replace(ADMISSION, expected_quota_version=MAX_VERSION))
    elif field == "instance":
        changes["runtimes"] = (
            replace(RUNTIMES[0], instance=replace(RUNTIMES[0].instance, version=MAX_VERSION)),
        )
        command = replace(
            COMMAND,
            request=replace(
                ADMISSION, stages=(replace(STAGE, expected_instance_version=MAX_VERSION),)
            ),
        )
    else:
        changes["hosts"] = (replace(HOSTS[0], version=MAX_VERSION),)
    with pytest.raises(AdmissionRejectedError, match="invalid_counter"):
        _decide(command, **changes)


def test_quota_counts_held_and_quarantined_attempts() -> None:
    with pytest.raises(AdmissionRejectedError, match="quota_exceeded"):
        _decide(quota=replace(QUOTA, held_attempts=2, quarantined_attempts=2))
    with pytest.raises(AdmissionRejectedError, match="version_conflict"):
        _decide(quota=replace(QUOTA, version=2))


@pytest.mark.parametrize("change", ["stage", "lease", "authorities", "slots", "versions"])
def test_invalid_or_duplicated_request_identity_is_rejected_before_a_transaction(
    change: str,
) -> None:
    with pytest.raises(ValueError):
        if change == "authorities":
            replace(ADMISSION, authorities=(*ADMISSION.authorities, *ADMISSION.authorities))
        elif change == "slots":
            replace(STAGE, reserved_slots=0)
        elif change == "stage":
            replace(ADMISSION, stages=(STAGE, replace(STAGE, lease_id="other-lease")))
        elif change == "lease":
            replace(ADMISSION, stages=(STAGE, replace(STAGE, stage_id="other-stage")))
        else:
            replace(
                ADMISSION,
                stages=(
                    STAGE,
                    replace(
                        STAGE,
                        stage_id="other-stage",
                        lease_id="other-lease",
                        expected_instance_version=3,
                    ),
                ),
            )


def test_business_canonicalization_preserves_text_and_never_reinterprets_defaults() -> None:
    first = business_command_from_value({"z": 1, "text": "synthetic é"}, max_command_bytes=1024)
    second = business_command_from_value({"text": "synthetic é", "z": 1.0}, max_command_bytes=1024)
    assert first == second
    assert first.document == '{"text":"synthetic é","z":1}'
    changed = business_command_from_value(
        {"text": "synthetic e\u0301", "z": 1}, max_command_bytes=1024
    )
    assert first.request_digest != changed.request_digest
    assert "synthetic é" not in repr(first)
    validate_business_command(first, max_command_bytes=1024)


@pytest.mark.parametrize(
    "value",
    [{"number": float("nan")}, {"number": float("inf")}, {"number": 2**53}, {"text": "\ud800"}, []],
)
def test_invalid_private_json_is_rejected_without_echoing_content(value: Any) -> None:
    with pytest.raises(ValueError, match="Invalid original effective business command"):
        business_command_from_value(value, max_command_bytes=1024)


def test_private_context_must_be_canonical_bounded_and_digest_bound() -> None:
    noncanonical = '{ "synthetic_effective_command": true }'
    command = OriginalBusinessCommand(
        noncanonical, "sha256:" + hashlib.sha256(noncanonical.encode()).hexdigest()
    )
    with pytest.raises(ValueError):
        validate_business_command(command, max_command_bytes=1024)
    with pytest.raises(ValueError):
        validate_business_command(BUSINESS, max_command_bytes=1)
    with pytest.raises(ValueError):
        OriginalBusinessCommand(DOCUMENT, "sha256:" + "a" * 64)


def test_canonical_admission_and_business_digests_have_distinct_meanings() -> None:
    prepared = prepare_admission(COMMAND, max_command_bytes=65536)
    assert prepared.request_digest != BUSINESS.request_digest
    assert json.loads(prepared.document) == request_to_wire(ADMISSION)
    assert request_from_wire(json.loads(prepared.document), BUSINESS) == ADMISSION
    assert ADMISSION.job.request_digest == BUSINESS.request_digest
    assert DOCUMENT not in repr(prepared)


def test_same_source_admission_example_and_unknown_field_rejection() -> None:
    source = json.loads(
        (
            Path(__file__).resolve().parents[1] / "fixtures/coordination/transaction-examples.json"
        ).read_text()
    )
    value = copy.deepcopy(
        next(c["request"] for c in source["valid_commands"] if c["operation"] == "admit_recipe")
    )
    assert request_to_wire(request_from_wire(value, BUSINESS)) == value
    value["business_command"] = {"synthetic": True}
    with pytest.raises(ContractValidationError):
        request_from_wire(value, BUSINESS)


def test_unknown_and_success_results_cannot_invent_retry_or_partial_success() -> None:
    assert unknown(ADMISSION.identity).recovery == "query_original"
    with pytest.raises(ValueError):
        AdmissionResult(
            "unknown",
            ADMISSION.identity,
            error_code="outcome_unknown",
            recovery="retry_transaction",
        )
    with pytest.raises(ValueError):
        AdmissionResult("committed", ADMISSION.identity)
    with pytest.raises(ValueError):
        AdmissionFact(AdmissionIdentity("operation-admit", "attempt-admit"), (), 1)


def test_a_receipt_nobody_re_signed_inside_the_freshness_window_is_refused() -> None:
    """The window says how long a signature may live, not how long the engine runs."""
    # Verified long ago, expires far in the future: the exact shape that kept
    # admitting work against a stopped engine (#1263).
    unobserved = replace(
        RUNTIMES[0],
        readiness=replace(
            RUNTIMES[0].readiness,
            verified_at_us=NOW - DEFAULT_READINESS_FRESHNESS_US - 1_000_000,
            expires_at_us=NOW + 20 * 60 * 60 * 1_000_000,
        ),
    )

    assert unobserved.readiness.expiry_state(NOW) == READINESS_VALID
    with pytest.raises(AdmissionRejectedError, match="readiness_unobserved"):
        _decide(runtimes=(unobserved,), now_us=NOW)

    # The same request is admitted again once a probe re-signs the same instance.
    resigned = replace(
        unobserved,
        readiness=replace(unobserved.readiness, verified_at_us=NOW - 60 * 1_000_000),
    )
    assert _decide(runtimes=(resigned,), now_us=NOW).reservations[0].stage == STAGE

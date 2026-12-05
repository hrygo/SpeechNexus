from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from speechnexus_backend.speech.application.binding_release_evidence import (
    ReleaseStagePin,
    VerifiedBindingRelease,
)
from speechnexus_backend.speech.domain.admission import (
    AdmissionQuota,
    AdmissionRejectedError,
    ApprovedAdmissionRecipe,
    ApprovedStage,
)
from speechnexus_backend.speech.domain.asr_capacity_renewal import AsrCapacityRenewal
from speechnexus_backend.speech.domain.capacity import PhysicalResources
from speechnexus_backend.speech.domain.owners import OwnerAuthority
from speechnexus_backend.speech.domain.realtime_sessions import RealtimeSession, SessionPlan
from speechnexus_backend.speech.domain.runtime_intents import ApprovedRuntimePlan, RuntimeBinding
from speechnexus_backend.speech.infrastructure.admission_codec import prepare_admission
from speechnexus_backend.speech.infrastructure.realtime_admission_recipe import (
    ApprovedRealtimeRecipe,
    RealtimeAdmissionFacts,
    RealtimeInstanceFact,
    RealtimeStagePin,
    prepare_realtime_admission,
    realtime_admission_identity,
    realtime_connection_command,
)
from speechnexus_portable_sql.clock import to_epoch_us

_NOW = datetime(2026, 12, 2, 12, tzinfo=UTC)
_DIGEST = "sha256:" + "1" * 64
_REPORT_DIGEST = "sha256:" + "2" * 64
_BYTES = 16_384


type _Context = tuple[RealtimeSession, ApprovedRealtimeRecipe, RealtimeAdmissionFacts]


@pytest.fixture
def context() -> _Context:
    stages = (
        RealtimeStagePin("stage-review", "asr_review", "instance-review"),
        RealtimeStagePin("stage-preview", "asr_preview", "instance-preview"),
    )
    resources = PhysicalResources(1, 0, 0, 1, 1, 1)
    runtime = ApprovedRuntimePlan(
        RuntimeBinding(
            "compute", "asr-realtime", "gateway", "template", "binding-rev", "manifest", _DIGEST
        ),
        _DIGEST,
        _REPORT_DIGEST,
        "unified_memory",
        "realtime",
        "resident",
        4,
        2,
        resources,
        resources,
        resources,
    )
    release = VerifiedBindingRelease(
        "binding-rev",
        "manifest",
        "qualification",
        "production",
        _DIGEST,
        _REPORT_DIGEST,
        _DIGEST,
        _NOW - timedelta(days=1),
        _NOW + timedelta(minutes=3),
        tuple(
            ReleaseStagePin(stage.stage_id, _DIGEST, "vllm", _DIGEST, "v1", stage.stage_role)
            for stage in stages
        ),
        runtime.topology_digest,
        runtime.binding.target_node_id,
    )
    approved = ApprovedAdmissionRecipe(
        "binding-rev",
        "manifest",
        _DIGEST,
        "quota-policy",
        "realtime",
        tuple(ApprovedStage(stage.stage_id, 1, runtime) for stage in stages),
        to_epoch_us(_NOW + timedelta(minutes=2)),
        frozenset({"concurrent_attempts"}),
    )
    plan = SessionPlan(
        {"policy_revision": "7", "parameters": {"asr": {"language": "en"}}},
        {"max_session_duration_ms": 30_000},
        {
            "task_kind": "asr_realtime",
            "workspace_id": "workspace",
            "binding_revision_id": release.binding_revision_id,
            "capacity_manifest_id": release.manifest_id,
            "capacity_manifest_digest": release.manifest_digest,
            "qualification_report_id": release.report_id,
            "qualification_report_digest": release.report_digest,
            "recipe_revision": "3",
            "stage_roles": ["asr_preview", "asr_review"],
            "input": {"encoding": "pcm_s16le", "sample_rate_hz": 24_000, "channels": 1},
            "constraints": {"max_admission_wait_ms": 0, "allow_degradation": False},
        },
    )
    return (
        RealtimeSession(
            "session",
            "deployment",
            "workspace",
            _NOW,
            _NOW + timedelta(seconds=10),
            plan,
            "created",
        ),
        ApprovedRealtimeRecipe("workspace", "7", "3", release, approved, stages),
        RealtimeAdmissionFacts(
            AdmissionQuota("workspace", 10, 1, 0, "quota-policy", 4),
            (OwnerAuthority("asr-realtime", "owner", 9),),
            (
                RealtimeInstanceFact("instance-review", 19, 13),
                RealtimeInstanceFact("instance-preview", 12, 8),
            ),
            to_epoch_us(_NOW + timedelta(seconds=1)),
        ),
    )


def test_complete_recipe_freezes_connection_command_and_stage_allocations(
    context: _Context,
) -> None:
    session, approved, facts = context
    command = prepare_realtime_admission(
        session=session,
        connection_id="connection",
        approved=approved,
        live=facts,
        max_command_bytes=_BYTES,
    )
    prepared_command = prepare_admission(command, max_command_bytes=_BYTES)
    request = prepared_command.command.request
    assert request.identity == realtime_admission_identity(session, "connection")
    assert request.job.operation_id == request.identity.operation_id == request.job.job_id
    assert request.job.attempt_id == request.identity.attempt_id
    assert request.job.request_digest == command.business_command.request_digest
    assert request.expected_quota_version == 4
    assert request.deadline_at_us == to_epoch_us(_NOW + timedelta(seconds=31))
    assert request.authorities == facts.authorities
    assert [
        (s.stage_id, s.instance_id, s.instance_generation, s.expected_instance_version)
        for s in request.stages
    ] == [
        ("stage-preview", "instance-preview", 12, 8),
        ("stage-review", "instance-review", 19, 13),
    ]
    assert len({s.lease_id for s in request.stages}) == 2
    original = json.loads(command.business_command.document)
    assert (
        original["kind"],
        original["deployment_id"],
        original["workspace_id"],
        original["session_id"],
        original["connection_id"],
        original["stream_epoch"],
    ) == ("asr_realtime", "deployment", "workspace", "session", "connection", 1)

    assert {k: original[k] for k in realtime_connection_command(session, "connection")} == (
        realtime_connection_command(session, "connection")
    )
    assert original["session_command"] == session.plan.command
    assert original["effective_configuration"] == session.plan.effective_configuration
    assert original["limits"] == session.plan.limits
    assert original["stage_roles"] == {"stage-preview": "asr_preview", "stage-review": "asr_review"}
    assert realtime_admission_identity(session, "next-connection") != request.identity
    assert (
        realtime_admission_identity(
            replace(session, deployment_id="another-deployment"), "connection"
        )
        != request.identity
    )
    reordered = prepare_realtime_admission(
        session=session,
        connection_id="connection",
        approved=replace(approved, stage_pins=approved.stage_pins[::-1]),
        live=replace(facts, instances=facts.instances[::-1]),
        max_command_bytes=_BYTES,
    )
    assert prepare_admission(reordered, max_command_bytes=_BYTES) == prepared_command


@pytest.mark.parametrize(
    ("generation", "fencing_token", "offset", "accepted"),
    [(19, 9, 0, True), (20, 9, 0, False), (19, 10, 0, False), (19, 9, 1, False)],
)
def test_capacity_renewal_for_expired_asr_pins_generation_fence_and_cutoff(
    context: _Context, generation: int, fencing_token: int, offset: int, accepted: bool
) -> None:
    session, base, facts = context
    old_expiry = _NOW + timedelta(minutes=2)
    renewal_expiry = to_epoch_us(old_expiry + timedelta(seconds=1))
    now = old_expiry + timedelta(seconds=offset)
    runtime = base.approved.stages[0].runtime_plan
    renewal = AsrCapacityRenewal(
        renewal_id="renewal-asr",
        renewal_digest="sha256:" + "a" * 64,
        base_recipe_digest=base.approved.recipe_digest,
        basis_report_digest=base.release.report_digest,
        binding=runtime.binding,
        topology_digest=runtime.topology_digest,
        instance_id="instance-review",
        instance_generation=19,
        fencing_token=9,
        pod_uid="d2dcc609-f4e1-4f7d-9875-39f585a9af37",
        image_digest=_DIGEST,
        template_digest=_DIGEST,
        native_evidence_digest=_DIGEST,
        memory_limit_bytes=1,
        cpu_limit_millicores=1,
        verified_at_us=to_epoch_us(_NOW),
        expires_at_us=renewal_expiry,
    )
    approved = replace(
        base,
        stage_pins=tuple(replace(pin, instance_id="instance-review") for pin in base.stage_pins),
        capacity_renewal=renewal,
    )
    session = replace(session, expires_at=now + timedelta(seconds=30))
    facts = replace(
        facts,
        instances=(RealtimeInstanceFact("instance-review", generation, 13),),
        authorities=(OwnerAuthority("asr-realtime", "owner", fencing_token),),
        now_us=to_epoch_us(now),
    )
    connection_id = "connection"
    without_renewal = replace(approved, capacity_renewal=None)
    with pytest.raises(AdmissionRejectedError, match="policy_or_resource_disabled"):
        prepare_realtime_admission(
            session=session,
            connection_id=connection_id,
            approved=without_renewal,
            live=facts,
            max_command_bytes=_BYTES,
        )
    if accepted:
        granted = prepare_realtime_admission(
            session=session,
            connection_id=connection_id,
            approved=approved,
            live=facts,
            max_command_bytes=_BYTES,
        )
        assert granted.request.deadline_at_us == renewal_expiry
        assert granted.request.recipe_digest == renewal.renewal_digest
        assert granted.request.binding_revision_id == base.approved.binding_revision_id
        assert granted.approved_recipe.stages == base.approved.stages
        assert session.plan.command["qualification_report_digest"] == base.release.report_digest
    else:
        with pytest.raises(AdmissionRejectedError, match="policy_or_resource_disabled"):
            prepare_realtime_admission(
                session=session,
                connection_id=connection_id,
                approved=approved,
                live=facts,
                max_command_bytes=_BYTES,
            )


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("binding_revision_id", "another-binding"),
        ("capacity_manifest_id", "another-manifest"),
        ("capacity_manifest_digest", _REPORT_DIGEST),
        ("qualification_report_id", "another-qualification"),
        ("qualification_report_digest", _DIGEST),
        ("recipe_revision", "5"),
        ("stage_roles", ["asr_review"]),
        ("stage_roles", ["asr_review", "asr_batch"]),
        ("stage_roles", ["asr_review", "asr_preview", "asr_preview"]),
        ("task_kind", "asr_file"),
    ],
)
def test_rejects_mismatch_between_stored_session_and_approved_exact_candidate(
    context: _Context, field: str, replacement: Any
) -> None:
    session, approved, facts = context
    changed = replace(
        session, plan=replace(session.plan, command={**session.plan.command, field: replacement})
    )
    with pytest.raises(AdmissionRejectedError, match="recipe_mismatch"):
        prepare_realtime_admission(
            session=changed,
            connection_id="connection",
            approved=approved,
            live=facts,
            max_command_bytes=_BYTES,
        )


def test_rejects_missing_live_target_and_expired_session(context: _Context) -> None:
    session, approved, facts = context
    with pytest.raises(AdmissionRejectedError, match="recipe_mismatch"):
        prepare_realtime_admission(
            session=session,
            connection_id="connection",
            approved=approved,
            live=replace(facts, instances=facts.instances[:1]),
            max_command_bytes=_BYTES,
        )
    with pytest.raises(AdmissionRejectedError, match="lease_not_active"):
        prepare_realtime_admission(
            session=session,
            connection_id="connection",
            approved=approved,
            live=replace(facts, now_us=to_epoch_us(_NOW + timedelta(seconds=10))),
            max_command_bytes=_BYTES,
        )


def test_review_only_recipe_uses_report_expiry_as_upper_bound(context: _Context) -> None:
    session, approved, facts = context
    session = replace(
        session,
        plan=replace(session.plan, command={**session.plan.command, "stage_roles": ["asr_review"]}),
    )
    report_expiry = _NOW + timedelta(seconds=20)
    approved = replace(
        approved,
        release=replace(
            approved.release, stage_pins=approved.release.stage_pins[:1], expires_at=report_expiry
        ),
        approved=replace(approved.approved, stages=approved.approved.stages[:1]),
        stage_pins=approved.stage_pins[:1],
    )
    result = prepare_realtime_admission(
        session=session,
        connection_id="connection",
        approved=approved,
        live=replace(facts, instances=facts.instances[:1]),
        max_command_bytes=_BYTES,
    )
    assert [stage.stage_id for stage in result.request.stages] == ["stage-review"]
    assert result.request.deadline_at_us == to_epoch_us(report_expiry)


def test_approved_reservation_rejects_unqualified_runtime(context: _Context) -> None:
    _, approved, _ = context
    stage, preview = approved.approved.stages
    unrelated = replace(
        stage, runtime_plan=replace(stage.runtime_plan, qualification_digest=_DIGEST)
    )
    with pytest.raises(ValueError, match="exact qualified resident runtime"):
        replace(approved, approved=replace(approved.approved, stages=(unrelated, preview)))


def test_rejects_preview_and_review_placed_under_swapped_stage_ids(context: _Context) -> None:
    _, approved, _ = context
    review, preview = approved.stage_pins
    wrong_roles = (
        replace(review, stage_role="asr_preview"),
        replace(preview, stage_role="asr_review"),
    )
    with pytest.raises(ValueError, match="verified manifest stage role"):
        replace(approved, stage_pins=wrong_roles)


@pytest.mark.parametrize("field", ["host", "topology"])
def test_rejects_runtime_outside_release_qualification_topology(
    context: _Context, field: str
) -> None:
    _, approved, _ = context
    review, preview = approved.approved.stages
    plan = review.runtime_plan
    if field == "host":
        plan = replace(plan, binding=replace(plan.binding, target_node_id="other-compute"))
    else:
        plan = replace(plan, topology_digest=_REPORT_DIGEST)
    with pytest.raises(ValueError, match="exact qualified resident runtime"):
        replace(
            approved,
            approved=replace(
                approved.approved, stages=(replace(review, runtime_plan=plan), preview)
            ),
        )

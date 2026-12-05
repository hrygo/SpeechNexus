"""Prepare the realtime coordination command from an approved deployment recipe."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from speechnexus_backend.speech.application.binding_release_evidence import VerifiedBindingRelease
from speechnexus_backend.speech.domain.admission import (
    AdmissionIdentity,
    AdmissionQuota,
    AdmissionRejectedError,
    AdmissionRequest,
    AdmitRecipe,
    ApprovedAdmissionRecipe,
    ApprovedDuplexAdmissionRecipe,
    StageAllocation,
)
from speechnexus_backend.speech.domain.asr_capacity_renewal import AsrCapacityRenewal
from speechnexus_backend.speech.domain.configuration import revision_number
from speechnexus_backend.speech.domain.jobs import CreateJob
from speechnexus_backend.speech.domain.owners import (
    MAX_VERSION,
    REALTIME_ASR_POOL,
    REALTIME_TTS_POOL,
    OwnerAuthority,
)
from speechnexus_backend.speech.domain.public_jobs import canonical_digest
from speechnexus_backend.speech.domain.realtime_sessions import (
    REALTIME_DUPLEX_TASK_KIND,
    REALTIME_INITIAL_STREAM_EPOCH,
    RealtimeSession,
    RealtimeStageRole,
    RealtimeTaskKind,
    SessionPlan,
    supported_realtime_roles,
)
from speechnexus_backend.speech.domain.runtime_intents import digest, identifier, integer
from speechnexus_backend.speech.infrastructure.admission_codec import business_command_from_value
from speechnexus_backend.speech.infrastructure.realtime_submit import build_realtime_tts_command
from speechnexus_portable_sql.clock import to_epoch_us


@dataclass(frozen=True, slots=True)
class RealtimeStagePin:
    stage_id: str
    stage_role: RealtimeStageRole
    instance_id: str

    def __post_init__(self) -> None:
        identifier(self.stage_id)
        identifier(self.instance_id)
        if self.stage_role not in ("asr_preview", "asr_review", "tts_talker"):
            raise ValueError("Unsupported realtime stage")


@dataclass(frozen=True, slots=True)
class RealtimeTtsRecipePins:
    voice_id: str
    voice_revision: str
    voice_revision_id: str
    gateway_policy_digest: str
    max_output_audio_ms: int

    def __post_init__(self) -> None:
        identifier(self.voice_id)
        revision_number(self.voice_revision)
        identifier(self.voice_revision_id)
        digest(self.gateway_policy_digest)
        integer(self.max_output_audio_ms, minimum=100)


@dataclass(frozen=True, slots=True)
class ApprovedRealtimeRecipe:
    """The deployment authority pins exact release, manifest placement and quota policy.

    The caller must obtain the roles from the verified manifest and approved
    runtime plans from the deployment authority before constructing this value.
    Construction does not award release qualification or instance readiness.
    """

    workspace_id: str
    workspace_policy_revision: str
    recipe_revision: str
    release: VerifiedBindingRelease
    approved: ApprovedAdmissionRecipe
    stage_pins: tuple[RealtimeStagePin, ...]
    tts: RealtimeTtsRecipePins | None = None
    capacity_renewal: AsrCapacityRenewal | None = None

    @property
    def task_kind(self) -> RealtimeTaskKind:
        return "tts_realtime" if self.tts is not None else "asr_realtime"

    def __post_init__(self) -> None:
        identifier(self.workspace_id)
        revision_number(self.workspace_policy_revision)
        revision_number(self.recipe_revision)
        release, recipe = self.release, self.approved
        identifier(release.report_id)
        identifier(release.host_node_id)
        digest(release.manifest_digest)
        digest(release.report_digest)
        digest(release.topology_digest)
        published_roles = {stage.stage_id: stage.stage_role for stage in release.stage_pins}
        approved_ids = {stage.stage_id for stage in recipe.stages}
        pinned_ids = tuple(stage.stage_id for stage in self.stage_pins)
        pinned_roles = {stage.stage_role for stage in self.stage_pins}
        if (
            release.release_tier != "production"
            or recipe.service_class != "realtime"
            or (release.binding_revision_id, release.manifest_id)
            != (recipe.binding_revision_id, recipe.manifest_id)
            or len(release.stage_pins) != len(approved_ids)
            or published_roles.keys() != approved_ids
            or len(pinned_ids) != len(approved_ids)
            or set(pinned_ids) != approved_ids
            or len(pinned_roles) != len(self.stage_pins)
            or not supported_realtime_roles(self.task_kind, pinned_roles)
        ):
            raise ValueError("Realtime requires one produced stage for each approved role")
        if any(pin.stage_role != published_roles[pin.stage_id] for pin in self.stage_pins):
            raise ValueError("Realtime placement disagrees with a verified manifest stage role")
        for stage in recipe.stages:
            runtime = stage.runtime_plan
            if (
                runtime.binding.pool_id != realtime_pool(self.task_kind)
                or runtime.service_class != "realtime"
                or runtime.loading_policy != "resident"
                or runtime.qualification_digest != release.report_digest
                or runtime.topology_digest != release.topology_digest
                or runtime.binding.target_node_id != release.host_node_id
                or stage.minimum_slots > runtime.realtime_reserved_slots
            ):
                raise ValueError("Realtime requires the exact qualified resident runtime")
        if self.capacity_renewal is not None:
            renewal = self.capacity_renewal
            renewal.require_basis(recipe, {pin.instance_id for pin in self.stage_pins})
            if (
                self.tts is not None
                or release.expires_at is None
                or not to_epoch_us(release.qualified_at)
                <= renewal.verified_at_us
                < to_epoch_us(release.expires_at)
            ):
                raise ValueError("ASR capacity renewal does not continue the reviewed time window")


def realtime_pool(task_kind: RealtimeTaskKind) -> str:
    return REALTIME_TTS_POOL if task_kind == "tts_realtime" else REALTIME_ASR_POOL


@dataclass(frozen=True, slots=True)
class ApprovedRealtimeDuplexRecipe:
    """One admission over independently qualified ASR and TTS releases."""

    asr: ApprovedRealtimeRecipe
    tts: ApprovedRealtimeRecipe
    profile: tuple[str, str] | None = None
    approved: ApprovedDuplexAdmissionRecipe = field(init=False)

    def __post_init__(self) -> None:
        if (
            self.asr.tts is not None
            or self.tts.tts is None
            or (self.asr.workspace_id, self.asr.workspace_policy_revision)
            != (self.tts.workspace_id, self.tts.workspace_policy_revision)
        ):
            raise ValueError("Duplex requires exact ASR and TTS releases for one workspace policy")
        if self.profile is not None:
            profile_id, revision = self.profile
            identifier(profile_id)
            revision_number(revision)
        object.__setattr__(
            self, "approved", ApprovedDuplexAdmissionRecipe(self.asr.approved, self.tts.approved)
        )

    @property
    def workspace_id(self) -> str:
        return self.asr.workspace_id

    @property
    def workspace_policy_revision(self) -> str:
        return self.asr.workspace_policy_revision

    @property
    def stage_pins(self) -> tuple[RealtimeStagePin, ...]:
        return self.asr.stage_pins + self.tts.stage_pins

    @property
    def task_kind(self) -> str:
        return REALTIME_DUPLEX_TASK_KIND


type RealtimeRecipe = ApprovedRealtimeRecipe | ApprovedRealtimeDuplexRecipe


def combine_realtime_plans(
    asr: SessionPlan, tts: SessionPlan, *, approved_recipe_digest: str | None = None
) -> SessionPlan:
    """Freeze the two resolved releases and their parameters in a single session."""
    if (
        asr.command.get("task_kind") != "asr_realtime"
        or not tts.supports_public_tts
        or asr.command["workspace_id"] != tts.command["workspace_id"]
        or any(
            asr.effective_configuration.get(key) != tts.effective_configuration.get(key)
            for key in ("policy_revision", "catalog_revision")
        )
    ):
        raise ValueError("Duplex requires both resolved releases from one workspace snapshot")
    effective = {
        **asr.effective_configuration,
        "models": asr.effective_configuration["models"] | tts.effective_configuration["models"],
        "parameters": asr.effective_configuration["parameters"]
        | tts.effective_configuration["parameters"],
        "voice": tts.effective_configuration["voice"],
    }
    limits = {
        **asr.limits,
        "max_session_duration_ms": min(
            asr.limits["max_session_duration_ms"], tts.limits["max_session_duration_ms"]
        ),
        **{
            key: tts.limits[key]
            for key in ("input_credit_codepoints", "output_credit_samples", "max_output_audio_ms")
        },
    }
    command: dict[str, Any] = {
        "task_kind": REALTIME_DUPLEX_TASK_KIND,
        "workspace_id": asr.command["workspace_id"],
        "binding_revision_id": asr.command["binding_revision_id"],
        "capacity_manifest_id": asr.command["capacity_manifest_id"],
        "components": {"asr": asr.command, "tts": tts.command},
    }
    if approved_recipe_digest is not None:
        digest(approved_recipe_digest)
        command["recipe_digest"] = approved_recipe_digest
    return SessionPlan(effective, limits, command)


def realtime_component_plan(plan: SessionPlan, kind: str) -> SessionPlan:
    """Expose a component's fixed inputs to the existing release-specific consumers."""
    if plan.command.get("task_kind") != REALTIME_DUPLEX_TASK_KIND:
        return plan
    return SessionPlan(plan.effective_configuration, plan.limits, plan.command["components"][kind])


def realtime_binding_revisions(plan: SessionPlan) -> tuple[str, ...]:
    revision_id = plan.command["binding_revision_id"]
    identifier(revision_id)
    if plan.command.get("task_kind") != REALTIME_DUPLEX_TASK_KIND:
        return (revision_id,)
    asr = realtime_component_plan(plan, "asr").command
    tts = realtime_component_plan(plan, "tts").command
    if (
        asr.get("binding_revision_id") != revision_id
        or asr.get("capacity_manifest_id") != plan.command.get("capacity_manifest_id")
        or asr.get("task_kind") != "asr_realtime"
        or tts.get("task_kind") != "tts_realtime"
    ):
        raise ValueError("Invalid duplex binding snapshot")
    tts_revision_id = tts["binding_revision_id"]
    identifier(tts_revision_id)
    if tts_revision_id == revision_id:
        raise ValueError("Duplex requires two independent binding revisions")
    return (revision_id, tts_revision_id)


@dataclass(frozen=True, slots=True)
class RealtimeInstanceFact:
    instance_id: str
    generation: int
    version: int

    def __post_init__(self) -> None:
        identifier(self.instance_id)
        integer(self.generation, minimum=1)
        integer(self.version, minimum=1, maximum=MAX_VERSION)


@dataclass(frozen=True, slots=True)
class RealtimeAdmissionFacts:
    """Candidate values read from the active transaction's database authority."""

    quota: AdmissionQuota
    authorities: tuple[OwnerAuthority, ...]
    instances: tuple[RealtimeInstanceFact, ...]
    now_us: int
    voice_qualification_expires_us: int | None = None

    def __post_init__(self) -> None:
        integer(self.now_us, minimum=1)


def realtime_admission_identity(session: RealtimeSession, connection_id: str) -> AdmissionIdentity:
    """Address the original operation and attempt even after an uncertain commit."""
    identifier(connection_id)
    scope = canonical_digest(
        [
            _admission_event_kind(session, "admission"),
            session.deployment_id,
            session.workspace_id,
            session.session_id,
            connection_id,
            REALTIME_INITIAL_STREAM_EPOCH,
        ]
    ).removeprefix("sha256:")
    return AdmissionIdentity("operation-" + scope, "attempt-" + scope)


def _admission_event_kind(session: RealtimeSession, action: str) -> str:
    if session.plan.command.get("task_kind") == REALTIME_DUPLEX_TASK_KIND:
        return f"realtime-duplex-{action}"
    if session.plan.supports_public_tts:
        return f"realtime-tts-{action}"
    return f"realtime-asr-{action}"


def realtime_connection_command(session: RealtimeSession, connection_id: str) -> dict[str, Any]:
    """The fixed connection context persisted in, and checked against, the original command."""
    return {
        "kind": session.plan.command.get("task_kind"),
        "deployment_id": session.deployment_id,
        "workspace_id": session.workspace_id,
        "session_id": session.session_id,
        "connection_id": connection_id,
        "stream_epoch": REALTIME_INITIAL_STREAM_EPOCH,
        "session_command": session.plan.command,
        "effective_configuration": session.plan.effective_configuration,
        "limits": session.plan.limits,
    }


def realtime_submit_pins(
    session: RealtimeSession, connection_id: str, stage_roles: dict[str, RealtimeStageRole]
) -> dict[str, Any]:
    tts = realtime_component_plan(session.plan, "tts")
    if not tts.supports_public_tts:
        return {}
    talkers = [stage_id for stage_id, role in stage_roles.items() if role == "tts_talker"]
    if len(talkers) != 1 or (session.plan.supports_public_tts and len(stage_roles) != 1):
        raise ValueError("Realtime TTS requires exactly one admitted talker")
    (stage_id,) = talkers
    command = build_realtime_tts_command(tts, connection_id, REALTIME_INITIAL_STREAM_EPOCH)
    return {
        "submit_commands": {stage_id: command},
        "submit_command_digests": {stage_id: canonical_digest(command)},
    }


def _allocations(
    approved: RealtimeRecipe, live: RealtimeAdmissionFacts, identity: AdmissionIdentity
) -> tuple[StageAllocation, ...]:
    instances = {item.instance_id: item for item in live.instances}
    pools = {stage.runtime_plan.binding.pool_id for stage in approved.approved.stages}
    if (
        len(instances) != len(live.instances)
        or instances.keys() != {pin.instance_id for pin in approved.stage_pins}
        or len({authority.pool_id for authority in live.authorities}) != len(live.authorities)
        or {authority.pool_id for authority in live.authorities} != pools
    ):
        raise AdmissionRejectedError("recipe_mismatch")
    stages = {stage.stage_id: stage for stage in approved.approved.stages}
    allocations: list[StageAllocation] = []
    for pin in sorted(approved.stage_pins, key=lambda item: item.stage_id):
        stage = stages[pin.stage_id]
        runtime = stage.runtime_plan.binding
        instance = instances[pin.instance_id]
        stage_digest = canonical_digest([identity.attempt_id, pin.stage_id]).removeprefix("sha256:")
        allocations.append(
            StageAllocation(
                pin.stage_id,
                "lease-" + stage_digest,
                runtime.pool_id,
                runtime.target_node_id,
                runtime.gateway_id,
                instance.instance_id,
                instance.generation,
                instance.version,
                stage.minimum_slots,
            )
        )
    return tuple(allocations)


def matches_realtime_recipe(session: RealtimeSession, approved: RealtimeRecipe) -> bool:
    """Match a configured candidate to the session snapshot without consulting live facts."""
    return matches_realtime_plan(session.workspace_id, session.plan, approved)


def matches_realtime_plan(workspace_id: str, plan: SessionPlan, approved: RealtimeRecipe) -> bool:
    """Use the same reviewed placement for session creation and socket admission."""
    if isinstance(approved, ApprovedRealtimeDuplexRecipe):
        if (
            plan.command.get("task_kind") != REALTIME_DUPLEX_TASK_KIND
            or plan.command.get("workspace_id") != workspace_id
        ):
            return False
        try:
            if approved.profile is not None:
                profile_id, revision = approved.profile
                if (
                    plan.effective_configuration.get("profile")
                    != {"id": profile_id, "revision": revision}
                    or plan.command.get("recipe_digest") != approved.approved.recipe_digest
                ):
                    return False
            return realtime_binding_revisions(plan) == (
                approved.asr.approved.binding_revision_id,
                approved.tts.approved.binding_revision_id,
            ) and all(
                matches_realtime_plan(workspace_id, realtime_component_plan(plan, kind), component)
                for kind, component in (("asr", approved.asr), ("tts", approved.tts))
            )
        except KeyError, TypeError, ValueError:
            return False
    release, recipe = approved.release, approved.approved
    frozen = plan.command
    pins = {
        "task_kind": approved.task_kind,
        "workspace_id": workspace_id,
        "binding_revision_id": recipe.binding_revision_id,
        "capacity_manifest_id": recipe.manifest_id,
        "capacity_manifest_digest": release.manifest_digest,
        "qualification_report_id": release.report_id,
        "qualification_report_digest": release.report_digest,
        "recipe_revision": approved.recipe_revision,
    }
    if approved.tts is not None:
        pins["voice_revision_id"] = approved.tts.voice_revision_id
        pins["gateway_policy_digest"] = approved.tts.gateway_policy_digest
        if (
            plan.effective_configuration.get("voice")
            != {
                "id": approved.tts.voice_id,
                "revision": approved.tts.voice_revision,
            }
            or plan.limits.get("max_output_audio_ms") != approved.tts.max_output_audio_ms
        ):
            return False
    expected_roles = tuple(pin.stage_role for pin in approved.stage_pins)
    roles = frozen.get("stage_roles")
    return (
        workspace_id == approved.workspace_id
        and plan.effective_configuration.get("policy_revision")
        == approved.workspace_policy_revision
        and all(frozen.get(key) == value for key, value in pins.items())
        and isinstance(roles, list)
        and len(roles) == len(expected_roles)
        and all(role in roles for role in expected_roles)
    )


def prepare_realtime_admission(
    *,
    session: RealtimeSession,
    connection_id: str,
    approved: RealtimeRecipe,
    live: RealtimeAdmissionFacts,
    max_command_bytes: int,
) -> AdmitRecipe:
    """Build one original command for a new connection with the session row locked.

    Recover by original identity before preparing a new request. The coordination
    transaction remains responsible for rechecking actual authority and capacity.
    """
    if (
        session.status != "created"
        or session.closed_at is not None
        or live.now_us >= to_epoch_us(session.expires_at)
    ):
        raise AdmissionRejectedError("lease_not_active")

    recipe, quota = approved.approved, live.quota
    if not matches_realtime_recipe(session, approved):
        raise AdmissionRejectedError("recipe_mismatch")
    if (quota.workspace_id, quota.policy_revision_id) != (
        session.workspace_id,
        recipe.policy_revision_id,
    ):
        raise AdmissionRejectedError("policy_or_resource_disabled")

    identity = realtime_admission_identity(session, connection_id)
    if isinstance(approved, ApprovedRealtimeDuplexRecipe):
        primary, companion = approved.asr, approved.tts
    else:
        primary, companion = approved, None
    components = (primary, companion) if companion is not None else (primary,)
    stages: tuple[StageAllocation, ...] = ()
    extended_asr = False
    if primary.capacity_renewal is not None:
        stages = _allocations(approved, live, identity)
        renewed_asr = primary.capacity_renewal.for_admission(
            primary.approved, now_us=live.now_us, stages=stages, authorities=live.authorities
        )
        extended_asr = renewed_asr is not primary.approved
        if extended_asr:
            recipe = (
                ApprovedDuplexAdmissionRecipe(renewed_asr, companion.approved)
                if companion is not None
                else renewed_asr
            )
    qualified_at = max(to_epoch_us(component.release.qualified_at) for component in components)
    qualification_expiry = min(
        [recipe.admission_expires_at_us]
        + [
            to_epoch_us(component.release.expires_at)
            for component in components
            if component.release.expires_at is not None
            and (component is not primary or not extended_asr)
        ]
    )
    if any(component.tts is not None for component in components):
        if live.voice_qualification_expires_us is None:
            raise AdmissionRejectedError("policy_or_resource_disabled")
        qualification_expiry = min(qualification_expiry, live.voice_qualification_expires_us)
    if not qualified_at <= live.now_us < qualification_expiry:
        raise AdmissionRejectedError("policy_or_resource_disabled")
    maximum_duration_ms = integer(session.plan.limits["max_session_duration_ms"], minimum=1)
    deadline = min(live.now_us + maximum_duration_ms * 1000, qualification_expiry)

    if not stages:
        stages = _allocations(approved, live, identity)
    stage_roles = {pin.stage_id: pin.stage_role for pin in approved.stage_pins}
    business = business_command_from_value(
        {
            **realtime_connection_command(session, connection_id),
            "stage_roles": stage_roles,
            **realtime_submit_pins(session, connection_id, stage_roles),
        },
        max_command_bytes=max_command_bytes,
    )
    job = CreateJob(
        job_id=identity.operation_id,
        operation_id=identity.operation_id,
        attempt_id=identity.attempt_id,
        event_id="event-" + identity.operation_id.removeprefix("operation-"),
        event_digest=canonical_digest(
            [
                _admission_event_kind(session, "admitted"),
                identity.operation_id,
                identity.attempt_id,
            ]
        ),
        request_digest=business.request_digest,
    )
    request = AdmissionRequest(
        identity=identity,
        workspace_id=session.workspace_id,
        binding_revision_id=recipe.binding_revision_id,
        manifest_id=recipe.manifest_id,
        recipe_digest=recipe.recipe_digest,
        policy_revision_id=recipe.policy_revision_id,
        expected_quota_version=quota.version,
        service_class=recipe.service_class,
        authorities=tuple(sorted(live.authorities, key=lambda authority: authority.pool_id)),
        stages=stages,
        deadline_at_us=deadline,
        job=job,
    )
    return AdmitRecipe(request, business, recipe)

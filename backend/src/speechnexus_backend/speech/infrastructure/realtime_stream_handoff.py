"""Project verified original realtime admission into a private stream handoff."""

from typing import cast

from speechnexus_backend.speech.domain.admission import AdmissionRequest
from speechnexus_backend.speech.domain.realtime_sessions import (
    REALTIME_DUPLEX_TASK_KIND,
    RealtimeConnectionAdmission,
    RealtimeSession,
    RealtimeStageRole,
    RealtimeStreamHandoff,
    RealtimeStreamStage,
    SessionPlan,
    SessionUnavailableError,
    supported_realtime_roles,
)
from speechnexus_backend.speech.infrastructure.admission_codec import business_command_from_value
from speechnexus_backend.speech.infrastructure.realtime_admission_recipe import (
    realtime_component_plan,
    realtime_pool,
)


def build_stream_handoff(
    session: RealtimeSession,
    admission: RealtimeConnectionAdmission,
    request: AdmissionRequest,
    stage_roles: object,
    *,
    max_command_bytes: int,
    submit_commands: object = None,
) -> RealtimeStreamHandoff:
    """Use only the request and role map verified against the original admission."""
    if (
        request.workspace_id != session.workspace_id
        or request.binding_revision_id != session.plan.command.get("binding_revision_id")
        or request.manifest_id != session.plan.command.get("capacity_manifest_id")
        or request.service_class != "realtime"
    ):
        raise SessionUnavailableError

    stages = tuple(item.stage for item in admission.fact.reservations)
    if (
        not isinstance(stage_roles, dict)
        or stage_roles.keys() != {stage.stage_id for stage in stages}
        or any(not isinstance(role, str) for role in stage_roles.values())
    ):
        raise SessionUnavailableError

    tokens = {authority.pool_id: authority.fencing_token for authority in request.authorities}
    try:
        pools_by_role = _approved_pools_by_role(session)
        if (
            len(pools_by_role) != len(stages)
            or set(pools_by_role) != set(stage_roles.values())
            or any(pools_by_role[stage_roles[stage.stage_id]] != stage.pool_id for stage in stages)
        ):
            raise ValueError
        submit_command_document = None
        if "tts_talker" in pools_by_role:
            (talker_id,) = (
                stage_id for stage_id, role in stage_roles.items() if role == "tts_talker"
            )
            if not isinstance(submit_commands, dict) or set(submit_commands) != {talker_id}:
                raise ValueError
            submit_command_document = business_command_from_value(
                submit_commands[talker_id], max_command_bytes=max_command_bytes
            ).document
        return RealtimeStreamHandoff(
            deployment_id=session.deployment_id,
            workspace_id=request.workspace_id,
            session_id=session.session_id,
            connection_id=admission.connection_id,
            stream_epoch=admission.stream_epoch,
            operation_id=request.identity.operation_id,
            attempt_id=request.identity.attempt_id,
            binding_revision_id=request.binding_revision_id,
            policy_revision_id=request.policy_revision_id,
            stages=tuple(
                RealtimeStreamStage(
                    stage_id=stage.stage_id,
                    stage_role=cast(RealtimeStageRole, stage_roles[stage.stage_id]),
                    lease_id=stage.lease_id,
                    pool_id=stage.pool_id,
                    host_node_id=stage.host_node_id,
                    gateway_id=stage.gateway_id,
                    instance_id=stage.instance_id,
                    instance_generation=stage.instance_generation,
                    fencing_token=tokens[stage.pool_id],
                    deadline_at_us=request.deadline_at_us,
                )
                for stage in stages
            ),
            effective_configuration_document=business_command_from_value(
                session.plan.effective_configuration, max_command_bytes=max_command_bytes
            ).document,
            limits_document=business_command_from_value(
                session.plan.limits, max_command_bytes=max_command_bytes
            ).document,
            command_document=business_command_from_value(
                session.plan.command, max_command_bytes=max_command_bytes
            ).document,
            submit_command_document=submit_command_document,
        )
    except KeyError, TypeError, ValueError:
        raise SessionUnavailableError from None


def _approved_pools_by_role(session: RealtimeSession) -> dict[str, str]:
    plan = session.plan
    components: tuple[SessionPlan, ...]
    if plan.command.get("task_kind") == REALTIME_DUPLEX_TASK_KIND:
        asr = realtime_component_plan(plan, "asr")
        tts = realtime_component_plan(plan, "tts")
        if (asr.command.get("task_kind"), tts.command.get("task_kind")) != (
            "asr_realtime",
            "tts_realtime",
        ):
            raise ValueError
        components = (asr, tts)
    else:
        components = (plan,)
    pools = {}
    for component in components:
        kind = component.command.get("task_kind")
        roles = component.command.get("stage_roles")
        if (
            kind not in ("asr_realtime", "tts_realtime")
            or not isinstance(roles, list)
            or any(not isinstance(role, str) for role in roles)
            or len(set(roles)) != len(roles)
            or not supported_realtime_roles(kind, set(roles))
        ):
            raise ValueError
        pools.update(dict.fromkeys(roles, realtime_pool(kind)))
    return pools

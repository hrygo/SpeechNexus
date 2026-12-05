"""Read the configured builtin TTS placement and live publication qualification."""

from speechnexus_backend.speech.domain.admission import AdmissionRejectedError
from speechnexus_backend.speech.domain.realtime_sessions import SessionPlan
from speechnexus_backend.speech.infrastructure.admission_recovery_sql import AdmissionCursor, one
from speechnexus_backend.speech.infrastructure.builtin_voice_qualification import (
    require_builtin_voice,
    require_realtime_builtin_capabilities,
)
from speechnexus_backend.speech.infrastructure.realtime_admission_recipe import (
    ApprovedRealtimeRecipe,
    RealtimeInstanceFact,
)


def read_realtime_instance(cursor: AdmissionCursor, instance_id: str) -> RealtimeInstanceFact:
    row = one(
        cursor,
        "SELECT i.instance_id, i.instance_generation, i.version "
        "FROM runtime_instance_heads AS h JOIN engine_instances AS i "
        "ON i.instance_id = h.instance_id AND i.instance_generation = h.current_generation "
        "WHERE h.instance_id = ?",
        (instance_id,),
    )
    return RealtimeInstanceFact(row["instance_id"], row["instance_generation"], row["version"])


def require_realtime_voice(
    cursor: AdmissionCursor,
    recipe: ApprovedRealtimeRecipe,
    plan: SessionPlan,
    instance: RealtimeInstanceFact,
) -> int:
    """Return the voice deadline after matching the original placement and media contract."""
    pins = recipe.tts
    if pins is None or not plan.supports_public_tts:
        raise AdmissionRejectedError("recipe_mismatch")
    (stage,) = recipe.approved.stages
    (release_stage,) = recipe.release.stage_pins
    (placement,) = recipe.stage_pins
    if instance.instance_id != placement.instance_id:
        raise AdmissionRejectedError("recipe_mismatch")
    binding = stage.runtime_plan.binding
    # The source verifier and SQL join jointly validate the attested speaker.
    # Comparing the installed policy digest also binds its native speaker configuration.
    facts = require_builtin_voice(
        cursor,
        voice_id=pins.voice_id,
        revision=int(pins.voice_revision),
        revision_id=pins.voice_revision_id,
        binding_revision_id=binding.binding_revision_id,
        instance_id=instance.instance_id,
        instance_generation=instance.generation,
        host_node_id=binding.target_node_id,
        gateway_id=binding.gateway_id,
        policy_revision_id=recipe.approved.policy_revision_id,
    )
    if (
        facts["gateway_policy_digest"] != pins.gateway_policy_digest
        or facts["capacity_manifest_id"] != recipe.release.manifest_id
        or facts["capacity_manifest_digest"] != recipe.release.manifest_digest
        or facts["qualification_report_id"] != recipe.release.report_id
        or facts["qualification_report_digest"] != recipe.release.report_digest
        or facts["model_artifact_digest"] != release_stage.model_digest
        or facts["image_digest"] != release_stage.image_digest
    ):
        raise AdmissionRejectedError("policy_or_resource_disabled")
    require_realtime_builtin_capabilities(
        cursor,
        facts,
        voice_revision_id=pins.voice_revision_id,
        language=plan.effective_configuration["parameters"]["tts"]["language"],
        codepoints=plan.limits["input_credit_codepoints"],
    )
    return int(facts["expires_at_us"])

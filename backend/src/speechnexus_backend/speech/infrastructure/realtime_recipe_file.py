"""Load the private admission plan for a reviewed realtime deployment."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from speechnexus_backend.speech.application.binding_release_evidence import (
    ReleaseStagePin,
    VerifiedBindingRelease,
)
from speechnexus_backend.speech.domain.admission import ApprovedAdmissionRecipe, ApprovedStage
from speechnexus_backend.speech.domain.asr_capacity_renewal import AsrCapacityRenewal
from speechnexus_backend.speech.domain.realtime_sessions import RealtimeStageRole
from speechnexus_backend.speech.domain.runtime_intents import digest
from speechnexus_backend.speech.infrastructure.realtime_admission_recipe import (
    ApprovedRealtimeDuplexRecipe,
    ApprovedRealtimeRecipe,
    RealtimeStagePin,
    RealtimeTtsRecipePins,
)
from speechnexus_backend.speech.infrastructure.transcription_recipe import (
    MAX_RECIPE_BYTES,
    _Private,
    _RuntimePlan,
    _verify_digest,
    load_asr_capacity_renewal,
    nonfinite,
    private_file,
    unique_pairs,
)

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class _QualifiedStage(_Private):
    stage_id: str
    stage_role: RealtimeStageRole
    instance_id: str
    minimum_slots: int = Field(ge=1)
    model_digest: str
    engine_kind: str = Field(min_length=1, max_length=128)
    image_digest: str
    runtime_version: str = Field(min_length=1, max_length=128)
    runtime_plan: _RuntimePlan


class _Recipe(_Private):
    workspace_id: str
    workspace_policy_revision: str
    recipe_revision: str
    recipe_digest: str
    binding_revision_id: str
    manifest_id: str
    manifest_digest: str
    report_id: str
    report_digest: str
    config_bundle_digest: str
    qualified_at_us: int = Field(ge=1)
    qualification_expires_at_us: int | None
    admission_expires_at_us: int = Field(ge=1)
    policy_revision_id: str
    quota_dimensions: list[Literal["concurrent_attempts"]] = Field(min_length=1, max_length=1)
    topology_digest: str
    host_node_id: str
    stages: list[_QualifiedStage] = Field(min_length=1, max_length=2)

    def domain(
        self,
        *,
        tts: RealtimeTtsRecipePins | None = None,
        capacity_renewal: AsrCapacityRenewal | None = None,
    ) -> ApprovedRealtimeRecipe:
        stages = tuple(
            ApprovedStage(stage.stage_id, stage.minimum_slots, stage.runtime_plan.domain())
            for stage in self.stages
        )
        if (
            self.admission_expires_at_us <= self.qualified_at_us
            or (
                self.qualification_expires_at_us is not None
                and self.qualification_expires_at_us <= self.qualified_at_us
            )
            or any(
                stage.runtime_plan.binding.config_digest != self.config_bundle_digest
                for stage in stages
            )
        ):
            raise ValueError
        digest(self.config_bundle_digest)
        for stage in self.stages:
            digest(stage.model_digest)
            digest(stage.image_digest)
        return ApprovedRealtimeRecipe(
            workspace_id=self.workspace_id,
            workspace_policy_revision=self.workspace_policy_revision,
            recipe_revision=self.recipe_revision,
            release=VerifiedBindingRelease(
                binding_revision_id=self.binding_revision_id,
                manifest_id=self.manifest_id,
                report_id=self.report_id,
                release_tier="production",
                manifest_digest=self.manifest_digest,
                report_digest=self.report_digest,
                config_bundle_digest=self.config_bundle_digest,
                qualified_at=_EPOCH + timedelta(microseconds=self.qualified_at_us),
                expires_at=(
                    _EPOCH + timedelta(microseconds=self.qualification_expires_at_us)
                    if self.qualification_expires_at_us is not None
                    else None
                ),
                stage_pins=tuple(
                    ReleaseStagePin(
                        stage.stage_id,
                        stage.model_digest,
                        stage.engine_kind,
                        stage.image_digest,
                        stage.runtime_version,
                        stage.stage_role,
                    )
                    for stage in self.stages
                ),
                topology_digest=self.topology_digest,
                host_node_id=self.host_node_id,
            ),
            approved=ApprovedAdmissionRecipe(
                binding_revision_id=self.binding_revision_id,
                manifest_id=self.manifest_id,
                recipe_digest=self.recipe_digest,
                policy_revision_id=self.policy_revision_id,
                service_class="realtime",
                stages=stages,
                admission_expires_at_us=self.admission_expires_at_us,
                quota_dimensions=frozenset(self.quota_dimensions),
            ),
            stage_pins=tuple(
                RealtimeStagePin(stage.stage_id, stage.stage_role, stage.instance_id)
                for stage in self.stages
            ),
            tts=tts,
            capacity_renewal=capacity_renewal,
        )


class _AsrRecipe(_Recipe):
    protocol: Literal["realtime_asr_admission_v1"]


class _TtsPins(_Private):
    voice_id: str
    voice_revision: str
    voice_revision_id: str
    gateway_policy_digest: str
    max_output_audio_ms: int


class _TtsRecipe(_Recipe):
    protocol: Literal["realtime_tts_admission_v1"]
    tts: _TtsPins


class _ProfileReference(_Private):
    id: str
    revision: str


class _DuplexRecipe(_Private):
    protocol: Literal["realtime_duplex_admission_v1"]
    profile: _ProfileReference
    asr_recipe_digest: str
    tts_recipe_digest: str


def load_realtime_asr_recipe(path: Path) -> ApprovedRealtimeRecipe:
    """Read the reviewed release pins and placement from an owner-only file."""
    return _load_recipe(path, _AsrRecipe, "SPEECHNEXUS_REALTIME_ASR_RECIPE_FILE")


def load_realtime_tts_recipe(path: Path) -> ApprovedRealtimeRecipe:
    """Read the reviewed builtin TTS placement and output bound from an owner-only file."""
    return _load_recipe(path, _TtsRecipe, "SPEECHNEXUS_REALTIME_TTS_RECIPE_FILE")


def load_realtime_duplex_recipe(
    path: Path, *, asr: ApprovedRealtimeRecipe, tts: ApprovedRealtimeRecipe
) -> ApprovedRealtimeDuplexRecipe:
    """Authorize a specific published profile with these exact installed releases."""
    try:
        recipe = _DuplexRecipe.model_validate(_read_recipe_document(path))
        if (recipe.asr_recipe_digest, recipe.tts_recipe_digest) != (
            asr.approved.recipe_digest,
            tts.approved.recipe_digest,
        ):
            raise ValueError
        return ApprovedRealtimeDuplexRecipe(asr, tts, (recipe.profile.id, recipe.profile.revision))
    except OSError, ValueError, TypeError, OverflowError, RecursionError:
        raise ValueError(
            "SPEECHNEXUS_REALTIME_DUPLEX_RECIPE_FILE must name a valid owner-only "
            "approval for the installed ASR and TTS recipes"
        ) from None


def _read_recipe_document(path: Path) -> Any:
    if not path.is_absolute():
        raise ValueError
    return json.loads(
        private_file(path, MAX_RECIPE_BYTES),
        object_pairs_hook=unique_pairs,
        parse_constant=nonfinite,
    )


def _load_recipe(path: Path, model: type[_Recipe], variable: str) -> ApprovedRealtimeRecipe:
    try:
        document = _read_recipe_document(path)
        recipe = model.model_validate(document)
        _verify_digest(document, recipe.recipe_digest)
        pins = (
            RealtimeTtsRecipePins(**recipe.tts.model_dump())
            if isinstance(recipe, _TtsRecipe)
            else None
        )
        renewal = load_asr_capacity_renewal(path) if isinstance(recipe, _AsrRecipe) else None
        return recipe.domain(tts=pins, capacity_renewal=renewal)
    except OSError, ValueError, TypeError, OverflowError, RecursionError:
        raise ValueError(f"{variable} must name a valid owner-only reviewed recipe") from None

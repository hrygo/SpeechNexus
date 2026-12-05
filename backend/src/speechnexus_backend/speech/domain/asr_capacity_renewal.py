"""Admission authority for a measured continuation of one resident ASR generation."""

from dataclasses import dataclass, replace
from uuid import UUID

from speechnexus_backend.speech.domain.admission import ApprovedAdmissionRecipe, StageAllocation
from speechnexus_backend.speech.domain.owners import OwnerAuthority
from speechnexus_backend.speech.domain.runtime_intents import (
    RuntimeBinding,
    digest,
    identifier,
    integer,
)


@dataclass(frozen=True, slots=True)
class AsrCapacityRenewal:
    renewal_id: str
    renewal_digest: str
    base_recipe_digest: str
    basis_report_digest: str
    binding: RuntimeBinding
    topology_digest: str
    instance_id: str
    instance_generation: int
    fencing_token: int
    pod_uid: str
    image_digest: str
    template_digest: str
    native_evidence_digest: str
    memory_limit_bytes: int
    cpu_limit_millicores: int
    verified_at_us: int
    expires_at_us: int

    def __post_init__(self) -> None:
        identifier(self.renewal_id)
        identifier(self.instance_id)
        if str(UUID(self.pod_uid)) != self.pod_uid:
            raise ValueError("ASR capacity renewal needs the original Pod UID")
        for digest_value in (
            self.renewal_digest,
            self.base_recipe_digest,
            self.basis_report_digest,
            self.topology_digest,
            self.image_digest,
            self.template_digest,
            self.native_evidence_digest,
        ):
            digest(digest_value)
        for counter in (
            self.instance_generation,
            self.fencing_token,
            self.memory_limit_bytes,
            self.cpu_limit_millicores,
            self.verified_at_us,
        ):
            integer(counter, minimum=1)
        integer(self.expires_at_us, minimum=self.verified_at_us + 1)

    def require_basis(self, recipe: ApprovedAdmissionRecipe, instance_ids: set[str]) -> None:
        if (
            self.binding.pool_id not in {"asr-batch", "asr-realtime"}
            or self.instance_id not in instance_ids
            or len(instance_ids) != 1
            or self.base_recipe_digest != recipe.recipe_digest
            or not self.verified_at_us < recipe.admission_expires_at_us < self.expires_at_us
        ):
            raise ValueError("ASR capacity renewal does not match the original admission recipe")
        for stage in recipe.stages:
            plan = stage.runtime_plan
            if (
                plan.binding != self.binding
                or plan.loading_policy != "resident"
                or plan.memory_architecture != "unified_memory"
                or plan.topology_digest != self.topology_digest
                or plan.qualification_digest != self.basis_report_digest
                or plan.peak.unified_physical_memory_bytes != self.memory_limit_bytes
                or plan.peak.cpu_decode_millicores != self.cpu_limit_millicores
            ):
                raise ValueError("ASR capacity renewal does not match the measured runtime")

    def for_admission(
        self,
        recipe: ApprovedAdmissionRecipe,
        *,
        now_us: int,
        stages: tuple[StageAllocation, ...],
        authorities: tuple[OwnerAuthority, ...],
    ) -> ApprovedAdmissionRecipe:
        """Use the appended approval only for the exact generation and active fence."""
        if not self.verified_at_us <= now_us < self.expires_at_us:
            return recipe
        pool = self.binding.pool_id
        actual = tuple(stage for stage in stages if stage.pool_id == pool)
        if (
            {stage.stage_id for stage in actual} != {stage.stage_id for stage in recipe.stages}
            or any(
                (stage.instance_id, stage.instance_generation, stage.host_node_id, stage.gateway_id)
                != (
                    self.instance_id,
                    self.instance_generation,
                    self.binding.target_node_id,
                    self.binding.gateway_id,
                )
                for stage in actual
            )
            or [authority.fencing_token for authority in authorities if authority.pool_id == pool]
            != [self.fencing_token]
        ):
            return recipe
        return replace(
            recipe, recipe_digest=self.renewal_digest, admission_expires_at_us=self.expires_at_us
        )

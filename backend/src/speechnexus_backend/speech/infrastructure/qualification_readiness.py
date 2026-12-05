"""Check native qualification evidence against the locked runtime generation."""

from collections.abc import Callable, Mapping
from typing import Any

from speechnexus_backend.speech.domain.qualification_native_observation import (
    MAX_NATIVE_READY_AGE_US,
    ExpectedNativeRuntime,
    require_native_ready,
)
from speechnexus_backend.speech.domain.readiness_void import void_invalidates_receipt
from speechnexus_backend.speech.infrastructure.effective_readiness import (
    READINESS_PROJECTION_INSTANCE_QUERY,
    effective_readiness_document,
)
from speechnexus_backend.speech.infrastructure.publications_sql import PublicationCursor
from speechnexus_backend.speech.infrastructure.runtime_codec import decode_record
from speechnexus_backend.speech.infrastructure.runtime_observation_codec import (
    decode_observation,
    validate_stored_readiness,
)

_LIVE_OWNER_PROJECTION = READINESS_PROJECTION_INSTANCE_QUERY + (
    " AND EXISTS (SELECT 1 FROM resource_pools AS pool WHERE pool.pool_id=e.pool_id "
    "AND pool.pool_state='active' AND pool.owner_state='active' "
    "AND pool.fencing_token=e.last_fencing_token AND pool.owner_expires_at_us > ?)"
)


def require_qualification_readiness(
    cursor: PublicationCursor,
    authorization: Mapping[str, Any],
    *,
    clock: Callable[[], int],
    fencing_token: int | None = None,
) -> None:
    instance_key = authorization["instance_id"], authorization["instance_generation"]
    # A stop or a same-generation renewal orders on these same runtime rows.
    cursor.execute(
        "SELECT e.last_fencing_token FROM runtime_instance_heads h "
        "JOIN engine_instances e ON e.instance_id=h.instance_id "
        "AND e.instance_generation=h.current_generation "
        "WHERE e.instance_id=? AND e.instance_generation=? AND e.host_node_id=? "
        "AND h.current_stop_intent_id IS NULL AND e.instance_state='ready' "
        "AND e.base_budget_kind='steady' FOR UPDATE OF h,e",
        (*instance_key, authorization["host_node_id"]),
    )
    anchors = cursor.fetchall()
    if len(anchors) != 1:
        raise ValueError("native_runtime_evidence_unavailable")
    current_fencing_token = anchors[0]["last_fencing_token"]
    if fencing_token is not None and fencing_token != current_fencing_token:
        raise ValueError("native_runtime_evidence_unavailable")

    now_us = clock()
    cursor.execute(_LIVE_OWNER_PROJECTION, (*instance_key, now_us))
    rows = cursor.fetchall()
    if len(rows) != 1:
        raise ValueError("native_runtime_evidence_unavailable")
    row = rows[0]
    original, plan, _ = decode_record(row["request_document"])
    request = original.request
    observation = decode_observation(row["observation_document"]).observation
    binding = request.binding
    if (
        row["prepare_state"] != "succeeded"
        or not observation.matches(request)
        or (
            binding.target_node_id,
            binding.gateway_id,
            binding.approved_template_id,
            binding.binding_revision_id,
            binding.manifest_id,
            binding.config_digest,
        )
        != (
            authorization["host_node_id"],
            authorization["gateway_id"],
            authorization["template_id"],
            authorization["binding_revision_id"],
            authorization["manifest_id"],
            authorization["template_config_digest"],
        )
    ):
        raise ValueError("native_runtime_evidence_unavailable")

    document, renewed_at_us = effective_readiness_document(row, request, plan, now_us=now_us)
    if document is None:
        raise ValueError("native_runtime_evidence_unavailable")
    receipt = validate_stored_readiness(document, request, plan)
    if not receipt.verified_at_us <= now_us < receipt.expires_at_us or void_invalidates_receipt(
        voided_at_us=row["readiness_voided_at_us"], receipt_verified_at_us=receipt.verified_at_us
    ):
        raise ValueError("native_runtime_evidence_unavailable")
    require_native_ready(
        observation,
        ExpectedNativeRuntime(
            binding,
            *instance_key,
            current_fencing_token,
            authorization["image_digest"],
            authorization["template_digest"],
            authorization["controller_artifact_digest"],
        ),
        now_us=now_us,
        max_age_us=MAX_NATIVE_READY_AGE_US,
        renewed_at_us=renewed_at_us,
    )

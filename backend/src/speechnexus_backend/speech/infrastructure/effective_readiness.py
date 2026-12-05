"""Read the immutable prepare receipt and the tip of its renewal chain."""

from __future__ import annotations

from collections.abc import Mapping
from hashlib import sha256
from typing import Any

from speechnexus_backend.speech.domain.runtime_intents import (
    ApprovedRuntimePlan,
    RuntimeIntent,
    identifier,
    integer,
)
from speechnexus_backend.speech.domain.runtime_observations import VerifiedRuntimeReadiness
from speechnexus_backend.speech.infrastructure.readiness_renewal_schema import (
    READINESS_RENEWAL_TABLE,
)
from speechnexus_backend.speech.infrastructure.readiness_void_schema import (
    latest_void_at_us_expression,
)
from speechnexus_backend.speech.infrastructure.runtime_observation_codec import (
    decode_observation,
    readiness_to_document,
    validate_stored_readiness,
)

# Select the highest sequence before testing lineage or validity. Filtering the
# join by prepare ID, freshness or verification time could hide a broken tip.
READINESS_PROJECTION_QUERY = (
    "SELECT e.instance_id, e.instance_generation, e.host_node_id, e.ready_at_us, "
    "h.current_prepare_intent_id, i.request_document, i.readiness_document, "
    "i.intent_state AS prepare_state, i.observation_document, "
    "r.renewal_seq, r.renewal_id, r.target_node_id AS renewal_target_node_id, "
    "r.initial_prepare_intent_id AS renewal_prepare_id, "
    "r.previous_receipt_digest, r.receipt_document, r.verified_at_us AS renewal_verified_at_us, "
    "p.receipt_document AS previous_receipt_document, "
    "p.verified_at_us AS previous_verified_at_us, "
    "p.target_node_id AS previous_target_node_id, "
    "p.initial_prepare_intent_id AS previous_prepare_id, "
    + latest_void_at_us_expression(
        instance_column="e.instance_id", generation_column="e.instance_generation"
    )
    + " AS readiness_voided_at_us "
    "FROM engine_instances AS e "
    "JOIN runtime_instance_heads AS h ON h.instance_id = e.instance_id "
    "AND h.current_generation = e.instance_generation "
    "LEFT JOIN runtime_instance_intents AS i ON i.target_node_id = e.host_node_id "
    "AND i.intent_id = h.current_prepare_intent_id "
    "AND i.instance_id = e.instance_id AND i.instance_generation = e.instance_generation "
    "AND i.action = 'prepare' "
    f"LEFT JOIN {READINESS_RENEWAL_TABLE} AS r ON r.instance_id = e.instance_id "
    "AND r.instance_generation = e.instance_generation "
    f"AND r.renewal_seq = (SELECT MAX(t.renewal_seq) FROM {READINESS_RENEWAL_TABLE} AS t "
    "WHERE t.instance_id = e.instance_id AND t.instance_generation = e.instance_generation) "
    f"LEFT JOIN {READINESS_RENEWAL_TABLE} AS p ON p.instance_id = r.instance_id "
    "AND p.instance_generation = r.instance_generation "
    "AND p.renewal_seq = r.renewal_seq - 1"
)
READINESS_PROJECTION_INSTANCE_QUERY = (
    READINESS_PROJECTION_QUERY + " WHERE e.instance_id = ? AND e.instance_generation = ?"
)


def readiness_receipt_digest(receipt: VerifiedRuntimeReadiness) -> str:
    return "sha256:" + sha256(readiness_to_document(receipt).encode()).hexdigest()


def effective_readiness_document(
    row: Mapping[str, Any],
    request: RuntimeIntent | None,
    plan: ApprovedRuntimePlan | None,
    *,
    now_us: int | None = None,
) -> tuple[str | None, int | None]:
    """Return the effective receipt document and separate renewal time.

    Readers can use the original receipt only if the joined instance has no
    renewal row. A bad tip is an inconsistency that must be reconciled.
    """
    initial_document = row.get("readiness_document")
    seq = row.get("renewal_seq")
    if seq is None:
        return initial_document, None
    integer(seq, minimum=1)
    identifier(row["renewal_id"])
    if request is None or plan is None:
        raise ValueError("the current prepare lineage is unreadable")
    lineage = (request.binding.target_node_id, request.intent_id)
    if (
        row["instance_id"],
        row["instance_generation"],
        row["host_node_id"],
        row["current_prepare_intent_id"],
    ) != (request.instance_id, request.instance_generation, *lineage):
        raise ValueError("the readiness renewal does not match the current prepare lineage")
    if (row["renewal_target_node_id"], row["renewal_prepare_id"]) != lineage:
        raise ValueError("the latest readiness renewal belongs to another prepare intent")
    if (
        row["prepare_state"] != "succeeded"
        or not isinstance(initial_document, str)
        or not isinstance(row["observation_document"], str)
    ):
        raise ValueError("the readiness renewal has no successful initial prepare evidence")
    observation = decode_observation(row["observation_document"]).observation
    if not observation.matches(request) or observation.intent_state != "succeeded":
        raise ValueError("the initial prepare observation does not match the readiness renewal")
    initial = validate_stored_readiness(initial_document, request, plan)
    initial_ready_at_us = row["ready_at_us"]
    integer(initial_ready_at_us, minimum=initial.verified_at_us, maximum=initial.expires_at_us - 1)
    previous = initial
    if seq > 1:
        if (row["previous_target_node_id"], row["previous_prepare_id"]) != lineage:
            raise ValueError("the latest readiness renewal has no matching predecessor")
        previous = _renewed_receipt(
            row["previous_receipt_document"], row["previous_verified_at_us"], request, plan
        )
        if previous.verified_at_us <= initial_ready_at_us:
            raise ValueError("the previous readiness renewal predates initial readiness")
    if row["previous_receipt_digest"] != readiness_receipt_digest(previous):
        raise ValueError("the latest readiness renewal disagrees with its predecessor digest")
    document = row["receipt_document"]
    receipt = _renewed_receipt(document, row["renewal_verified_at_us"], request, plan)
    if receipt.verified_at_us <= max(initial_ready_at_us, previous.verified_at_us):
        raise ValueError("the latest readiness renewal does not advance the verified time")
    if now_us is not None and receipt.verified_at_us > now_us:
        raise ValueError("the latest readiness renewal is dated in the future")
    return document, receipt.verified_at_us


def _renewed_receipt(
    document: str, verified_at_us: int, request: RuntimeIntent, plan: ApprovedRuntimePlan
) -> VerifiedRuntimeReadiness:
    integer(verified_at_us, minimum=1)
    receipt = validate_stored_readiness(document, request, plan)
    if receipt.verified_at_us != verified_at_us or readiness_to_document(receipt) != document:
        raise ValueError("the stored readiness renewal disagrees with its verified receipt")
    return receipt

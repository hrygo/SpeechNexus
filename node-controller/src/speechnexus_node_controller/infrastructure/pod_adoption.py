"""One-shot live engine Pod adoption for stateless K8s cutover (S2.2).

Implements ``speechnexus-node-controller --adopt-live-pods --ledger-snapshot <json_path>``:

1. Parses ``{"schema_version": 1, "instances": [{"instance_id", "current_generation",
   "pod_uid", "image_digest", "binding_revision_id"}]}``.
2. Performs a strictly read-only verification pass across every snapshot entry against
   live Pods in the controller namespace. If **any** entry fails Pod existence, UID,
   running image digest, generation, or binding revision verification, performs
   **zero** Kubernetes writes, prints a structured discrepancy report, and returns
   exit code ``2``.
3. Only after every entry matches, idempotently patches Pod prepare/adoption
   annotations and writes ``immutable: true`` ``sn-ready-obs-*`` ConfigMap receipts,
   returning exit code ``0``.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, TextIO

from speechnexus_node_controller.domain.canonical_json import (
    APP_MANAGED_BY_LABEL,
    BINDING_REVISION_ID_ANNOTATION,
    INSTANCE_GENERATION_ANNOTATION,
    INSTANCE_HASH_LABEL,
    INTENT_ID_ANNOTATION,
    MANAGED_BY_CONTROLLER_VALUE,
    PAYLOAD_JCS_SHA256_ANNOTATION,
    PREPARE_JCS_SHA256_ANNOTATION,
    PREPARE_REQUEST_JCS_ANNOTATION,
    RECEIPT_GENERATION_LABEL,
    RECEIPT_KIND_LABEL,
    RECEIPT_NODE_ID_LABEL,
    WARMUP_DEADLINE_US_ANNOTATION,
    canonical_json_sha256,
    canonical_json_text,
    datetime_to_unix_micros,
    instance_sha12,
    receipt_configmap_name,
)
from speechnexus_node_controller.domain.intents import (
    MemoryArchitecture,
    MemoryHold,
    ObservedInstanceState,
    RuntimeActionKind,
    RuntimeInstanceIntent,
    RuntimeInstanceIntentRequest,
    RuntimeIntentState,
    RuntimeMemoryReservation,
    RuntimeMemoryVector,
)
from speechnexus_node_controller.domain.payloads import (
    intent_record_payload,
    parse_request,
    request_payload,
)
from speechnexus_node_controller.domain.templates import ApprovedRuntimeTemplate
from speechnexus_node_controller.infrastructure.kubernetes_api import (
    KubernetesApi,
    KubernetesApiError,
    KubernetesOwnershipError,
    KubernetesUnavailableError,
    PodState,
)
from speechnexus_node_controller.infrastructure.kubernetes_runtime import (
    CONFIG_DIGEST_ANNOTATION,
    FENCING_TOKEN_ANNOTATION,
    GENERATION_LABEL,
    INSTANCE_ID_ANNOTATION,
    MANAGED_BY_LABEL,
    MANAGED_BY_VALUE,
    POOL_ID_LABEL,
    TEMPLATE_ID_ANNOTATION,
)

_REQUIRED_ENTRY_KEYS: Final = frozenset(
    {
        "instance_id",
        "current_generation",
        "pod_uid",
        "image_digest",
        "binding_revision_id",
    }
)


def _image_digest_of(image_id: str | None) -> str | None:
    if not image_id:
        return None
    marker = image_id.rfind("sha256:")
    return image_id[marker:] if marker >= 0 else image_id


def _label_value(value: str) -> str:
    import re

    sanitized = re.sub(r"[^a-z0-9-]+", "-", value.lower()).strip("-")
    return (sanitized[:63].rstrip("-") or "unset") if sanitized else "unset"


def parse_ledger_snapshot(path: Path) -> list[dict[str, Any]]:
    """Validate and return the ``instances`` list from a schema-v1 ledger snapshot."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping) or raw.get("schema_version") != 1:
        raise ValueError("ledger snapshot requires schema_version == 1")
    instances = raw.get("instances")
    if not isinstance(instances, list):
        raise ValueError("ledger snapshot requires an 'instances' list")
    validated: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for index, item in enumerate(instances):
        if not isinstance(item, Mapping):
            raise ValueError(f"instances[{index}] must be an object")
        missing = sorted(_REQUIRED_ENTRY_KEYS - set(item.keys()))
        if missing:
            raise ValueError(f"instances[{index}] missing required keys: {missing}")
        instance_id = item["instance_id"]
        generation = item["current_generation"]
        pod_uid = item["pod_uid"]
        image_digest = item["image_digest"]
        binding_revision_id = item["binding_revision_id"]
        if (
            not isinstance(instance_id, str)
            or not instance_id
            or type(generation) is not int
            or generation < 1
            or not isinstance(pod_uid, str)
            or not pod_uid
            or not isinstance(image_digest, str)
            or not image_digest.startswith("sha256:")
            or not isinstance(binding_revision_id, str)
            or not binding_revision_id
        ):
            raise ValueError(f"instances[{index}] carries invalid field types or values")
        if instance_id in seen_ids:
            raise ValueError(f"duplicate instance_id in ledger snapshot: {instance_id}")
        seen_ids.add(instance_id)
        validated.append(dict(item))
    return validated


def adopt_live_pods(
    *,
    api: KubernetesApi,
    node_id: str,
    snapshot_path: Path,
    approved_templates: Sequence[ApprovedRuntimeTemplate] = (),
    now: datetime | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Verify every snapshot instance against live Pods, then idempotently adopt or exit 2."""
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    at = now or datetime.now(UTC)
    templates_by_id = {template.template_id: template for template in approved_templates}

    try:
        entries = parse_ledger_snapshot(snapshot_path)
    except (OSError, ValueError) as error:
        err.write(
            json.dumps({"status": "invalid_snapshot", "error": str(error)}, ensure_ascii=False)
            + "\n"
        )
        return 2

    try:
        live_pods = api.list_pods()
    except (KubernetesUnavailableError, KubernetesApiError) as error:
        err.write(
            json.dumps({"status": "kubernetes_error", "error": str(error)}, ensure_ascii=False)
            + "\n"
        )
        return 2

    matched_plan: list[tuple[dict[str, Any], PodState]] = []
    discrepancies: list[dict[str, Any]] = []

    for entry in entries:
        instance_id = str(entry["instance_id"])
        expected_gen = int(entry["current_generation"])
        expected_uid = str(entry["pod_uid"])
        expected_digest = str(entry["image_digest"])
        expected_binding = str(entry["binding_revision_id"])

        candidates = [
            pod
            for pod in live_pods
            if pod.annotations.get(INSTANCE_ID_ANNOTATION) == instance_id or pod.uid == expected_uid
        ]
        if not candidates:
            discrepancies.append(
                {
                    "instance_id": instance_id,
                    "reason": "pod_not_found",
                    "expected_generation": expected_gen,
                    "expected_pod_uid": expected_uid,
                }
            )
            continue
        if len(candidates) > 1:
            discrepancies.append(
                {
                    "instance_id": instance_id,
                    "reason": "ambiguous_pods",
                    "matched_pods": [pod.name for pod in candidates],
                }
            )
            continue

        pod = candidates[0]
        reasons: list[str] = []
        if pod.deleting or pod.phase != "Running" or not pod.ready:
            reasons.append(
                f"pod_not_ready(phase={pod.phase},ready={pod.ready},deleting={pod.deleting})"
            )
        if pod.uid != expected_uid:
            reasons.append(f"pod_uid_mismatch(expected={expected_uid},actual={pod.uid})")
        observed_gen = pod.labels.get(GENERATION_LABEL) or pod.annotations.get(
            INSTANCE_GENERATION_ANNOTATION
        )
        if observed_gen != str(expected_gen):
            reasons.append(f"generation_mismatch(expected={expected_gen},actual={observed_gen})")
        actual_digest = _image_digest_of(pod.image_id)
        if actual_digest != expected_digest:
            reasons.append(
                f"image_digest_mismatch(expected={expected_digest},actual={actual_digest})"
            )
        if (
            pod.labels.get(MANAGED_BY_LABEL) != MANAGED_BY_VALUE
            and pod.labels.get(APP_MANAGED_BY_LABEL) != MANAGED_BY_CONTROLLER_VALUE
        ):
            reasons.append("unmanaged_pod_label")
        recorded_binding = pod.annotations.get(BINDING_REVISION_ID_ANNOTATION)
        if recorded_binding is not None and recorded_binding != expected_binding:
            reasons.append(
                f"binding_revision_mismatch(expected={expected_binding},actual={recorded_binding})"
            )

        if reasons:
            discrepancies.append(
                {
                    "instance_id": instance_id,
                    "pod_name": pod.name,
                    "reasons": reasons,
                }
            )
        else:
            matched_plan.append((entry, pod))

    # Strict zero-write abort on any discrepancy across the snapshot!
    if discrepancies:
        err.write(
            json.dumps(
                {"status": "mismatch", "discrepancies": discrepancies},
                ensure_ascii=False,
                sort_keys=True,
            )
            + "\n"
        )
        return 2

    adopted_receipts: list[str] = []
    try:
        for entry, pod in matched_plan:
            request = _reconstruct_prepare_request(
                entry=entry,
                pod=pod,
                node_id=node_id,
                templates_by_id=templates_by_id,
                at=at,
            )
            req_payload = request_payload(request)
            req_jcs = canonical_json_text(req_payload)
            req_digest = canonical_json_sha256(req_payload)
            deadline_us = str(datetime_to_unix_micros(request.deadline_at))

            patch_annotations = {
                INSTANCE_ID_ANNOTATION: request.instance_id,
                TEMPLATE_ID_ANNOTATION: request.approved_template_id,
                CONFIG_DIGEST_ANNOTATION: request.config_digest,
                FENCING_TOKEN_ANNOTATION: str(request.fencing_token),
                INTENT_ID_ANNOTATION: request.intent_id,
                INSTANCE_GENERATION_ANNOTATION: str(request.instance_generation),
                PREPARE_JCS_SHA256_ANNOTATION: req_digest,
                WARMUP_DEADLINE_US_ANNOTATION: deadline_us,
                BINDING_REVISION_ID_ANNOTATION: request.binding_revision_id,
                PREPARE_REQUEST_JCS_ANNOTATION: req_jcs,
            }
            missing_or_diff = {
                key: value
                for key, value in patch_annotations.items()
                if pod.annotations.get(key) != value
            }
            if missing_or_diff:
                api.patch_pod_annotations(pod.name, missing_or_diff)

            intent = RuntimeInstanceIntent(
                request=request,
                created_at=at,
                updated_at=at,
                intent_state=RuntimeIntentState.SUCCEEDED,
                observed_instance_state=ObservedInstanceState.READY,
                memory_hold=MemoryHold.STEADY,
            )
            record_payload = intent_record_payload(intent)
            record_jcs = canonical_json_text(record_payload)
            record_digest = canonical_json_sha256(record_payload)
            cm_name = receipt_configmap_name(
                "ready-obs",
                request.instance_id,
                request.instance_generation,
                obs_seq=1,
            )
            existing_cm = api.get_config_map(cm_name)
            if existing_cm is None:
                api.create_config_map(
                    {
                        "apiVersion": "v1",
                        "kind": "ConfigMap",
                        "immutable": True,
                        "metadata": {
                            "name": cm_name,
                            "namespace": api.namespace,
                            "labels": {
                                APP_MANAGED_BY_LABEL: MANAGED_BY_CONTROLLER_VALUE,
                                RECEIPT_NODE_ID_LABEL: _label_value(node_id),
                                INSTANCE_HASH_LABEL: instance_sha12(request.instance_id),
                                RECEIPT_GENERATION_LABEL: str(request.instance_generation),
                                RECEIPT_KIND_LABEL: "ready-obs",
                            },
                            "annotations": {
                                INSTANCE_ID_ANNOTATION: request.instance_id,
                                INTENT_ID_ANNOTATION: request.intent_id,
                                PAYLOAD_JCS_SHA256_ANNOTATION: record_digest,
                            },
                        },
                        "data": {
                            "intent_record.jcs.json": record_jcs,
                            "digest": record_digest,
                        },
                    }
                )
            adopted_receipts.append(cm_name)
    except (KubernetesUnavailableError, KubernetesApiError, KubernetesOwnershipError) as error:
        err.write(
            json.dumps({"status": "adoption_write_failed", "error": str(error)}, ensure_ascii=False)
            + "\n"
        )
        return 2

    out.write(
        json.dumps(
            {
                "status": "adopted",
                "adopted_count": len(adopted_receipts),
                "receipts": adopted_receipts,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        + "\n"
    )
    return 0


def _reconstruct_prepare_request(
    *,
    entry: Mapping[str, Any],
    pod: PodState,
    node_id: str,
    templates_by_id: Mapping[str, ApprovedRuntimeTemplate],
    at: datetime,
) -> RuntimeInstanceIntentRequest:
    raw_existing = pod.annotations.get(PREPARE_REQUEST_JCS_ANNOTATION)
    if raw_existing:
        decoded = json.loads(raw_existing)
        if isinstance(decoded, Mapping):
            return parse_request(decoded)

    instance_id = str(entry["instance_id"])
    generation = int(entry["current_generation"])
    binding_revision_id = str(entry["binding_revision_id"])
    template_id = str(
        entry.get("approved_template_id")
        or pod.annotations.get(TEMPLATE_ID_ANNOTATION)
        or "template-adopted"
    )
    template = templates_by_id.get(template_id)
    pool_id = str(
        entry.get("pool_id")
        or pod.labels.get(POOL_ID_LABEL)
        or (next(iter(sorted(template.allowed_pool_ids))) if template else "asr-batch")
    )
    gateway_id = str(entry.get("gateway_id") or "gateway-adopted")
    manifest_id = str(entry.get("manifest_id") or "manifest-adopted")
    config_digest = str(
        entry.get("config_digest")
        or pod.annotations.get(CONFIG_DIGEST_ANNOTATION)
        or ("sha256:" + "0" * 64)
    )
    raw_fencing = entry.get("fencing_token") or pod.annotations.get(FENCING_TOKEN_ANNOTATION) or "1"
    fencing_token = int(raw_fencing) if str(raw_fencing).isdigit() and int(raw_fencing) >= 1 else 1
    intent_id = str(
        entry.get("intent_id")
        or pod.annotations.get(INTENT_ID_ANNOTATION)
        or f"adopt-{instance_sha12(instance_id)}-g{generation}"
    )
    mem_bytes = template.container_memory_limit_bytes if template is not None else 1024**3
    arch = (
        template.memory_architecture if template is not None else MemoryArchitecture.UNIFIED_MEMORY
    )
    vector = (
        RuntimeMemoryVector(unified_memory_bytes=mem_bytes)
        if arch is MemoryArchitecture.UNIFIED_MEMORY
        else RuntimeMemoryVector(device_memory_bytes=mem_bytes, host_memory_bytes=mem_bytes)
    )
    return RuntimeInstanceIntentRequest(
        intent_id=intent_id,
        target_node_id=node_id,
        pool_id=pool_id,
        gateway_id=gateway_id,
        instance_id=instance_id,
        instance_generation=generation,
        approved_template_id=template_id,
        binding_revision_id=binding_revision_id,
        manifest_id=manifest_id,
        config_digest=config_digest,
        action=RuntimeActionKind.PREPARE,
        fencing_token=fencing_token,
        reserved_memory=RuntimeMemoryReservation(architecture=arch, peak=vector, steady=vector),
        deadline_at=at + timedelta(minutes=10),
    )

"""Stateless Kubernetes ConfigMap receipt and Pod-annotation intent store (S2.2).

Eliminates local SQLite state in ``SPEECHNEXUS_CONTROLLER_RUNTIME=k8s`` mode while
keeping ``node-controller`` completely disconnected from PostgreSQL:

* Unresolved in-flight actions live in process memory and on the engine Pod's
  annotations (``speechnexus.io/prepare-request-jcs``,
  ``speechnexus.io/stop-checkpoint-jcs``).
* First-ready observations and released stop proofs are anchored in bounded
  RFC 1123 (``<= 63`` chars) ``immutable: true`` ConfigMaps carrying
  ``app.kubernetes.io/managed-by: speechnexus-node-controller``:
  ``sn-{ready-obs|stop-receipt}-<slug12>-<sha12>-g<gen>[-r<obs_seq>]``.
* Ledger consumption marks ``metadata.annotations["speechnexus.io/settled-at-us"]``
  via ``PATCH`` and prunes settled receipts older than the per-instance ``N=4``
  generation retention window (``< max_generation - 3``). Any ``PATCH`` or
  ``DELETE`` verifies ``app.kubernetes.io/managed-by=speechnexus-node-controller``
  first and refuses foreign ConfigMaps.
"""

from __future__ import annotations

import copy
import json
import re
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Final

from speechnexus_node_controller.domain.canonical_json import (
    APP_MANAGED_BY_LABEL,
    INSTANCE_HASH_LABEL,
    INTENT_ID_ANNOTATION,
    MANAGED_BY_CONTROLLER_VALUE,
    PAYLOAD_JCS_SHA256_ANNOTATION,
    PREPARE_REQUEST_JCS_ANNOTATION,
    RECEIPT_GENERATION_LABEL,
    RECEIPT_KIND_LABEL,
    RECEIPT_NODE_ID_LABEL,
    SETTLED_AT_US_ANNOTATION,
    SETTLED_RECEIPT_RETENTION_GENERATIONS,
    STOP_CHECKPOINT_JCS_ANNOTATION,
    ReceiptKind,
    canonical_json_sha256,
    canonical_json_text,
    datetime_to_unix_micros,
    instance_sha12,
    receipt_configmap_name,
)
from speechnexus_node_controller.domain.intents import (
    IntentConflictError,
    InvalidRuntimeRequestError,
    MemoryHold,
    ObservedInstanceState,
    RuntimeActionKind,
    RuntimeControllerUnavailableError,
    RuntimeInstanceIntent,
    RuntimeInstanceIntentRequest,
    RuntimeIntentState,
)
from speechnexus_node_controller.domain.payloads import (
    intent_record_payload,
    parse_intent_record,
    parse_request,
)
from speechnexus_node_controller.domain.stop_checkpoint import (
    StopCheckpoint,
    parse_stop_checkpoint,
    stop_checkpoint_payload,
)
from speechnexus_node_controller.infrastructure.kubernetes_api import (
    ConfigMapState,
    KubernetesApiError,
    KubernetesOwnershipError,
    KubernetesUnavailableError,
    PodState,
)

INSTANCE_ID_ANNOTATION: Final = "speechnexus.io/instance-id"
_LABEL_SAFE: Final = re.compile(r"[^a-z0-9-]+")


def _label_value(raw: str) -> str:
    sanitized = _LABEL_SAFE.sub("-", raw.lower()).strip("-")
    if not sanitized:
        return "unset"
    return sanitized[:63].rstrip("-") or "unset"


class KubernetesReceiptIntentStore:
    """``IntentStore`` + ``StopCheckpointStore`` backed by bounded K8s ConfigMap receipts."""

    def __init__(
        self,
        *,
        api: Any,
        node_id: str,
        pod_name_for: Callable[[RuntimeInstanceIntentRequest], str] | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._api = api
        self._node_id = node_id
        self._pod_name_for = pod_name_for
        self._now = now or (lambda: datetime.now(UTC))
        self._lock = threading.RLock()
        self._intents: dict[str, RuntimeInstanceIntent] = {}
        self._checkpoints: dict[str, StopCheckpoint] = {}

    def close(self) -> None:
        return None

    def probe(self) -> None:
        self._api.ping()

    def get(self, intent_id: str) -> RuntimeInstanceIntent | None:
        with self._lock:
            local = self._intents.get(intent_id)
            if local is not None:
                return copy.deepcopy(local)
            for intent in self._load_cluster_intents():
                if intent.intent_id == intent_id:
                    return intent
            return None

    def add(self, intent: RuntimeInstanceIntent) -> None:
        with self._lock:
            if self.get(intent.intent_id) is not None:
                raise ValueError(f"runtime intent {intent.intent_id} is already stored")
            self._intents[intent.intent_id] = copy.deepcopy(intent)

    def save(self, intent: RuntimeInstanceIntent, *, expected_version: int) -> None:
        with self._lock:
            current = self._intents.get(intent.intent_id)
            if current is None:
                current = self.get(intent.intent_id)
            if current is None or current.version != expected_version:
                raise ValueError(
                    f"runtime intent {intent.intent_id} was not stored at version "
                    f"{expected_version}"
                )
            stored = copy.deepcopy(intent)
            if (
                stored.action is RuntimeActionKind.PREPARE
                and stored.intent_state is RuntimeIntentState.SUCCEEDED
                and stored.observed_instance_state is ObservedInstanceState.READY
            ):
                self._persist_ready_receipt(stored)
            elif (
                stored.action is RuntimeActionKind.STOP
                and stored.intent_state is RuntimeIntentState.SUCCEEDED
                and stored.stop_evidence is not None
            ):
                checkpoint = self._checkpoints.get(stored.intent_id)
                if checkpoint is not None and checkpoint.stage == "released":
                    self._persist_stop_receipt(checkpoint, stored)
            self._intents[stored.intent_id] = stored

    def list_instances(self) -> list[str]:
        with self._lock:
            seen: dict[str, None] = {}
            for intent in self._intents.values():
                seen.setdefault(intent.instance_id, None)
            for intent in self._load_cluster_intents():
                seen.setdefault(intent.instance_id, None)
            return list(seen)

    def list_for_instance(self, instance_id: str) -> list[RuntimeInstanceIntent]:
        with self._lock:
            by_id: dict[str, RuntimeInstanceIntent] = {}
            for intent in self._load_cluster_intents(instance_id=instance_id):
                if intent.instance_id == instance_id:
                    by_id[intent.intent_id] = intent
            for intent in self._intents.values():
                if intent.instance_id == instance_id:
                    existing = by_id.get(intent.intent_id)
                    if existing is None or intent.version >= existing.version:
                        by_id[intent.intent_id] = copy.deepcopy(intent)
            return sorted(
                by_id.values(),
                key=lambda item: (
                    item.instance_generation,
                    0 if item.action is RuntimeActionKind.PREPARE else 1,
                    item.created_at,
                    item.intent_id,
                ),
            )

    def list_unresolved(
        self, *, after_intent_id: str | None, limit: int
    ) -> list[RuntimeInstanceIntent]:
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("an observation page requires a limit within 1..500")
        with self._lock:
            floor = after_intent_id or ""
            unresolved = [
                copy.deepcopy(intent)
                for intent in self._intents.values()
                if intent.intent_state.is_unresolved and intent.intent_id > floor
            ]
            unresolved.sort(key=lambda item: item.intent_id)
            return unresolved[:limit]

    def get_stop_checkpoint(self, request: RuntimeInstanceIntentRequest) -> StopCheckpoint | None:
        with self._lock:
            checkpoint = self._checkpoints.get(request.intent_id)
            if checkpoint is None:
                checkpoint = self._load_stop_checkpoint_from_cluster(request)
                if checkpoint is not None:
                    self._checkpoints[request.intent_id] = checkpoint
            if checkpoint is not None and checkpoint.request != request:
                raise IntentConflictError("the stop checkpoint belongs to another original request")
            return checkpoint

    def save_stop_checkpoint(self, checkpoint: StopCheckpoint) -> StopCheckpoint:
        with self._lock:
            recorded_intent = self._intents.get(checkpoint.request.intent_id)
            if recorded_intent is not None and recorded_intent.request != checkpoint.request:
                raise IntentConflictError("a checkpoint requires the persisted original stop")
            current = self._checkpoints.get(checkpoint.request.intent_id)
            if current is None:
                current = self._load_stop_checkpoint_from_cluster(checkpoint.request)
            if current is None:
                if checkpoint.stage != "targeted":
                    raise InvalidRuntimeRequestError("the original target must be committed first")
                updated = checkpoint
            else:
                updated = current.advance(checkpoint)

            self._checkpoints[checkpoint.request.intent_id] = updated
            if updated.stage == "released":
                intent_for_receipt = self._build_released_stop_intent(updated, recorded_intent)
                self._persist_stop_receipt(updated, intent_for_receipt)
            elif updated.stage == "targeted":
                self._persist_inflight_checkpoint_on_pod(updated)
            return updated

    def settle_receipt(
        self,
        config_map_name: str,
        *,
        settled_at: datetime | int | None = None,
        current_generation: int | None = None,
    ) -> ConfigMapState:
        """Mark a managed receipt ConfigMap settled via ``PATCH`` and prune ``> N=4`` history."""
        settled_us = self._resolve_settled_us(settled_at)
        try:
            existing = self._api.get_config_map(config_map_name)
            if existing is None:
                raise KubernetesApiError(404, f"receipt ConfigMap {config_map_name} not found")
            self._require_managed_config_map(existing)
            patched: ConfigMapState = self._api.patch_config_map_annotations(
                config_map_name,
                {SETTLED_AT_US_ANNOTATION: str(settled_us)},
            )
            instance_id = patched.annotations.get(INSTANCE_ID_ANNOTATION)
            if instance_id:
                self.prune_settled_receipts(instance_id, current_generation=current_generation)
            return patched
        except KubernetesOwnershipError:
            raise
        except (KubernetesUnavailableError, KubernetesApiError) as error:
            raise RuntimeControllerUnavailableError(
                f"failed to settle receipt ConfigMap {config_map_name}: {type(error).__name__}"
            ) from error

    def settle_generation(
        self,
        instance_id: str,
        instance_generation: int,
        *,
        kind: ReceiptKind | None = None,
        settled_at: datetime | int | None = None,
        current_generation: int | None = None,
    ) -> tuple[ConfigMapState, ...]:
        """
        Mark all matching receipts of ``(instance_id, instance_generation)`` settled and
        prune.
        """
        settled_us = self._resolve_settled_us(settled_at)
        sha12 = instance_sha12(instance_id)
        selector = (
            f"{APP_MANAGED_BY_LABEL}={MANAGED_BY_CONTROLLER_VALUE},{INSTANCE_HASH_LABEL}={sha12}"
        )
        try:
            candidates = self._api.list_config_maps(label_selector=selector)
            settled: list[ConfigMapState] = []
            for cm in candidates:
                self._require_managed_config_map(cm)
                if cm.annotations.get(INSTANCE_ID_ANNOTATION) != instance_id:
                    continue
                if cm.labels.get(RECEIPT_GENERATION_LABEL) != str(instance_generation):
                    continue
                if kind is not None and cm.labels.get(RECEIPT_KIND_LABEL) != kind:
                    continue
                patched = self._api.patch_config_map_annotations(
                    cm.name,
                    {SETTLED_AT_US_ANNOTATION: str(settled_us)},
                )
                settled.append(patched)
            anchor = current_generation if current_generation is not None else instance_generation
            self.prune_settled_receipts(instance_id, current_generation=anchor)
            return tuple(settled)
        except KubernetesOwnershipError:
            raise
        except (KubernetesUnavailableError, KubernetesApiError) as error:
            raise RuntimeControllerUnavailableError(
                f"failed to settle receipts for {instance_id}: {type(error).__name__}"
            ) from error

    def prune_settled_receipts(
        self,
        instance_id: str,
        *,
        current_generation: int | None = None,
    ) -> tuple[str, ...]:
        """Delete settled managed receipts outside the ``N=4`` window (``< max_gen - 3``).

        Unsettled receipts (without ``speechnexus.io/settled-at-us``) and objects
        lacking ``app.kubernetes.io/managed-by=speechnexus-node-controller`` are
        never deleted.
        """
        sha12 = instance_sha12(instance_id)
        selector = f"{INSTANCE_HASH_LABEL}={sha12}"
        items: tuple[ConfigMapState, ...] = self._api.list_config_maps(label_selector=selector)
        managed_for_instance: list[tuple[int, str, ConfigMapState]] = []
        for cm in items:
            if cm.labels.get(APP_MANAGED_BY_LABEL) != MANAGED_BY_CONTROLLER_VALUE:
                continue
            if cm.annotations.get(INSTANCE_ID_ANNOTATION) != instance_id:
                continue
            raw_gen = cm.labels.get(RECEIPT_GENERATION_LABEL, "")
            if not raw_gen.isdigit():
                continue
            gen = int(raw_gen)
            if gen < 1:
                continue
            kind = cm.labels.get(RECEIPT_KIND_LABEL, "")
            managed_for_instance.append((gen, kind, cm))

        if not managed_for_instance:
            return ()

        max_gen = max(gen for gen, _, _ in managed_for_instance)
        if current_generation is not None and current_generation > max_gen:
            max_gen = current_generation
        min_retained_gen = max_gen - (SETTLED_RECEIPT_RETENTION_GENERATIONS - 1)

        unsettled_ready_gens = {
            gen
            for gen, kind, cm in managed_for_instance
            if kind == "ready-obs" and SETTLED_AT_US_ANNOTATION not in cm.annotations
        }
        settled_stop_gens = {
            gen
            for gen, kind, cm in managed_for_instance
            if kind == "stop-receipt" and SETTLED_AT_US_ANNOTATION in cm.annotations
        }

        deleted: list[str] = []
        ordered = sorted(managed_for_instance, key=lambda entry: (entry[0], entry[2].name))
        # 1) Prune settled receipts strictly older than the N=4 generation window (< max_gen - 3),
        # never orphaning an unsettled ready-obs by deleting its matching stop-receipt first.
        for gen, kind, cm in ordered:
            if SETTLED_AT_US_ANNOTATION not in cm.annotations:
                continue
            if gen < min_retained_gen:
                if kind == "stop-receipt" and gen in unsettled_ready_gens:
                    continue
                self._require_managed_config_map(cm)
                if self._api.delete_config_map(cm.name, uid=cm.uid):
                    deleted.append(cm.name)

        # 2) Within the retained window, compact settled ready-obs receipts on generations that
        # already have a settled stop-receipt when total settled receipts exceed N=4.
        remaining_settled = [
            (gen, kind, cm)
            for gen, kind, cm in ordered
            if cm.name not in deleted and SETTLED_AT_US_ANNOTATION in cm.annotations
        ]
        if len(remaining_settled) > SETTLED_RECEIPT_RETENTION_GENERATIONS:
            for gen, kind, cm in remaining_settled:
                if (
                    len(remaining_settled)
                    - len([d for d in deleted if any(d == x[2].name for x in remaining_settled)])
                    <= SETTLED_RECEIPT_RETENTION_GENERATIONS
                ):
                    break
                if kind == "ready-obs" and gen in settled_stop_gens:
                    self._require_managed_config_map(cm)
                    if self._api.delete_config_map(cm.name, uid=cm.uid):
                        deleted.append(cm.name)
        return tuple(deleted)

    def delete_managed_config_map(self, name: str) -> bool:
        """Delete a ConfigMap only after verifying ``app.kubernetes.io/managed-by`` ownership."""
        existing = self._api.get_config_map(name)
        if existing is None:
            return False
        self._require_managed_config_map(existing)
        return bool(self._api.delete_config_map(name, uid=existing.uid))

    @staticmethod
    def _require_managed_config_map(cm: ConfigMapState) -> None:
        if cm.labels.get(APP_MANAGED_BY_LABEL) != MANAGED_BY_CONTROLLER_VALUE:
            raise KubernetesOwnershipError(
                f"refusing to mutate ConfigMap {cm.name!r}: missing "
                f"{APP_MANAGED_BY_LABEL}={MANAGED_BY_CONTROLLER_VALUE}"
            )

    def _resolve_settled_us(self, settled_at: datetime | int | None) -> int:
        if settled_at is None:
            return datetime_to_unix_micros(self._now())
        if isinstance(settled_at, datetime):
            return datetime_to_unix_micros(settled_at)
        if type(settled_at) is int and settled_at > 0:
            return settled_at
        raise ValueError("settled_at must be a positive microsecond integer or aware datetime")

    def _persist_ready_receipt(self, intent: RuntimeInstanceIntent) -> ConfigMapState:
        payload = intent_record_payload(intent)
        jcs_text = canonical_json_text(payload)
        digest = canonical_json_sha256(payload)
        obs_seq = 1
        while True:
            name = receipt_configmap_name(
                "ready-obs",
                intent.instance_id,
                intent.instance_generation,
                obs_seq=obs_seq,
            )
            try:
                existing: ConfigMapState | None = self._api.get_config_map(name)
                if existing is not None:
                    if existing.data.get("digest") == digest:
                        return existing
                    obs_seq += 1
                    continue
                manifest = self._receipt_manifest(
                    name=name,
                    kind="ready-obs",
                    instance_id=intent.instance_id,
                    instance_generation=intent.instance_generation,
                    intent_id=intent.intent_id,
                    digest=digest,
                    data={
                        "intent_record.jcs.json": jcs_text,
                        "digest": digest,
                    },
                )
                created: ConfigMapState = self._api.create_config_map(manifest)
                return created
            except KubernetesApiError as error:
                if error.status_code == 409:
                    existing = self._api.get_config_map(name)
                    if existing is not None and existing.data.get("digest") == digest:
                        return existing
                    obs_seq += 1
                    continue
                raise RuntimeControllerUnavailableError(
                    "failed to persist ready-obs ConfigMap receipt"
                ) from error
            except KubernetesUnavailableError as error:
                raise RuntimeControllerUnavailableError(
                    "failed to persist ready-obs ConfigMap receipt"
                ) from error

    def _persist_stop_receipt(
        self, checkpoint: StopCheckpoint, intent: RuntimeInstanceIntent
    ) -> ConfigMapState:
        checkpoint_payload = stop_checkpoint_payload(checkpoint)
        intent_payload = intent_record_payload(intent)
        checkpoint_jcs = canonical_json_text(checkpoint_payload)
        intent_jcs = canonical_json_text(intent_payload)
        digest = canonical_json_sha256({"checkpoint": checkpoint_payload, "intent": intent_payload})
        name = receipt_configmap_name(
            "stop-receipt",
            checkpoint.request.instance_id,
            checkpoint.request.instance_generation,
        )
        try:
            existing: ConfigMapState | None = self._api.get_config_map(name)
            if existing is not None:
                self._require_managed_config_map(existing)
                return existing
            manifest = self._receipt_manifest(
                name=name,
                kind="stop-receipt",
                instance_id=checkpoint.request.instance_id,
                instance_generation=checkpoint.request.instance_generation,
                intent_id=checkpoint.request.intent_id,
                digest=digest,
                data={
                    "checkpoint.jcs.json": checkpoint_jcs,
                    "intent_record.jcs.json": intent_jcs,
                    "digest": digest,
                },
            )
            created: ConfigMapState = self._api.create_config_map(manifest)
            return created
        except KubernetesOwnershipError:
            raise
        except (KubernetesUnavailableError, KubernetesApiError) as error:
            if isinstance(error, KubernetesApiError) and error.status_code == 409:
                existing = self._api.get_config_map(name)
                if existing is not None:
                    self._require_managed_config_map(existing)
                    return existing
            raise RuntimeControllerUnavailableError(
                "failed to persist stop-receipt ConfigMap"
            ) from error

    def _receipt_manifest(
        self,
        *,
        name: str,
        kind: ReceiptKind,
        instance_id: str,
        instance_generation: int,
        intent_id: str,
        digest: str,
        data: dict[str, str],
    ) -> dict[str, Any]:
        return {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "immutable": True,
            "metadata": {
                "name": name,
                "namespace": self._api.namespace,
                "labels": {
                    APP_MANAGED_BY_LABEL: MANAGED_BY_CONTROLLER_VALUE,
                    RECEIPT_NODE_ID_LABEL: _label_value(self._node_id),
                    INSTANCE_HASH_LABEL: instance_sha12(instance_id),
                    RECEIPT_GENERATION_LABEL: str(instance_generation),
                    RECEIPT_KIND_LABEL: kind,
                },
                "annotations": {
                    INSTANCE_ID_ANNOTATION: instance_id,
                    INTENT_ID_ANNOTATION: intent_id,
                    PAYLOAD_JCS_SHA256_ANNOTATION: digest,
                },
            },
            "data": data,
        }

    def _build_released_stop_intent(
        self,
        checkpoint: StopCheckpoint,
        recorded: RuntimeInstanceIntent | None,
    ) -> RuntimeInstanceIntent:
        assert checkpoint.exited_at is not None and checkpoint.released_at is not None
        created_at = (
            min(recorded.created_at, checkpoint.exited_at)
            if recorded is not None
            else checkpoint.exited_at
        )
        updated_at = max(
            recorded.updated_at if recorded is not None else checkpoint.released_at,
            checkpoint.released_at,
            self._now(),
        )
        evidence = checkpoint.evidence()
        assert evidence is not None
        return RuntimeInstanceIntent(
            request=checkpoint.request,
            created_at=created_at,
            updated_at=updated_at,
            intent_state=RuntimeIntentState.SUCCEEDED,
            observed_instance_state=ObservedInstanceState.STOPPED,
            memory_hold=MemoryHold.NONE,
            stop_evidence=evidence,
            error_code=None,
            version=max(recorded.version if recorded is not None else 2, 2),
        )

    def _persist_inflight_checkpoint_on_pod(self, checkpoint: StopCheckpoint) -> None:
        if not hasattr(self._api, "patch_pod_annotations"):
            return
        pod_name = self._expected_pod_name(checkpoint.request)
        try:
            pod = self._api.get_pod(pod_name)
            if pod is None or pod.uid != checkpoint.container_id:
                return
            jcs = canonical_json_text(stop_checkpoint_payload(checkpoint))
            self._api.patch_pod_annotations(pod_name, {STOP_CHECKPOINT_JCS_ANNOTATION: jcs})
        except KubernetesUnavailableError, KubernetesApiError, KubernetesOwnershipError:
            # Pre-release Pod annotation is a best-effort mid-termination hint;
            # absence without a released sn-stop-receipt-* fails closed by design.
            return

    def _load_stop_checkpoint_from_cluster(
        self, request: RuntimeInstanceIntentRequest
    ) -> StopCheckpoint | None:
        if not hasattr(self._api, "get_config_map"):
            return None
        name = receipt_configmap_name(
            "stop-receipt",
            request.instance_id,
            request.instance_generation,
        )
        try:
            cm = self._api.get_config_map(name)
            if (
                cm is not None
                and cm.labels.get(APP_MANAGED_BY_LABEL) == MANAGED_BY_CONTROLLER_VALUE
                and "checkpoint.jcs.json" in cm.data
            ):
                parsed = json.loads(cm.data["checkpoint.jcs.json"])
                if isinstance(parsed, dict):
                    return parse_stop_checkpoint(parsed)
            pod = self._api.get_pod(self._expected_pod_name(request))
            if pod is not None and STOP_CHECKPOINT_JCS_ANNOTATION in pod.annotations:
                raw = json.loads(pod.annotations[STOP_CHECKPOINT_JCS_ANNOTATION])
                if isinstance(raw, dict):
                    return parse_stop_checkpoint(raw)
        except (
            KubernetesUnavailableError,
            KubernetesApiError,
            ValueError,
            InvalidRuntimeRequestError,
        ) as error:
            raise RuntimeControllerUnavailableError(
                "the cluster stop receipt store is unavailable"
            ) from error
        return None

    def _load_cluster_intents(
        self, *, instance_id: str | None = None
    ) -> list[RuntimeInstanceIntent]:
        if not hasattr(self._api, "list_config_maps"):
            return []
        selector_parts = [
            f"{APP_MANAGED_BY_LABEL}={MANAGED_BY_CONTROLLER_VALUE}",
            f"{RECEIPT_NODE_ID_LABEL}={_label_value(self._node_id)}",
        ]
        if instance_id is not None:
            selector_parts.append(f"{INSTANCE_HASH_LABEL}={instance_sha12(instance_id)}")
        try:
            cms: tuple[ConfigMapState, ...] = self._api.list_config_maps(
                label_selector=",".join(selector_parts)
            )
        except (KubernetesUnavailableError, KubernetesApiError) as error:
            raise RuntimeControllerUnavailableError(
                "the cluster receipt store is unavailable"
            ) from error
        by_intent_id: dict[str, RuntimeInstanceIntent] = {}
        for cm in cms:
            if cm.labels.get(APP_MANAGED_BY_LABEL) != MANAGED_BY_CONTROLLER_VALUE:
                continue
            if (
                instance_id is not None
                and cm.annotations.get(INSTANCE_ID_ANNOTATION) != instance_id
            ):
                continue
            raw_record = cm.data.get("intent_record.jcs.json")
            if not raw_record:
                continue
            try:
                decoded = json.loads(raw_record)
                if not isinstance(decoded, dict):
                    continue
                intent = parse_intent_record(decoded)
            except ValueError, InvalidRuntimeRequestError:
                continue
            existing = by_intent_id.get(intent.intent_id)
            if existing is None or intent.version >= existing.version:
                by_intent_id[intent.intent_id] = intent

        # Reconstruct any in-flight live engine Pod prepare intent not yet covered by ready-obs.
        if hasattr(self._api, "list_pods"):
            try:
                pods: tuple[PodState, ...] = self._api.list_pods(
                    label_selector=f"speechnexus.io/node-id={_label_value(self._node_id)}"
                )
            except KubernetesUnavailableError, KubernetesApiError:
                pods = ()
            for pod in pods:
                if (
                    instance_id is not None
                    and pod.annotations.get(INSTANCE_ID_ANNOTATION) != instance_id
                ):
                    continue
                raw_req = pod.annotations.get(PREPARE_REQUEST_JCS_ANNOTATION)
                if not raw_req:
                    continue
                try:
                    req_dict = json.loads(raw_req)
                    if not isinstance(req_dict, dict):
                        continue
                    req = parse_request(req_dict)
                except ValueError, InvalidRuntimeRequestError:
                    continue
                if req.intent_id in by_intent_id:
                    continue
                now = self._now()
                observed_state = (
                    ObservedInstanceState.READY
                    if (pod.phase == "Running" and pod.ready and not pod.deleting)
                    else ObservedInstanceState.LOADING
                )
                intent_state = (
                    RuntimeIntentState.SUCCEEDED
                    if observed_state is ObservedInstanceState.READY
                    else RuntimeIntentState.RECONCILING
                )
                by_intent_id[req.intent_id] = RuntimeInstanceIntent(
                    request=req,
                    created_at=now,
                    updated_at=now,
                    intent_state=intent_state,
                    observed_instance_state=observed_state,
                    memory_hold=(
                        MemoryHold.STEADY
                        if observed_state is ObservedInstanceState.READY
                        else MemoryHold.PEAK
                    ),
                )
        return list(by_intent_id.values())

    def _expected_pod_name(self, request: RuntimeInstanceIntentRequest) -> str:
        if self._pod_name_for is not None:
            return self._pod_name_for(request)
        folded = (
            re.sub(
                r"[^a-z0-9-]+",
                "-",
                request.instance_id.lower().replace(".", "-").replace("_", "-").replace(":", "-"),
            ).strip("-")
            or "instance"
        )
        generation = str(request.instance_generation)
        stem = f"engine-{folded}-{generation}"
        if len(stem) <= 63:
            return stem
        import hashlib

        suffix = "-" + hashlib.sha256(request.instance_id.encode()).hexdigest()[:8]
        available = 63 - len("engine") - 1 - len(suffix) - 1 - len(generation)
        return f"engine-{folded[: max(available, 1)]}{suffix}-{generation}"

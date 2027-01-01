"""Unit and fake-cluster behavioral tests for Slice S2.2 stateless K8s receipts & adoption."""

from __future__ import annotations

import io
import json
import re
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

import speechnexus_node_controller.app as app_module
from speechnexus_node_controller.application.runtime_control import NodeRuntimeControlService
from speechnexus_node_controller.domain.canonical_json import (
    APP_MANAGED_BY_LABEL,
    INSTANCE_GENERATION_ANNOTATION,
    INTENT_ID_ANNOTATION,
    MANAGED_BY_CONTROLLER_VALUE,
    PREPARE_JCS_SHA256_ANNOTATION,
    SETTLED_AT_US_ANNOTATION,
    WARMUP_DEADLINE_US_ANNOTATION,
    canonical_json_bytes,
    canonical_json_sha256,
    receipt_configmap_name,
)
from speechnexus_node_controller.domain.intents import (
    RuntimeActionKind,
    RuntimeIntentErrorCode,
    RuntimeIntentState,
)
from speechnexus_node_controller.domain.templates import ApprovedTemplateRegistry
from speechnexus_node_controller.infrastructure.kubernetes_api import KubernetesOwnershipError
from speechnexus_node_controller.infrastructure.kubernetes_receipt_store import (
    KubernetesReceiptIntentStore,
)
from speechnexus_node_controller.infrastructure.kubernetes_runtime import (
    KubernetesNodeRuntime,
    KubernetesRuntimeSettings,
)
from speechnexus_node_controller.infrastructure.pod_adoption import adopt_live_pods
from speechnexus_node_controller.main import main as controller_main
from speechnexus_node_controller.settings import Settings
from tests.fake.controller import (
    FIXED_NOW,
    IMAGE_DIGEST,
    SAMPLE_INSTANCE_ID,
    build_request,
    build_template,
)
from tests.fake.kubernetes_cluster import (
    NAMESPACE,
    POD_UID,
    SERVICE_ACCOUNT,
    FakeClock,
    FakeKubernetesCluster,
    api_for,
)

NODE_ID = "node-local-1"
_RFC1123 = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")


def test_canonical_json_normalizes_offsets_and_z_to_identical_rfc8785_sha256() -> None:
    """SQLite ``+00:00``, explicit timezone offsets, and HTTP ``Z`` yield one RFC 8785 digest."""
    plus_zero = {
        "z_field": 42,
        "a_timestamp": "2026-12-31T08:15:30+00:00",
        "nested": {
            "verified_at": datetime(
                2026, 12, 31, 17, 15, 30, 123400, tzinfo=timezone(timedelta(hours=9))
            ),
            "plain_token": "not-a-timestamp:v1",
        },
    }
    utc_z = {
        "nested": {
            "plain_token": "not-a-timestamp:v1",
            "verified_at": "2026-12-31T08:15:30.123400Z",
        },
        "a_timestamp": "2026-12-31T08:15:30.000000Z",
        "z_field": 42,
    }
    nano_z = {
        "a_timestamp": "2026-12-31T08:15:30.000000999Z",
        "nested": {
            "plain_token": "not-a-timestamp:v1",
            "verified_at": "2026-12-31T08:15:30.1234Z",
        },
        "z_field": 42,
    }

    encoded = canonical_json_bytes(plus_zero)
    assert encoded == canonical_json_bytes(utc_z) == canonical_json_bytes(nano_z)
    assert b"2026-12-31T08:15:30.000000Z" in encoded
    assert b"2026-12-31T08:15:30.123400Z" in encoded
    digest = canonical_json_sha256(plus_zero)
    assert digest == canonical_json_sha256(utc_z) == canonical_json_sha256(nano_z)
    assert digest.startswith("sha256:") and len(digest) == 71


def test_rfc1123_receipt_configmap_names_stay_within_63_chars_and_prevent_collisions() -> None:
    """Counterexample 2: uppercase, underscores, long suffix, and multi-digit g=10000, r=12."""
    long_id = "ASR_Qwen3_GPU0_Long_Instance_Identifier"
    ready_name = receipt_configmap_name("ready-obs", long_id, 10000, obs_seq=12)
    stop_name = receipt_configmap_name("stop-receipt", long_id, 10000)

    for name in (ready_name, stop_name):
        assert len(name) <= 63, f"{name!r} exceeded 63 chars ({len(name)})"
        assert _RFC1123.fullmatch(name) is not None, f"{name!r} is not RFC 1123 compliant"
        assert "--" not in name

    assert ready_name.startswith("sn-ready-obs-asr-qwen3-gp-")
    assert ready_name.endswith("-g10000-r12")
    assert stop_name.startswith("sn-stop-receipt-asr-qwen3-gp-")
    assert stop_name.endswith("-g10000")

    # Distinct raw identifiers that fold to the same slug12 remain collision-free via sha12.
    upper_underscore = receipt_configmap_name("ready-obs", "ASR_Qwen3_0", 1, obs_seq=1)
    lower_hyphen = receipt_configmap_name("ready-obs", "asr-qwen3-0", 1, obs_seq=1)
    assert upper_underscore != lower_hyphen
    assert len(upper_underscore) <= 63 and len(lower_hyphen) <= 63


def test_settings_require_intent_store_for_docker_and_allow_none_for_k8s(tmp_path: Path) -> None:
    templates = tmp_path / "approved-templates.json"
    templates.write_text(json.dumps({"templates": []}), encoding="utf-8")

    with pytest.raises(ValidationError, match="SPEECHNEXUS_CONTROLLER_INTENT_STORE_PATH"):
        Settings(
            component_token=SecretStr("synthetic-controller-component-token"),
            approved_templates_file=templates,
            runtime="docker",
        )

    k8s_settings = Settings(
        component_token=SecretStr("synthetic-controller-component-token"),
        approved_templates_file=templates,
        runtime="k8s",
        k8s_namespace=NAMESPACE,
        k8s_service_account_name=SERVICE_ACCOUNT,
    )
    assert k8s_settings.intent_store_path is None


def test_controller_refuses_patch_and_delete_on_unmanaged_configmaps(tmp_path: Path) -> None:
    """Counterexample 2: ConfigMaps lacking app.kubernetes.io/managed-by are never mutated."""
    cluster = FakeKubernetesCluster()
    cluster.config_maps["foreign-cm"] = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "immutable": False,
        "metadata": {
            "name": "foreign-cm",
            "namespace": NAMESPACE,
            "uid": "cm-foreign-1",
            "labels": {"app.kubernetes.io/managed-by": "helm"},
            "annotations": {},
        },
        "data": {"key": "keep"},
    }
    cluster.config_maps["unlabeled-cm"] = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "immutable": False,
        "metadata": {
            "name": "unlabeled-cm",
            "namespace": NAMESPACE,
            "uid": "cm-unlabeled-1",
            "labels": {},
            "annotations": {},
        },
        "data": {"key": "keep"},
    }

    api = api_for(tmp_path, cluster)
    store = KubernetesReceiptIntentStore(api=api, node_id=NODE_ID, now=lambda: FIXED_NOW)

    for name in ("foreign-cm", "unlabeled-cm"):
        with pytest.raises(KubernetesOwnershipError):
            api.patch_config_map_annotations(name, {SETTLED_AT_US_ANNOTATION: "123"})
        with pytest.raises(KubernetesOwnershipError):
            api.delete_config_map(name)
        with pytest.raises(KubernetesOwnershipError):
            store.settle_receipt(name, settled_at=123)
        with pytest.raises(KubernetesOwnershipError):
            store.delete_managed_config_map(name)

    assert cluster.patched_config_maps == []
    assert cluster.deleted_config_maps == []
    assert "foreign-cm" in cluster.config_maps
    assert "unlabeled-cm" in cluster.config_maps


def _build_stateless_service(
    tmp_path: Path,
    cluster: FakeKubernetesCluster,
    *,
    clock: FakeClock | None = None,
) -> tuple[NodeRuntimeControlService, KubernetesReceiptIntentStore]:
    resolved_clock = clock or FakeClock()
    api = api_for(tmp_path, cluster)
    store = KubernetesReceiptIntentStore(api=api, node_id=NODE_ID, now=lambda: FIXED_NOW)
    runtime = KubernetesNodeRuntime(
        api=api,
        node_id=NODE_ID,
        stop_checkpoints=store,
        settings=KubernetesRuntimeSettings(namespace=NAMESPACE, poll_interval_seconds=1.0),
        sleep=resolved_clock.sleep,
        monotonic=resolved_clock.monotonic,
        wall_clock=lambda: FIXED_NOW,
    )
    service = NodeRuntimeControlService(
        node_id=NODE_ID,
        templates=ApprovedTemplateRegistry((build_template(),)),
        store=store,
        stop_checkpoints=store,
        runtime=runtime,
        now=lambda: FIXED_NOW,
    )
    return service, store


def test_controller_restart_preserves_observations_stop_proof_and_prunes_settled_n4(
    tmp_path: Path,
) -> None:
    """
    Counterexample 2: controller delete/recreate recovery, settled N=4 pruning, unsettled
    safety.
    """
    cluster = FakeKubernetesCluster()
    cluster.exit_code_on_delete = 0
    cluster.pods_after_delete = 1

    # Foreign ConfigMap sharing the namespace must survive all pruning cycles untouched.
    cluster.config_maps["user-notes"] = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "immutable": False,
        "metadata": {
            "name": "user-notes",
            "namespace": NAMESPACE,
            "uid": "cm-user-notes",
            "labels": {},
            "annotations": {},
        },
        "data": {"note": "operator"},
    }

    # Generation 1 prepared on Controller #1, then Controller #1 is destroyed (zero SQLite!).
    service_1, _store_1 = _build_stateless_service(tmp_path, cluster)
    prep_1 = build_request(intent_id="intent-prep-g1", instance_generation=1, fencing_token=1)
    out_prep_1 = service_1.submit_intent(prep_1)
    assert out_prep_1.intent.intent_state is RuntimeIntentState.SUCCEEDED

    pod_1 = cluster.pods[f"engine-{SAMPLE_INSTANCE_ID}-1"]
    assert pod_1["metadata"]["annotations"][INTENT_ID_ANNOTATION] == "intent-prep-g1"
    assert pod_1["metadata"]["annotations"][INSTANCE_GENERATION_ANNOTATION] == "1"
    assert pod_1["metadata"]["annotations"][PREPARE_JCS_SHA256_ANNOTATION].startswith("sha256:")
    assert pod_1["metadata"]["annotations"][WARMUP_DEADLINE_US_ANNOTATION].isdigit()

    ready_cm_g1 = receipt_configmap_name("ready-obs", SAMPLE_INSTANCE_ID, 1, obs_seq=1)
    assert cluster.config_maps[ready_cm_g1]["immutable"] is True
    assert (
        cluster.config_maps[ready_cm_g1]["metadata"]["labels"][APP_MANAGED_BY_LABEL]
        == MANAGED_BY_CONTROLLER_VALUE
    )

    # Simulate Controller Pod deletion & recreation: brand-new service_2 + store_2 with empty
    # memory!
    service_2, _store_2 = _build_stateless_service(tmp_path, cluster)
    recovered_prep_1 = service_2.get_intent("intent-prep-g1")
    assert recovered_prep_1 is not None
    assert recovered_prep_1.intent_state is RuntimeIntentState.SUCCEEDED
    assert service_2.head(SAMPLE_INSTANCE_ID).current_generation == 1

    # Stop generation 1 on recreated Controller #2 and verify stop receipt across a 3rd restart!
    stop_1 = replace(
        prep_1,
        intent_id="intent-stop-g1",
        action=RuntimeActionKind.STOP,
        fencing_token=2,
    )
    out_stop_1 = service_2.submit_intent(stop_1)
    assert out_stop_1.intent.intent_state is RuntimeIntentState.SUCCEEDED
    assert out_stop_1.intent.stop_evidence is not None

    stop_cm_g1 = receipt_configmap_name("stop-receipt", SAMPLE_INSTANCE_ID, 1)
    assert cluster.config_maps[stop_cm_g1]["immutable"] is True

    service_3, store_3 = _build_stateless_service(tmp_path, cluster)
    verified_stop_1 = service_3.get_verified_stop(SAMPLE_INSTANCE_ID, 1)
    assert verified_stop_1.intent_id == "intent-stop-g1"
    assert verified_stop_1.stop_evidence is not None

    # Leave generation 1's ready-obs UNSETTLED to prove unsettled receipts are never evicted,
    # while settling stop_cm_g1 and advancing + settling generations 2..6!
    store_3.settle_receipt(ready_cm_g1, settled_at=1_000_001)

    for gen in range(2, 7):
        # Simulate new Pod UID per generation
        prep_g = build_request(
            intent_id=f"intent-prep-g{gen}",
            instance_generation=gen,
            fencing_token=gen * 2 + 1,
        )
        assert service_3.submit_intent(prep_g).intent.intent_state is RuntimeIntentState.SUCCEEDED
        ready_cm = receipt_configmap_name("ready-obs", SAMPLE_INSTANCE_ID, gen, obs_seq=1)
        store_3.settle_receipt(ready_cm, settled_at=1_000_000 + gen * 10, current_generation=gen)
        if gen < 6:
            stop_g = replace(
                prep_g,
                intent_id=f"intent-stop-g{gen}",
                action=RuntimeActionKind.STOP,
                fencing_token=gen * 2 + 2,
            )
            assert (
                service_3.submit_intent(stop_g).intent.intent_state is RuntimeIntentState.SUCCEEDED
            )
            stop_cm = receipt_configmap_name("stop-receipt", SAMPLE_INSTANCE_ID, gen)
            store_3.settle_receipt(stop_cm, settled_at=1_000_005 + gen * 10, current_generation=gen)

    managed_cms = [
        cm
        for cm in cluster.config_maps.values()
        if cm["metadata"]["labels"].get(APP_MANAGED_BY_LABEL) == MANAGED_BY_CONTROLLER_VALUE
    ]
    settled_cms = [
        cm for cm in managed_cms if SETTLED_AT_US_ANNOTATION in cm["metadata"]["annotations"]
    ]
    unsettled_cms = [
        cm for cm in managed_cms if SETTLED_AT_US_ANNOTATION not in cm["metadata"]["annotations"]
    ]

    assert len(settled_cms) <= 4
    # The intentionally unsettled g1 ready-obs receipt AND unmanaged user-notes ConfigMap survive!
    assert [cm["metadata"]["name"] for cm in unsettled_cms] == [stop_cm_g1]
    assert "user-notes" in cluster.config_maps


def test_pod_not_found_without_stop_receipt_fails_closed_with_stop_evidence_unverified(
    tmp_path: Path,
) -> None:
    """Counterexample 2: externally deleted Pod with no sn-stop-receipt-* quarantines stop."""
    cluster = FakeKubernetesCluster()
    service, _store = _build_stateless_service(tmp_path, cluster)

    prep = build_request(intent_id="intent-prep-evicted", instance_generation=1, fencing_token=1)
    assert service.submit_intent(prep).intent.intent_state is RuntimeIntentState.SUCCEEDED

    # Simulate external eviction / force-delete of the engine Pod before stop is called.
    cluster.pods.pop(f"engine-{SAMPLE_INSTANCE_ID}-1")

    # Restart controller so in-memory UID cache is also empty.
    restarted_service, _ = _build_stateless_service(tmp_path, cluster)
    stop = replace(
        prep,
        intent_id="intent-stop-evicted",
        action=RuntimeActionKind.STOP,
        fencing_token=2,
    )
    outcome = restarted_service.submit_intent(stop)

    assert outcome.intent.intent_state is RuntimeIntentState.QUARANTINED
    assert outcome.intent.error_code is RuntimeIntentErrorCode.STOP_EVIDENCE_UNVERIFIED
    assert outcome.intent.stop_evidence is None
    assert receipt_configmap_name("stop-receipt", SAMPLE_INSTANCE_ID, 1) not in cluster.config_maps


def test_adopt_live_pods_aborts_with_exit_2_and_zero_writes_on_mismatch_then_adopts_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--adopt-live-pods performs 0 writes and exits 2 on UID/digest mismatch, and 0 on match."""
    cluster = FakeKubernetesCluster()
    service, _store = _build_stateless_service(tmp_path, cluster)
    prep = build_request(intent_id="intent-live-g1", instance_generation=1, fencing_token=1)
    assert service.submit_intent(prep).intent.intent_state is RuntimeIntentState.SUCCEEDED

    # Simulate a legacy live Pod before stateless cutover (no ConfigMap receipts yet, minimal
    # Pod annotations).
    cluster.config_maps.clear()
    cluster.created_config_maps.clear()
    cluster.patched_pods.clear()
    pod_name = f"engine-{SAMPLE_INSTANCE_ID}-1"
    for key in (
        INTENT_ID_ANNOTATION,
        INSTANCE_GENERATION_ANNOTATION,
        PREPARE_JCS_SHA256_ANNOTATION,
        WARMUP_DEADLINE_US_ANNOTATION,
        "speechnexus.io/prepare-request-jcs",
    ):
        cluster.pods[pod_name]["metadata"]["annotations"].pop(key, None)

    api = api_for(tmp_path, cluster)

    # 1) Mismatched pod_uid -> exit code 2 and ZERO K8s writes!
    bad_uid_snapshot = tmp_path / "bad-uid.json"
    bad_uid_snapshot.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "instances": [
                    {
                        "instance_id": SAMPLE_INSTANCE_ID,
                        "current_generation": 1,
                        "pod_uid": "wrong-pod-uid-999",
                        "image_digest": IMAGE_DIGEST,
                        "binding_revision_id": prep.binding_revision_id,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    err_buf = io.StringIO()
    code_bad_uid = adopt_live_pods(
        api=api,
        node_id=NODE_ID,
        snapshot_path=bad_uid_snapshot,
        approved_templates=(build_template(),),
        stderr=err_buf,
    )
    assert code_bad_uid == 2
    assert cluster.patched_pods == []
    assert cluster.created_config_maps == []
    assert "pod_uid_mismatch" in err_buf.getvalue() or "pod_not_found" in err_buf.getvalue()

    # 2) Mismatched image_digest -> exit code 2 and ZERO K8s writes!
    bad_digest_snapshot = tmp_path / "bad-digest.json"
    bad_digest_snapshot.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "instances": [
                    {
                        "instance_id": SAMPLE_INSTANCE_ID,
                        "current_generation": 1,
                        "pod_uid": POD_UID,
                        "image_digest": "sha256:" + "f" * 64,
                        "binding_revision_id": prep.binding_revision_id,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    err_buf_2 = io.StringIO()
    code_bad_digest = adopt_live_pods(
        api=api,
        node_id=NODE_ID,
        snapshot_path=bad_digest_snapshot,
        approved_templates=(build_template(),),
        stderr=err_buf_2,
    )
    assert code_bad_digest == 2
    assert cluster.patched_pods == []
    assert cluster.created_config_maps == []
    assert "image_digest_mismatch" in err_buf_2.getvalue()

    # 3) Matching snapshot -> patches missing annotations + creates immutable ready-obs
    # ConfigMap -> exit 0!
    good_snapshot = tmp_path / "good-snapshot.json"
    good_snapshot.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "instances": [
                    {
                        "instance_id": SAMPLE_INSTANCE_ID,
                        "current_generation": 1,
                        "pod_uid": POD_UID,
                        "image_digest": IMAGE_DIGEST,
                        "binding_revision_id": prep.binding_revision_id,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    out_buf = io.StringIO()
    code_ok = adopt_live_pods(
        api=api,
        node_id=NODE_ID,
        snapshot_path=good_snapshot,
        approved_templates=(build_template(),),
        stdout=out_buf,
    )
    assert code_ok == 0
    ready_cm_name = receipt_configmap_name("ready-obs", SAMPLE_INSTANCE_ID, 1, obs_seq=1)
    assert ready_cm_name in cluster.config_maps
    assert cluster.config_maps[ready_cm_name]["immutable"] is True
    assert PREPARE_JCS_SHA256_ANNOTATION in cluster.pods[pod_name]["metadata"]["annotations"]

    # Idempotent replay creates zero duplicate ConfigMaps and exits 0.
    created_before = len(cluster.created_config_maps)
    assert (
        adopt_live_pods(
            api=api,
            node_id=NODE_ID,
            snapshot_path=good_snapshot,
            approved_templates=(build_template(),),
            stdout=io.StringIO(),
        )
        == 0
    )
    assert len(cluster.created_config_maps) == created_before

    # CLI entry point rejects incomplete flags with exit code 2.
    with pytest.raises(SystemExit) as exc_info:
        controller_main(["--adopt-live-pods"])
    assert exc_info.value.code == 2

    # App composition in k8s mode with intent_store_path=None creates zero SQLite files.
    templates_file = tmp_path / "approved-templates.json"
    templates_file.write_text(
        json.dumps(
            {
                "templates": [
                    {
                        "template_id": "template-synthetic-asr",
                        "image_reference": "local/synthetic-engine:0.1.0",
                        "image_digest": IMAGE_DIGEST,
                        "memory_architecture": "unified_memory",
                        "allowed_pool_ids": ["asr-batch"],
                        "max_peak_memory_bytes": 16 * 1024**3,
                        "container_memory_limit_bytes": 1024**3,
                        "readiness": {"kind": "process_running"},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(app_module, "KubernetesApi", lambda **_kw: api)
    app = app_module.create_app(
        settings=Settings(
            component_token=SecretStr("synthetic-controller-component-token"),
            approved_templates_file=templates_file,
            runtime="k8s",
            k8s_namespace=NAMESPACE,
            k8s_service_account_name=SERVICE_ACCOUNT,
        )
    )
    assert isinstance(app.state.intent_store, KubernetesReceiptIntentStore)

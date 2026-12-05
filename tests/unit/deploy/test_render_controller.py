"""Render the actual controller Kubernetes manifests for two distinct hosts."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
RENDERER = ROOT / "deploy/cluster/compute/render-controller.py"
CONTROLLER_IMAGE = "registry.invalid/speechnexus/controller:test"
PROXY_IMAGE = "registry.invalid/speechnexus/proxy:test"
HTTPS_LABEL = "speechnexus.io/runtime-delivery-https"


def _compute_values(directory: Path, node_id: str) -> Path:
    path = directory / "compute.env"
    path.write_text(
        f"COMPUTE_NODE_ID={node_id}\n"
        f"CONTROLLER_IMAGE={CONTROLLER_IMAGE}\n"
        "SPEECHNEXUS_CONTROLLER_ENGINE_GPU_MEMORY_UTILIZATION=0.42\n",
        encoding="utf-8",
    )
    return path


def _render(
    directory: Path, node_id: str, node_name: str, *options: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(RENDERER),
            "--node-id",
            node_id,
            "--node-name",
            node_name,
            *options,
        ],
        env={
            "PATH": os.environ.get("PATH", os.defpath),
            "KUBECONFIG": str(directory / "unused-kubeconfig"),
        },
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )


def _documents(result: subprocess.CompletedProcess[str]) -> dict[str, dict[str, Any]]:
    assert result.returncode == 0, result.stderr
    documents = list(yaml.safe_load_all(result.stdout))
    assert all(document["metadata"]["namespace"] == "speechnexus" for document in documents)
    by_kind = {document["kind"]: document for document in documents}
    assert len(by_kind) == len(documents)
    return by_kind


@pytest.mark.parametrize(
    ("node_id", "node_name", "suffix"),
    [
        ("node-megacube-1", "gpu-primary.example", ""),
        ("node-secondary", "gpu-secondary.example", "-node-secondary"),
    ],
)
@pytest.mark.parametrize(
    "mode",
    [
        "controller",
        pytest.param(
            "https",
            marks=pytest.mark.skipif(
                shutil.which("kubectl") is None, reason="requires offline Kustomize renderer"
            ),
        ),
    ],
)
def test_controller_manifests_are_scoped_to_the_selected_host(
    tmp_path: Path, node_id: str, node_name: str, suffix: str, mode: str
) -> None:
    # The Service can reserve its address before the host's TLS Secret exists.
    service_only = _documents(_render(tmp_path, node_id, node_name, "--mode", "service"))
    assert set(service_only) == {"Service"}
    service = service_only["Service"]
    assert service["metadata"]["name"] == f"runtime-delivery-controller{suffix}"
    app_labels = {"app": f"speechnexus-node-controller{suffix}"}
    assert service["spec"]["selector"] == {**app_labels, HTTPS_LABEL: "true"}

    deploy_options = ["--mode", mode, "--compute-values", str(_compute_values(tmp_path, node_id))]
    if mode == "https":
        deploy_options += ["--proxy-image", PROXY_IMAGE]
    documents = _documents(_render(tmp_path, node_id, node_name, *deploy_options))
    deployment = documents["Deployment"]
    assert deployment["metadata"]["name"] == f"node-controller{suffix}"
    assert deployment["spec"]["selector"]["matchLabels"] == app_labels
    pod = deployment["spec"]["template"]
    labels = pod["metadata"]["labels"]
    assert labels["app"] == app_labels["app"]
    spec = pod["spec"]
    affinity = spec["affinity"]["nodeAffinity"]
    assert affinity["requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"] == [
        {"matchFields": [{"key": "metadata.name", "operator": "In", "values": [node_name]}]}
    ]

    containers = {container["name"]: container for container in spec["containers"]}
    assert containers["controller"]["image"] == CONTROLLER_IMAGE
    env = {item["name"]: item for item in containers["controller"]["env"]}
    assert env["SPEECHNEXUS_CONTROLLER_NODE_ID"]["value"] == node_id
    assert env["SPEECHNEXUS_CONTROLLER_KUBERNETES_NODE_NAME"]["valueFrom"]["fieldRef"] == {
        "fieldPath": "spec.nodeName"
    }
    assert env["SPEECHNEXUS_CONTROLLER_ENGINE_GPU_MEMORY_UTILIZATION"]["value"] == "0.42"
    for env_key, secret in (
        ("SPEECHNEXUS_CONTROLLER_COMPONENT_TOKEN", "controller-component-token"),
        ("SPEECHNEXUS_CONTROLLER_ENGINE_AUTH_ROOT_KEY", "controller-engine-auth-root"),
    ):
        assert env[env_key]["valueFrom"]["secretKeyRef"]["name"] == f"{secret}{suffix}"

    claim_name = f"controller-state{suffix}"
    assert documents["PersistentVolumeClaim"]["metadata"]["name"] == claim_name
    volumes = {volume["name"]: volume for volume in spec["volumes"]}
    assert volumes["controller-state"]["persistentVolumeClaim"]["claimName"] == claim_name
    assert volumes["approved-templates"]["configMap"]["name"] == (
        f"controller-approved-templates{suffix}"
    )
    if mode == "https":
        assert documents["Service"] == service
        assert labels[HTTPS_LABEL] == "true"
        assert containers["runtime-delivery-tls"]["image"] == PROXY_IMAGE
        assert volumes["controller-runtime-delivery-tls"]["secret"]["secretName"] == (
            f"controller-runtime-delivery-tls{suffix}"
        )
    else:
        assert set(documents) == {"Deployment", "PersistentVolumeClaim"}
        assert HTTPS_LABEL not in labels


@pytest.mark.parametrize("mode", ["controller", "https"])
def test_controller_refuses_compute_values_for_another_host(tmp_path: Path, mode: str) -> None:
    values = _compute_values(tmp_path, "node-megacube-1")
    result = _render(
        tmp_path,
        "node-secondary",
        "gpu-secondary.example",
        "--mode",
        mode,
        "--compute-values",
        str(values),
        "--proxy-image",
        PROXY_IMAGE,
    )
    assert result.returncode == 2
    assert "COMPUTE_NODE_ID" in result.stderr
    assert result.stdout == ""

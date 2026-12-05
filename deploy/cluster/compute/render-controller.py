#!/usr/bin/env python3
"""Render a controller and its private HTTPS Service for one declared Kubernetes node."""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
from pathlib import Path
from string import Template
from tempfile import TemporaryDirectory

from controller_nodes import kubernetes_node_name, resource_suffix

_COMPUTE = Path(__file__).resolve().parent
_DEPLOYMENT = Path("controller-deployment.yaml")
_SERVICE = Path("controller-https/service.yaml")
_HTTPS_PATCH = Path("controller-https/deployment-patch.yaml")
_GPU_VALUES = (
    "CONTROLLER_ENGINE_GPU_MEMORY_MIB",
    "CONTROLLER_ENGINE_GPU_TOTAL_MIB",
    "CONTROLLER_ENGINE_GPU_MEMORY_UTILIZATION",
)
_COMPUTE_VALUES = {
    "COMPUTE_NODE_ID": "COMPUTE_NODE_ID",
    "CONTROLLER_IMAGE": "CONTROLLER_IMAGE",
    **{f"SPEECHNEXUS_{key}": key for key in _GPU_VALUES},
}


def _image(value: str, key: str) -> str:
    _, separator, version = value.rsplit("/", 1)[-1].rpartition(":")
    if (
        re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/:@-]*", value) is None
        or not separator
        or not version
    ):
        raise ValueError(f"{key} must name a versioned image")
    return value


def _compute_values(path: Path, node_id: str) -> dict[str, str]:
    values: dict[str, str] = {}
    with path.open(encoding="utf-8") as source:
        for line in source:
            key, delimiter, value = line.partition("=")
            if delimiter and key.strip() in _COMPUTE_VALUES:
                values[_COMPUTE_VALUES[key.strip()]] = value.strip()
    if values.pop("COMPUTE_NODE_ID", "") != node_id:
        raise ValueError("COMPUTE_NODE_ID in --compute-values must match --node-id")
    values["CONTROLLER_IMAGE"] = _image(values.get("CONTROLLER_IMAGE", ""), "CONTROLLER_IMAGE")
    for key in _GPU_VALUES:
        value = values.setdefault(key, "")
        if (
            value
            and re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", value)
            is None
        ):
            raise ValueError(f"SPEECHNEXUS_{key} must be a numeric value or empty")
    return values


def _manifest(path: Path, values: dict[str, str]) -> str:
    return Template((_COMPUTE / path).read_text(encoding="utf-8")).substitute(values)


def _https_manifests(values: dict[str, str]) -> str:
    # Substitute into the YAML inputs before Kustomize normalizes quoted strings.
    # Proxy scripts and their runtime shell variables are copied as-is.
    with TemporaryDirectory(prefix="speechnexus-controller-") as temporary:
        bundle = Path(temporary)
        (bundle / "controller-https").mkdir()
        for path in (_DEPLOYMENT, _SERVICE, _HTTPS_PATCH):
            (bundle / path).write_text(_manifest(path, values), encoding="utf-8")
        for name in (
            "kustomization.yaml",
            "controller-https/nginx.conf.template",
            "controller-https/start.sh",
        ):
            shutil.copyfile(_COMPUTE / name, bundle / name)
        return subprocess.run(
            ["kubectl", "kustomize", str(bundle)], check=True, capture_output=True, text=True
        ).stdout


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--node-id", required=True, help="SpeechNexus host_node_id")
    parser.add_argument("--node-name", required=True, help="Kubernetes Node metadata.name")
    parser.add_argument("--compute-values", type=Path, help="rendered compute.env for this host")
    parser.add_argument("--mode", choices=("controller", "https", "service"), default="controller")
    parser.add_argument("--proxy-image", default="", help="versioned HTTPS sidecar image")
    args = parser.parse_args()

    try:
        values = {
            "CONTROLLER_NODE_ID": args.node_id,
            "CONTROLLER_NODE_NAME": kubernetes_node_name(args.node_name),
            "CONTROLLER_RESOURCE_SUFFIX": resource_suffix(args.node_id),
        }
        if args.mode == "service":
            output = _manifest(_SERVICE, values)
        else:
            if args.compute_values is None:
                parser.error("--compute-values is required for a controller workload")
            values.update(_compute_values(args.compute_values, args.node_id))
            if args.mode == "https":
                values["CONTROLLER_RUNTIME_DELIVERY_PROXY_IMAGE"] = _image(
                    args.proxy_image, "--proxy-image"
                )
                output = _https_manifests(values)
            else:
                output = _manifest(_DEPLOYMENT, values)
    except (OSError, subprocess.CalledProcessError) as error:
        parser.error(f"controller manifest rendering failed: {error}")
    except (ValueError, KeyError) as error:
        parser.error(str(error))
    print(output, end="")


if __name__ == "__main__":
    main()

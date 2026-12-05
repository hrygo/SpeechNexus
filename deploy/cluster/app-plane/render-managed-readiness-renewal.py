#!/usr/bin/env python3
"""Render an opt-in CronJob for one declared managed realtime instance."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

CLUSTER = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CLUSTER))
from file_tts import read_versions, service_pair  # noqa: E402
from realtime import deployment_id  # noqa: E402

CA_DIRECTORY = "/etc/speechnexus/readiness-ca"
SECRET_KEYS = {
    "SPEECHNEXUS_MANAGED_RENEWAL_DATABASE_URL": "database-url",
    "SPEECHNEXUS_MANAGED_PREPARE_CONTROLLER_TOKEN": "controller-token",
    "SPEECHNEXUS_MANAGED_RENEWAL_GATEWAY_TOKEN": "gateway-token",
}


def private_endpoint(value: str) -> tuple[str, int]:
    try:
        return service_pair({"endpoint": value}, "endpoint")
    except ValueError:
        raise argparse.ArgumentTypeError("must be a private Service IP:port") from None


def render(options: argparse.Namespace, image: str) -> dict[str, Any]:
    controller_address, controller_port = options.controller_endpoint
    gateway_address, gateway_port = options.gateway_endpoint
    gateway_host = f"[{gateway_address}]" if ":" in gateway_address else gateway_address
    args = [
        "--database-schema",
        options.database_schema,
        "--target-node-id",
        options.target_node_id,
        "--current-instance-id",
        options.instance_id,
        "--pool-id",
        options.pool_id,
        "--controller-address",
        controller_address,
        "--controller-port",
        str(controller_port),
        "--gateway-url",
        f"https://{gateway_host}:{gateway_port}",
    ]
    container: dict[str, Any] = {
        "name": "renew",
        "image": image,
        "imagePullPolicy": "IfNotPresent",
        "command": ["speechnexus-renew-managed-readiness"],
        "args": args,
        "env": [
            {
                "name": variable,
                "valueFrom": {"secretKeyRef": {"name": options.credentials_secret, "key": key}},
            }
            for variable, key in SECRET_KEYS.items()
        ],
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        },
        "resources": {
            "requests": {"cpu": "20m", "memory": "64Mi"},
            "limits": {"cpu": "500m", "memory": "256Mi"},
        },
    }
    pod: dict[str, Any] = {
        "automountServiceAccountToken": False,
        "restartPolicy": "Never",
        "securityContext": {
            "runAsNonRoot": True,
            "runAsUser": 10001,
            "runAsGroup": 10001,
            "seccompProfile": {"type": "RuntimeDefault"},
        },
        "containers": [container],
    }
    if options.ca_config_map is not None:
        files = {"controller-ca.crt": "--controller-ca-file", "gateway-ca.crt": "--gateway-ca-file"}
        for filename, flag in files.items():
            args.extend((flag, f"{CA_DIRECTORY}/{filename}"))
        container["volumeMounts"] = [
            {"name": "readiness-ca", "mountPath": CA_DIRECTORY, "readOnly": True}
        ]
        pod["volumes"] = [
            {
                "name": "readiness-ca",
                "configMap": {
                    "name": options.ca_config_map,
                    "items": [{"key": filename, "path": filename} for filename in files],
                },
            }
        ]
    return {
        "apiVersion": "batch/v1",
        "kind": "CronJob",
        "metadata": {"name": options.name, "namespace": "speechnexus"},
        "spec": {
            "schedule": "*/5 * * * *",
            "concurrencyPolicy": "Forbid",
            "successfulJobsHistoryLimit": 2,
            "failedJobsHistoryLimit": 3,
            "jobTemplate": {
                "spec": {
                    "activeDeadlineSeconds": 150,
                    "backoffLimit": 1,
                    "template": {"spec": pod},
                }
            },
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", required=True)
    parser.add_argument("--target-node-id", required=True)
    parser.add_argument("--instance-id", required=True)
    parser.add_argument("--pool-id", required=True, choices=("asr-realtime", "tts-realtime"))
    parser.add_argument("--database-schema", required=True)
    parser.add_argument("--controller-endpoint", required=True, type=private_endpoint)
    parser.add_argument("--gateway-endpoint", required=True, type=private_endpoint)
    parser.add_argument("--credentials-secret", required=True)
    parser.add_argument("--ca-config-map")
    parser.add_argument("--versions-file", type=Path, default=CLUSTER / "versions.env")
    options = parser.parse_args()
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,50}[a-z0-9])?", options.name):
        parser.error("--name must be a DNS label up to 52 characters")
    try:
        for value in (options.target_node_id, options.instance_id, options.database_schema):
            deployment_id(value)
        image = read_versions(options.versions_file).get("PYTHON_IMAGE", "")
    except OSError, UnicodeError, ValueError:
        parser.error("unable to read deployment identities or the versions file")
    if not re.fullmatch(r"[A-Za-z0-9._:/@-]+", image):
        parser.error("versions file must define a PYTHON_IMAGE reference")
    print(json.dumps(render(options, image), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

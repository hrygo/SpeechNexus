"""Shared opt-in facts for the realtime application and compute assembly."""

from collections.abc import Mapping
from typing import Any

WORKER = "realtime-session-cleanup"
DATABASE_KEY = "SPEECHNEXUS_REALTIME_CLEANUP_DATABASE_URL"
ROUTES_KEY = "SPEECHNEXUS_REALTIME_GATEWAY_ROUTES"
GATEWAY_CA_KEY = "SPEECHNEXUS_REALTIME_GATEWAY_CA_FILE"
GATEWAY_CA_FILE = "realtime-gateway-ca.pem"


def enabled_lanes(versions: Mapping[str, str]) -> tuple[str, ...]:
    lanes = []
    for lane in ("asr", "tts"):
        key = f"REALTIME_{lane.upper()}_ENABLED"
        value = versions.get(key, "false")
        if value not in ("true", "false"):
            raise ValueError(f"{key} must be true or false")
        if value == "true":
            lanes.append(lane)
    return tuple(lanes)


def deployment_id(value: str) -> str:
    # Kubelet expands $(VAR); the backend separately validates its own identifier grammar.
    if not value or any(char.isspace() for char in value) or "$(" in value:
        raise ValueError("SPEECHNEXUS_REALTIME_DEPLOYMENT_ID must be a literal identity")
    return value


def cleanup_manifest(
    identity: str,
    credential: str,
    image: str,
    *,
    routes: bool = False,
    gateway_ca_secret: str | None = None,
) -> dict[str, Any]:
    labels = {"app": WORKER}
    keys = (DATABASE_KEY, ROUTES_KEY) if routes else (DATABASE_KEY,)
    env: list[dict[str, Any]] = [
        {"name": key, "valueFrom": {"secretKeyRef": {"name": credential, "key": key}}}
        for key in keys
    ]
    container: dict[str, Any] = {
        "name": WORKER,
        "image": image,
        "imagePullPolicy": "IfNotPresent",
        "command": ["speechnexus-lease-reconciler"],
        "args": ["--realtime-deployment-id", identity, "--watch"],
        "env": env,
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
        "terminationGracePeriodSeconds": 30,
        "securityContext": {
            "runAsNonRoot": True,
            "runAsUser": 10001,
            "runAsGroup": 10001,
            "seccompProfile": {"type": "RuntimeDefault"},
        },
        "containers": [container],
    }
    if gateway_ca_secret is not None:
        volume = "realtime-gateway-ca"
        mount = "/run/speechnexus-realtime-ca"
        env.append({"name": GATEWAY_CA_KEY, "value": f"{mount}/{GATEWAY_CA_FILE}"})
        container["volumeMounts"] = [{"name": volume, "mountPath": mount, "readOnly": True}]
        pod["volumes"] = [
            {
                "name": volume,
                "secret": {
                    "secretName": gateway_ca_secret,
                    "defaultMode": 0o444,
                    "items": [{"key": GATEWAY_CA_FILE, "path": GATEWAY_CA_FILE}],
                },
            }
        ]
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": WORKER, "namespace": "speechnexus"},
        "spec": {
            "replicas": 1,
            "strategy": {"type": "Recreate"},
            "selector": {"matchLabels": labels},
            "template": {
                "metadata": {"labels": labels},
                "spec": pod,
            },
        },
    }

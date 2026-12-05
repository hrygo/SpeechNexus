"""Read the original engine's effective Linux limits on the K3s host."""

from __future__ import annotations

import argparse
import json
import subprocess
import time
from datetime import UTC, datetime
from typing import Any


class BudgetObservationError(ValueError):
    """The controller or the live kernel reports a conflicting fact."""


_ORIGINAL = """import json, sqlite3, sys
from speechnexus_node_controller.domain.payloads import intent_response_payload, parse_intent_record
from speechnexus_node_controller.interfaces.http.schemas import (
    RuntimeQualificationObservationResponse,
)
connection = sqlite3.connect(
    'file:/var/lib/speechnexus/controller/intents.sqlite3?mode=ro', uri=True)
row = connection.execute(
    'SELECT record FROM runtime_instance_intents WHERE intent_id = ?', (sys.argv[1],)
).fetchone()
if row is None:
    raise ValueError('Original prepare is absent')
record = parse_intent_record(json.loads(row[0]))
original = record.native_runtime_identity
if original is None or record.intent_state.value != 'succeeded':
    raise ValueError('The original prepare has no native identity')
# Use the HTTP qualification response's serialization for the persisted ledger anchor.
response = RuntimeQualificationObservationResponse.model_validate(
    intent_response_payload(record, include_native=True)
)
print(json.dumps({
    'observation': response.model_dump(
        mode='json', exclude_unset=True, exclude={'idempotent_replay'}),
    'pod_uid': original.sandbox_id,
    'container_id': original.container_id,
    'started_at': original.started_at,
}))
"""


def _instance(pod: dict[str, Any], original: dict[str, Any]) -> dict[str, Any]:
    meta, status = pod["metadata"], pod["status"]
    observation = original["observation"]
    annotations = meta["annotations"]
    (engine,) = [entry for entry in status["containerStatuses"] if entry["name"] == "engine"]
    if (
        status["phase"] != "Running"
        or not engine["ready"]
        or meta.get("deletionTimestamp") is not None
        or observation["action"] != "prepare"
        or annotations["speechnexus.io/instance-id"] != observation["instance_id"]
        or annotations["speechnexus.io/config-digest"] != observation["config_digest"]
        or annotations["speechnexus.io/fencing-token"] != str(observation["fencing_token"])
        or annotations["speechnexus.io/template-id"] != observation["approved_template_id"]
    ):
        raise BudgetObservationError("The live Pod does not match the original prepare")
    startup = engine["state"]["running"]["startedAt"]
    identity = {
        "pod_uid": meta["uid"],
        "container_id": engine["containerID"],
        "started_at": startup,
    }
    if identity != {name: original[name] for name in identity}:
        raise BudgetObservationError("The original Pod or container has changed")
    return identity


def _cgroup_limits(raw: str) -> tuple[int, int]:
    memory, cpu = raw.splitlines()
    if memory == "max" or cpu.startswith("max "):
        raise BudgetObservationError("Original runtime has an unlimited cgroup resource")
    quota, period = map(int, cpu.split())
    memory_bytes = int(memory)
    if quota <= 0 or period <= 0 or memory_bytes <= 0:
        raise BudgetObservationError("Both hard cgroup limits must be positive")
    return memory_bytes, (quota * 1000 + period - 1) // period


def _kube(namespace: str, *args: str, script: str | None = None) -> str:
    return subprocess.run(
        ["k3s", "kubectl", "--request-timeout=6s", "-n", namespace, *args],
        input=script,
        text=True,
        capture_output=True,
        check=True,
        timeout=10,
    ).stdout


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--pod", required=True)
    parser.add_argument("--prepare-intent-id", required=True)
    args = parser.parse_args()
    try:
        original = json.loads(
            _kube(
                args.namespace,
                "exec",
                "-i",
                "deploy/node-controller",
                "-c",
                "controller",
                "--",
                "python",
                "-",
                args.prepare_intent_id,
                script=_ORIGINAL,
            )
        )
        before = _instance(
            json.loads(_kube(args.namespace, "get", "pod", args.pod, "-o", "json")), original
        )
        raw = _kube(
            args.namespace,
            "exec",
            args.pod,
            "-c",
            "engine",
            "--",
            "cat",
            "/sys/fs/cgroup/memory.max",
            "/sys/fs/cgroup/cpu.max",
        )
        at_us = time.time_ns() // 1000
        memory_bytes, cpu_millicores = _cgroup_limits(raw)
        after = _instance(
            json.loads(_kube(args.namespace, "get", "pod", args.pod, "-o", "json")), original
        )
        started_at = datetime.fromisoformat(after.pop("started_at")).astimezone(UTC)
        elapsed = started_at - datetime(1970, 1, 1, tzinfo=UTC)
        after["started_at_us"] = (
            elapsed.days * 86400 + elapsed.seconds
        ) * 1_000_000 + elapsed.microseconds
        before.pop("started_at")
        before["started_at_us"] = after["started_at_us"]
        print(
            json.dumps(
                {
                    "original_observation": original["observation"],
                    "expected": before,
                    "observed": after,
                    "memory_max_bytes": memory_bytes,
                    "cpu_max_millicores": cpu_millicores,
                    "verified_at_us": at_us,
                }
            )
        )
    except (KeyError, OSError, TypeError, ValueError, subprocess.SubprocessError) as error:
        message = (
            str(error)
            if isinstance(error, BudgetObservationError)
            else "Original runtime and finite cgroup limits could not be verified"
        )
        parser.exit(2, message + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

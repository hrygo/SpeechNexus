"""The endpoint-generation drift is alarmed by a scheduled unit, not by a convention.

``render-endpoint.py --check`` answers the question, but an answer nobody asks is
not a guard: #1280 measured two outages where the file said generation 1 while the
ledger said 11, and every submit was refused with ``invalid_execution_request``
until an operator read a puzzling receipt. This lane pins the three links that turn
the checker into an alarm:

1. the CronJob exists, runs at a fixed short interval, and invokes the checker with
   ``--check --json`` so the failure is a non-zero exit plus one parseable line;
2. it reads the *host* file the gateway's ``config-init`` stages from, at the same
   absolute path, so the JSON's ``file`` and ``repair`` are pasteable;
3. the checker it runs is the one in this repository, delivered by the ConfigMap
   ``render-config.py`` emits from that same file -- a second copy would let the
   alarm keep passing after the checker itself was fixed.

Mutations that must turn it red: dropping the ``--json`` flag, changing the
schedule, pointing the mount at a container-only path, and having
``render-config.py`` copy a different file into the ConfigMap.
"""

from __future__ import annotations

import unittest
from pathlib import Path
from typing import Any, cast

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKERS = ROOT / "deploy/cluster/app-plane/workers.yaml"
RENDER_CONFIG = ROOT / "deploy/cluster/app-plane/render-config.py"
CHECKER = ROOT / "deploy/cluster/render-endpoint.py"
HOST_FILE = "/home/huangzhonghui/speechnexus-cluster-compute/gateway-file-asr-endpoint.json"


def _cronjob() -> dict[str, Any]:
    for document in yaml.safe_load_all(WORKERS.read_text(encoding="utf-8")):
        if not isinstance(document, dict) or document.get("kind") != "CronJob":
            continue
        if document.get("metadata", {}).get("name") == "endpoint-generation-check":
            return cast(dict[str, Any], document)
    raise AssertionError("workers.yaml declares no endpoint-generation-check CronJob")


def _container() -> dict[str, Any]:
    job = _cronjob()["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    containers = cast(list[dict[str, Any]], job["containers"])
    assert len(containers) == 1, "the checker runs as one container"
    return containers[0]


class AlarmWiringTests(unittest.TestCase):
    def test_the_alarm_runs_at_a_five_minute_interval(self) -> None:
        self.assertEqual(_cronjob()["spec"]["schedule"], "*/5 * * * *")

    def test_the_alarm_invokes_the_checker_in_json_check_mode(self) -> None:
        command = _container()["command"]
        self.assertTrue(
            any("render-endpoint.py" in part for part in command),
            f"command does not name the checker: {command}",
        )
        self.assertIn("--check", command)
        self.assertIn("--json", command)

    def test_the_alarm_reads_the_host_file_at_its_own_path(self) -> None:
        self.assertIn("--file", _container()["command"])
        self.assertIn(HOST_FILE, _container()["command"])
        mounts = {mount["name"]: mount["mountPath"] for mount in _container()["volumeMounts"]}
        self.assertEqual(mounts["endpoint"], HOST_FILE)
        volumes = {volume["name"]: volume for volume in _container_volumes()}
        self.assertEqual(volumes["endpoint"]["hostPath"]["path"], HOST_FILE)

    def test_the_checker_arrives_from_the_repository_file(self) -> None:
        rendered = RENDER_CONFIG.read_text(encoding="utf-8")
        self.assertIn("endpoint-generation-check-script", rendered)
        self.assertIn(
            "f\"--from-file=render-endpoint.py={ROOT / 'deploy/cluster/render-endpoint.py'}\"",
            rendered,
        )
        volumes = {volume["name"]: volume for volume in _container_volumes()}
        self.assertEqual(
            volumes["checker"]["configMap"]["name"], "endpoint-generation-check-script"
        )
        self.assertTrue(CHECKER.is_file(), "the checker the ConfigMap copies is missing")


def _container_volumes() -> list[dict[str, Any]]:
    job = _cronjob()["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    return cast(list[dict[str, Any]], job["volumes"])


if __name__ == "__main__":
    unittest.main()

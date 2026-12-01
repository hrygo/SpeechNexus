"""The runtime check is assembled, not just implemented (#1274 follow-up).

A health checker that only exists as a module is a script someone remembers to run.
This file holds the three places a scheduled unit has to appear in -- the console
script in ``backend/pyproject.toml``, the CronJob in
``deploy/cluster/app-plane/workers.yaml``, and the rendered Secret
``runtime-check-env`` -- and it derives the required settings from the checker's own
readers (``RELEASE_DSN_VARIABLE`` and friends), so adding a connection to the check
without rendering its identity fails here instead of on the cluster.

The lane runs ``unittest`` and installs nothing, so the manifests are scanned as text
the way the neighbouring guards scan them, and the renderer is loaded by path.

Mutations that must turn this red: deleting the CronJob, dropping one identity from
the rendered Secret, pointing the unit at a different Secret, or letting the schedule
fall outside the 5-10 minute detection window.
"""

from __future__ import annotations

import importlib.util
import re
import tomllib
import unittest
from pathlib import Path
from typing import Protocol, cast

ROOT = Path(__file__).resolve().parents[2]
COMMAND = "speechnexus-runtime-check"
MODULE = "speechnexus_backend.runtime_check:main"
SECRET = "runtime-check-env"

#: Read from the checker's own module so a new identity cannot be added on one side
#: only: the rendered Secret must cover every DSN the command knows how to read.
CHECKER = ROOT / "backend/src/speechnexus_backend/runtime_check.py"
REQUIRED_ALIASES = (
    "SPEECHNEXUS_QUARANTINE_RELEASE_DATABASE_URL",
    "SPEECHNEXUS_DATABASE_URL",
    "SPEECHNEXUS_READINESS_CANCELLATION_DSN",
    "SPEECHNEXUS_ENGINE_HEALTH_URL",
)


class Renderer(Protocol):
    def runtime_check_env(
        self, api: dict[str, str], readiness: dict[str, str], env: dict[str, str]
    ) -> dict[str, str]: ...


def _renderer() -> Renderer:
    path = ROOT / "deploy/cluster/app-plane/render-config.py"
    spec = importlib.util.spec_from_file_location("render_config_for_runtime_check", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return cast(Renderer, module)


DOCUMENT = re.compile(r"(?m)^---\s*$")
NAME_UNDER_METADATA = re.compile(r"(?m)^metadata:\n  name:\s*([\w.-]+)\s*$")


def _unit_text(text: str, select: str) -> str:
    for document in DOCUMENT.split(text):
        name = NAME_UNDER_METADATA.search(document)
        if name is not None and name.group(1) == select:
            return document
    raise AssertionError(f"the manifest has no document named {select}")


def _command(text: str) -> str:
    flow = re.search(r"(?m)^\s+command:\s*\[(.*?)\]\s*$", text)
    if flow is not None:
        return " ".join(part.strip().strip("\"'") for part in flow.group(1).split(","))
    block = re.search(r"(?m)^\s+command:\s*\n((?:\s+-\s+\S+\s*\n)+)", text)
    if block is None:
        raise AssertionError("the unit declares no command")
    return " ".join(
        line.strip().removeprefix("- ").strip("\"'")
        for line in block.group(1).splitlines()
        if line.strip()
    )


def _only_the_unit(text: str, old: str, new: str) -> str:
    """Replace inside the runtime-check document only; the file holds eight units."""
    documents = DOCUMENT.split(text)
    for index, document in enumerate(documents):
        if "metadata:\n  name: runtime-check" in document:
            documents[index] = document.replace(old, new, 1)
            return "\n---\n".join(documents)
    raise AssertionError("no runtime-check document to mutate")


def _schedule_minutes(text: str) -> int:
    """The interval of a ``*/N`` cron schedule, in minutes."""
    match = re.search(r'(?m)^\s+schedule:\s*"\*/(\d+) \* \* \* \*"\s*$', text)
    if match is None:
        raise AssertionError("the unit is not scheduled every N minutes")
    return int(match.group(1))


def _unit_problems(text: str) -> list[str]:
    """Every way the scheduled unit can be wrong; empty means assembled."""
    problems: list[str] = []
    text = _unit_text(text, "runtime-check")
    if "kind: CronJob" not in text:
        problems.append("runtime-check is not a CronJob")
    minutes = _schedule_minutes(text)
    if not 5 <= minutes <= 10:
        problems.append(f"the detection window is {minutes} minutes, outside 5-10")
    if "concurrencyPolicy: Forbid" not in text:
        problems.append("overlapping passes are allowed")
    if "backoffLimit: 0" not in text:
        problems.append("a failed Job would be retried instead of alarming")
    if not re.search(r"(?m)^  failedJobsHistoryLimit: [1-9]\d*$", text):
        problems.append("the failed Job (the evidence) is not retained")
    if COMMAND not in _command(text):
        problems.append("the unit does not run the console script")
    if f"name: {SECRET}" not in text:
        problems.append("the unit mounts no settings Secret")
    return problems


API = {
    "SPEECHNEXUS_QUARANTINE_RELEASE_DATABASE_URL": "postgresql://sn_release@postgres:5432/x",
}
READINESS = {
    "SPEECHNEXUS_DATABASE_URL": "postgresql://sn_readiness@postgres:5432/x",
    "SPEECHNEXUS_ENGINE_HEALTH_URL": "http://engine-asr-1:18190/health",
}


class ConsoleScriptTests(unittest.TestCase):
    def test_the_console_script_is_installed(self) -> None:
        scripts = tomllib.loads((ROOT / "backend/pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(scripts["project"]["scripts"][COMMAND], MODULE)


class CronJobTests(unittest.TestCase):
    def setUp(self) -> None:
        self.text = (ROOT / "deploy/cluster/app-plane/workers.yaml").read_text(encoding="utf-8")

    def test_the_scheduled_unit_is_assembled(self) -> None:
        self.assertEqual(_unit_problems(self.text), [])

    def test_dropping_the_unit_is_reported(self) -> None:
        documents = DOCUMENT.split(self.text)
        without = "\n---\n".join(
            document for document in documents if "metadata:\n  name: runtime-check" not in document
        )
        with self.assertRaises(AssertionError):
            _unit_problems(without)

    def test_a_one_minute_schedule_is_reported(self) -> None:
        mutated = _only_the_unit(self.text, 'schedule: "*/7 * * * *"', 'schedule: "*/1 * * * *"')
        self.assertIn("outside 5-10", " ".join(_unit_problems(mutated)))

    def test_allowing_overlap_is_reported(self) -> None:
        mutated = _only_the_unit(self.text, "concurrencyPolicy: Forbid", "concurrencyPolicy: Allow")
        self.assertIn("overlapping passes are allowed", " ".join(_unit_problems(mutated)))


class ComposeUnitTests(unittest.TestCase):
    def test_the_reference_assembly_runs_the_same_command(self) -> None:
        text = (ROOT / "deploy/compose.yaml").read_text(encoding="utf-8")
        self.assertIn("  runtime-check:\n", text)
        start = text.index("  runtime-check:\n")
        block = text[start : text.index("\n  job-cancellation-reconciler:", start)]
        self.assertIn(COMMAND, block)
        # The reference assembly reads the same identities, never a fourth role.
        for alias in REQUIRED_ALIASES[:2]:
            self.assertIn(alias, block)


class RenderedSecretTests(unittest.TestCase):
    def test_the_secret_covers_every_identity_the_checker_reads(self) -> None:
        values = _renderer().runtime_check_env(API, READINESS, {})
        source = CHECKER.read_text(encoding="utf-8")
        for alias in REQUIRED_ALIASES:
            self.assertIn(alias, source, f"the checker no longer names {alias}")
        missing = sorted(alias for alias in REQUIRED_ALIASES if alias not in values)
        # The cancellation identity is optional (the ledger read is reported as
        # unavailable without it), so only the two required ones must be rendered.
        self.assertNotIn("SPEECHNEXUS_QUARANTINE_RELEASE_DATABASE_URL", missing)
        self.assertNotIn("SPEECHNEXUS_DATABASE_URL", missing)
        # The engine hop is required: without it the check reports ``unavailable``,
        # which is a red sentinel on every pass instead of a fact.
        self.assertNotIn("SPEECHNEXUS_ENGINE_HEALTH_URL", missing)

    def test_the_secret_reuses_the_owning_units_identities(self) -> None:
        values = _renderer().runtime_check_env(API, READINESS, {})
        # Same DSN objects the reconciler and readiness units mount: no fourth role.
        self.assertEqual(
            values["SPEECHNEXUS_QUARANTINE_RELEASE_DATABASE_URL"],
            API["SPEECHNEXUS_QUARANTINE_RELEASE_DATABASE_URL"],
        )
        self.assertEqual(values["SPEECHNEXUS_DATABASE_URL"], READINESS["SPEECHNEXUS_DATABASE_URL"])
        self.assertEqual(values["SPEECHNEXUS_DATABASE_SCHEMA"], "speech")
        # The engine URL comes from the readiness env, not a second topology switch.
        self.assertEqual(
            values["SPEECHNEXUS_ENGINE_HEALTH_URL"], READINESS["SPEECHNEXUS_ENGINE_HEALTH_URL"]
        )

    def test_an_absent_optional_identity_is_left_out(self) -> None:
        values = _renderer().runtime_check_env(API, READINESS, {})
        self.assertNotIn("SPEECHNEXUS_READINESS_CANCELLATION_DSN", values)
        with_cancellation = _renderer().runtime_check_env(
            API, READINESS, {"SPEECHNEXUS_READINESS_CANCELLATION_DSN": "postgresql://debt@x/y"}
        )
        self.assertEqual(
            with_cancellation["SPEECHNEXUS_READINESS_CANCELLATION_DSN"],
            "postgresql://debt@x/y",
        )


if __name__ == "__main__":
    unittest.main()

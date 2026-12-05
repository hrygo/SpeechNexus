"""Exercise the drill's recovery without stopping a live engine hop."""

from __future__ import annotations

import importlib.util
import io
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/dev-env/check-engine-path.py"
SPEC = importlib.util.spec_from_file_location("check_engine_path", SCRIPT)
assert SPEC and SPEC.loader
DRILL = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(DRILL)


class EnginePathTests(unittest.TestCase):
    def test_cached_green_does_not_confirm_recovery(self) -> None:
        with (
            patch.object(DRILL, "fact", return_value={"reachable": True, "observed_at_us": 100}),
            patch.object(DRILL.time, "monotonic", side_effect=[0.0, 0.0, 1.0, 2.0]),
            patch.object(DRILL.time, "sleep"),
            self.assertRaisesRegex(DRILL.CheckFailedError, "hop back"),
        ):
            DRILL.wait_for(
                "http://gateway", reachable=True, timeout=2, interval=1, label="hop back"
            )

    def test_recovery_waits_for_a_new_gateway_observation(self) -> None:
        cached = {"reachable": True, "observed_at_us": 100}
        fresh = {"reachable": True, "observed_at_us": 200}
        with (
            patch.object(DRILL, "fact", side_effect=[cached, cached, fresh]),
            patch.object(DRILL.time, "monotonic", side_effect=[0.0, 0.0, 1.0, 2.0]),
            patch.object(DRILL.time, "sleep"),
        ):
            observed = DRILL.wait_for(
                "http://gateway", reachable=True, timeout=3, interval=1, label="hop back"
            )

        self.assertEqual(observed, fresh)

    def assert_drill_recovery(
        self,
        *,
        failure: str | None = None,
        recovery_failure: str | None = None,
        expected_error: str | None = None,
    ) -> None:
        actions: list[str] = []
        observations: list[bool] = []

        def run(command: str) -> None:
            actions.append(command)
            if command == "stop" and failure == "stop":
                raise DRILL.CheckFailedError("stop failed after changing the hop")
            if command == "start" and recovery_failure == "start":
                raise DRILL.CheckFailedError("start command failed")

        def wait_for(url: str, *, reachable: bool, **kwargs: object) -> dict[str, object]:
            observations.append(reachable)
            self.assertEqual(actions, ["stop", "start"] if reachable else ["stop"])
            if not reachable and failure == "observation":
                raise DRILL.CheckFailedError("no negative reachability observation")
            if reachable and recovery_failure == "observation":
                raise DRILL.CheckFailedError("no positive reachability observation")
            return {"reachable": reachable}

        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch.multiple(DRILL, run=run, wait_for=wait_for),
            patch.object(DRILL, "fact", return_value={"reachable": True}),
            patch.object(DRILL, "_get", return_value=(503 if failure == "readiness" else 200, {})),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            code = DRILL.main(["--stop", "stop", "--start", "start"])

        self.assertEqual(actions, ["stop", "start"])
        self.assertEqual(
            observations,
            ([False] if failure != "stop" else [])
            + ([True] if recovery_failure != "start" else []),
        )
        self.assertEqual(code, 0 if failure is None and recovery_failure is None else 1)
        self.assertEqual("engine-path regression: ok" in stdout.getvalue(), code == 0)
        self.assertEqual(
            "3. hop back: reachable=True" in stdout.getvalue(), recovery_failure is None
        )
        if expected_error is not None:
            self.assertIn(expected_error, stderr.getvalue())
        if recovery_failure is not None:
            self.assertIn("hop recovery failed", stderr.getvalue())
            detail = (
                "start command failed"
                if recovery_failure == "start"
                else "no positive reachability observation"
            )
            self.assertIn(detail, stderr.getvalue())

    def test_success_requires_recovery(self) -> None:
        self.assert_drill_recovery()

    def test_recovers_after_partial_stop_failure(self) -> None:
        self.assert_drill_recovery(
            failure="stop", expected_error="stop failed after changing the hop"
        )

    def test_recovers_after_down_observation_failure(self) -> None:
        self.assert_drill_recovery(
            failure="observation", expected_error="no negative reachability observation"
        )

    def test_recovers_after_control_plane_readiness_failure(self) -> None:
        self.assert_drill_recovery(failure="readiness", expected_error="/readyz answered 503")

    def test_preserves_drill_and_recovery_failures(self) -> None:
        self.assert_drill_recovery(
            failure="readiness", recovery_failure="start", expected_error="/readyz answered 503"
        )

    def test_fails_when_recovery_is_unobserved(self) -> None:
        self.assert_drill_recovery(recovery_failure="observation")

    def test_leaves_hop_alone_when_unreachable_at_start(self) -> None:
        with (
            patch.object(DRILL, "fact", return_value={"reachable": False}),
            patch.object(DRILL, "run") as run,
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(DRILL.main(["--stop", "stop", "--start", "start"]), 1)
        run.assert_not_called()

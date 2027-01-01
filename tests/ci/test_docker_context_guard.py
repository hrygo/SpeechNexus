"""CI guard tests for WS-2 S3.3a 4-plane topology and S3.3b Docker target isolation."""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/dev-env/check-docker-context.py"
BACKEND_TOP = ROOT / "backend/src/speechnexus_backend"


def _load_checker() -> ModuleType:
    spec = importlib.util.spec_from_file_location("sn_check_docker_context", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class FourPlaneLayoutGuardTests(unittest.TestCase):
    def test_backend_top_level_contains_only_init_and_main(self) -> None:
        top_py = sorted(p.name for p in BACKEND_TOP.glob("*.py"))
        self.assertEqual(
            top_py,
            ["__init__.py", "main.py"],
            f"unexpected top-level modules: {top_py}",
        )

    def test_all_four_plane_packages_are_populated(self) -> None:
        for plane, minimum in (
            ("composition", 5),
            ("workers", 13),
            ("runtimes", 25),
            ("ops", 37),
        ):
            plane_dir = BACKEND_TOP / plane
            self.assertTrue((plane_dir / "__init__.py").is_file(), f"missing {plane}/__init__.py")
            modules = [p.name for p in plane_dir.glob("*.py") if p.name != "__init__.py"]
            self.assertGreaterEqual(
                len(modules),
                minimum,
                f"expected >= {minimum} modules in {plane}/, found {len(modules)}",
            )


class DockerContextGuardTests(unittest.TestCase):
    def test_repository_passes_docker_context_and_target_isolation_guard(self) -> None:
        checker = _load_checker()
        self.assertEqual(checker.validate_repository(ROOT), [])

    def test_negative_injections_are_rejected_by_selftest(self) -> None:
        checker = _load_checker()
        self.assertEqual(checker.run_selftest(ROOT), [])


if __name__ == "__main__":
    unittest.main()

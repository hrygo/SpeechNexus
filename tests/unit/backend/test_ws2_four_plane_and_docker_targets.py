"""Unit & boundary tests for WS-2 S3.3a (4-plane) and S3.3b (media extra & Docker targets)."""

from __future__ import annotations

import asyncio
import importlib.util
import subprocess
import sys
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType

import pytest

from speechnexus_backend.speech.infrastructure.audio_duration_probe import PyAvAudioProbe
from speechnexus_backend.workbench.application.export_worker import ProducedExport
from speechnexus_backend.workbench.domain.exports import ExportJob
from speechnexus_backend.workbench.infrastructure.export_media_validation import (
    ExportMediaValidator,
    ExportValidationLimits,
)

ROOT = Path(__file__).resolve().parents[3]
BACKEND_TOP = ROOT / "backend/src/speechnexus_backend"
DOCKER_CHECK_SCRIPT = ROOT / "scripts/dev-env/check-docker-context.py"


def _load_docker_checker() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_docker_context_unit", DOCKER_CHECK_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_four_plane_top_level_and_import_linter_negative_injections(tmp_path: Path) -> None:
    """Top-level keeps only __init__.py/main.py; import-linter rejects cross-plane edges."""
    assert sorted(p.name for p in BACKEND_TOP.glob("*.py")) == ["__init__.py", "main.py"]

    pkg = tmp_path / "speechnexus_backend"
    for sub in ("composition", "workers", "runtimes", "ops"):
        (pkg / sub).mkdir(parents=True)
        (pkg / sub / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "composition/app.py").write_text("X = 1\n", encoding="utf-8")
    (pkg / "ops/runtime_check.py").write_text("Y = 2\n", encoding="utf-8")

    cfg = tmp_path / "pyproject.toml"
    cfg.write_text(
        "[tool.importlinter]\n"
        'root_packages = ["speechnexus_backend"]\n\n'
        "[[tool.importlinter.contracts]]\n"
        'name = "No backend layer imports composition"\n'
        'type = "forbidden"\n'
        "source_modules = [\n"
        '  "speechnexus_backend.workers",\n'
        '  "speechnexus_backend.runtimes",\n'
        '  "speechnexus_backend.ops",\n'
        "]\n"
        'forbidden_modules = ["speechnexus_backend.composition"]\n\n'
        "[[tool.importlinter.contracts]]\n"
        'name = "Long-running composition, workers and runtimes never import offline ops"\n'
        'type = "forbidden"\n'
        "source_modules = [\n"
        '  "speechnexus_backend.composition",\n'
        '  "speechnexus_backend.workers",\n'
        '  "speechnexus_backend.runtimes",\n'
        "]\n"
        'forbidden_modules = ["speechnexus_backend.ops"]\n',
        encoding="utf-8",
    )

    lint_bin = ROOT / ".venv/bin/lint-imports"
    env = {"PYTHONPATH": str(tmp_path), "PATH": str(lint_bin.parent)}

    (pkg / "workers/sample_worker.py").write_text("Z = 3\n", encoding="utf-8")
    clean = subprocess.run(
        [str(lint_bin), "--config", str(cfg), "--no-cache"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert clean.returncode == 0, clean.stdout + clean.stderr

    (pkg / "workers/sample_worker.py").write_text(
        "from speechnexus_backend.ops import runtime_check\n",
        encoding="utf-8",
    )
    bad_ops = subprocess.run(
        [str(lint_bin), "--config", str(cfg), "--no-cache"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert bad_ops.returncode != 0
    assert "never import offline ops BROKEN" in bad_ops.stdout

    (pkg / "workers/sample_worker.py").write_text(
        "from speechnexus_backend.composition import app\n",
        encoding="utf-8",
    )
    bad_comp = subprocess.run(
        [str(lint_bin), "--config", str(cfg), "--no-cache"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert bad_comp.returncode != 0
    assert "No backend layer imports composition BROKEN" in bad_comp.stdout


def test_docker_context_checker_and_cli_modes() -> None:
    """check-docker-context.py validates all 4 stages, COPY inputs, and negative mutations."""
    checker = _load_docker_checker()
    assert checker.validate_repository(ROOT) == []
    assert checker.run_selftest(ROOT) == []
    assert checker.main(["--root", str(ROOT)]) == 0
    assert checker.main(["--root", str(ROOT), "--selftest"]) == 0


def test_runtime_control_without_pyav_runs_all_entrypoints_and_fails_fast_on_decode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without PyAV (`runtime-control`), CLIs & composition load cleanly; decode fails fast."""
    backend_toml = tomllib.loads((ROOT / "backend/pyproject.toml").read_text(encoding="utf-8"))
    scripts: dict[str, str] = backend_toml["project"]["scripts"]
    assert "speechnexus-job-migrate" in scripts
    assert "speechnexus-reconcile-roles" in scripts

    probe_code = """
import importlib
import sys

sys.modules["av"] = None

try:
    import av  # noqa: F401
except ModuleNotFoundError:
    pass
else:
    raise AssertionError("import av should have failed")

import alembic  # noqa: F401

for mod_name in (
    "speechnexus_backend.main",
    "speechnexus_backend.composition.app",
    "speechnexus_backend.composition.realtime_gateway",
    "speechnexus_backend.composition.transcription_runtime",
    "speechnexus_backend.workbench.runtime",
    "speechnexus_backend.workers.reconciler_worker",
    "speechnexus_backend.ops.role_reconcile_cli",
    "speechnexus_backend.ops.role_verify_cli",
    "speechnexus_backend.speech.infrastructure.migrate_jobs",
    "speechnexus_backend.workbench.migrate",
):
    importlib.import_module(mod_name)

for cmd_name, cli_mod in (
    ("speechnexus-job-migrate", "speechnexus_backend.speech.infrastructure.migrate_jobs"),
    ("speechnexus-reconcile-roles", "speechnexus_backend.ops.role_reconcile_cli"),
    ("speechnexus-verify-roles", "speechnexus_backend.ops.role_verify_cli"),
    ("speechnexus-reconciler", "speechnexus_backend.workers.reconciler_worker"),
    ("speechnexus-runtime-check", "speechnexus_backend.ops.runtime_check"),
    ("speechnexus-engine-readiness", "speechnexus_backend.ops.engine_readiness"),
):
    mod = importlib.import_module(cli_mod)
    sys.argv = [cmd_name, "--help"]
    try:
        rc = mod.main()
    except SystemExit as exc:
        assert exc.code in (0, None), f"{cmd_name} --help exited {exc.code}"
    else:
        assert rc in (0, None), f"{cmd_name} --help returned {rc}"

wb_mig = importlib.import_module("speechnexus_backend.workbench.migrate")
assert wb_mig.findings({}) != []
"""
    res = subprocess.run(
        [str(ROOT / ".venv/bin/python"), "-c", probe_code],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stdout + res.stderr

    monkeypatch.setitem(sys.modules, "av", None)
    probe = PyAvAudioProbe()
    with pytest.raises(ModuleNotFoundError):
        probe.inspect(b"RIFF\x00\x00\x00\x00WAVE", max_audio_ms=5000, max_upload_bytes=1024)

    validator = ExportMediaValidator(
        ExportValidationLimits(
            max_output_bytes=1024,
            max_unpacked_bytes=2048,
            max_archive_entries=8,
            max_audio_seconds=10.0,
            timeout_seconds=2.0,
        )
    )
    now = datetime(2026, 12, 31, tzinfo=UTC)
    dummy_job = ExportJob.create(
        export_id="exp-01",
        book_id="book-01",
        export_format="wav",
        manifest_revision=1,
        progress_total=1,
        now=now,
    ).start(now=now)
    with pytest.raises(ModuleNotFoundError):
        asyncio.run(
            validator.validate_export(
                dummy_job,
                ProducedExport(media_type="audio/wav", content=b"RIFF\x00\x00\x00\x00WAVE"),
            )
        )

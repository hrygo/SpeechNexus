"""A value added to a shared refusal vocabulary needs its own whole-diff proof.

`ExecutionErrorCode` is referenced by nine paths of the internal execution-control
contract, so adding one code widens every response that enumerates it. There is no
response split to admit and no conditional branch to move, so the split-style proof
cannot cover it; `#1355` therefore registers the value and this proof, which approves
the findings only when the whole ``contracts/`` diff is that single addition.

This file proves three things, in the same spirit as the other approval guards:

* the registered value is exactly what the real contract diff adds, so the approval is
  never granted to a change that does not exist;
* anything beside it still rejects -- a second value, a removed value, a sibling
  semantic edit in the same file, or a change in another contract;
* the proof normalizes only the vocabulary, so a change that is not "one value added to
  one shared enum" leaves a difference behind and keeps every finding.
"""

from __future__ import annotations

import copy
import importlib.util
import subprocess
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any, cast

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SOURCE = "contracts/internal/execution-control.openapi.yaml"
OTHER = "contracts/internal/runtime-control.openapi.yaml"
POINTER = ("components", "schemas", "ExecutionErrorCode", "enum")
CODE = "engine_unreachable"


def _kernel() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "contract_kernel", ROOT / "scripts/dev-env/check-openai-contract-compat.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def repository(tmp_path: Path) -> Iterator[tuple[ModuleType, Path, str]]:
    """A frozen baseline that is today's contract without the reviewed value."""
    kernel = _kernel()
    current = yaml.safe_load((ROOT / SOURCE).read_text(encoding="utf-8"))
    baseline = copy.deepcopy(current)
    values = baseline["components"]["schemas"]["ExecutionErrorCode"]["enum"]
    baseline["components"]["schemas"]["ExecutionErrorCode"]["enum"] = [
        value for value in values if value != CODE
    ]
    target = tmp_path / SOURCE
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(yaml.safe_dump(baseline, sort_keys=False), encoding="utf-8")
    other = tmp_path / OTHER
    other.write_text((ROOT / OTHER).read_text(encoding="utf-8"), encoding="utf-8")
    for command in (
        ("init",),
        ("config", "user.name", "Synthetic contract test"),
        ("config", "user.email", "synthetic@example.invalid"),
        ("add", "."),
        ("commit", "-m", "Synthetic baseline without the reviewed value"),
    ):
        subprocess.run(["git", "-C", str(tmp_path), *command], check=True, capture_output=True)
    base = subprocess.check_output(
        ["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True
    ).strip()
    target.write_text(yaml.safe_dump(current, sort_keys=False), encoding="utf-8")
    yield kernel, tmp_path, base


def _document(path: Path) -> dict[str, Any]:
    return cast(dict[str, Any], yaml.safe_load(path.read_text(encoding="utf-8")))


def _write(path: Path, document: dict[str, Any]) -> None:
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")


def test_the_registered_value_is_the_real_diff(repository: tuple[ModuleType, Path, str]) -> None:
    kernel, root, base = repository

    assert kernel.reviewed_shared_vocabulary_admission(root, base) is None
    document = _document(root / SOURCE)
    values = document["components"]["schemas"]["ExecutionErrorCode"]["enum"]
    assert CODE in values


def test_a_second_value_rejects(repository: tuple[ModuleType, Path, str]) -> None:
    kernel, root, base = repository
    document = _document(root / SOURCE)
    document["components"]["schemas"]["ExecutionErrorCode"]["enum"].append("engine_bogus")
    _write(root / SOURCE, document)

    problem = kernel.reviewed_shared_vocabulary_admission(root, base)

    assert problem is not None and "engine_bogus" in str(problem)


def test_a_removed_value_rejects(repository: tuple[ModuleType, Path, str]) -> None:
    kernel, root, base = repository
    document = _document(root / SOURCE)
    values = document["components"]["schemas"]["ExecutionErrorCode"]["enum"]
    values.remove("execution_cleanup_pending")
    _write(root / SOURCE, document)

    problem = kernel.reviewed_shared_vocabulary_admission(root, base)

    assert problem is not None


def test_a_sibling_semantic_edit_rejects(repository: tuple[ModuleType, Path, str]) -> None:
    kernel, root, base = repository
    document = _document(root / SOURCE)
    document["components"]["schemas"]["ExecutionErrorCode"]["type"] = ["string", "null"]
    _write(root / SOURCE, document)

    problem = kernel.reviewed_shared_vocabulary_admission(root, base)

    assert problem is not None


def test_a_change_in_another_contract_rejects(
    repository: tuple[ModuleType, Path, str]
) -> None:
    kernel, root, base = repository
    document = _document(root / OTHER)
    # A real semantic edit, not an annotation: rename one operation.
    for operation in document["paths"].values():
        for method in ("get", "post", "put", "patch", "delete"):
            if isinstance(operation.get(method), dict):
                operation[method]["operationId"] = "syntheticRenamedOperation"
                break
        else:
            continue
        break
    _write(root / OTHER, document)

    problem = kernel.reviewed_shared_vocabulary_admission(root, base)

    assert problem is not None and OTHER in str(problem)


def test_a_contract_already_carrying_the_value_needs_no_approval(tmp_path: Path) -> None:
    kernel = _kernel()
    root = tmp_path / "tree"
    root.mkdir()
    current = (ROOT / SOURCE).read_text(encoding="utf-8")
    target = root / SOURCE
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(current, encoding="utf-8")
    for command in (
        ("init",),
        ("config", "user.name", "Synthetic contract test"),
        ("config", "user.email", "synthetic@example.invalid"),
        ("add", "."),
        ("commit", "-m", "Synthetic copy"),
    ):
        subprocess.run(["git", "-C", str(root), *command], check=True, capture_output=True)

    assert kernel.reviewed_shared_vocabulary_admission(root, "HEAD") is None
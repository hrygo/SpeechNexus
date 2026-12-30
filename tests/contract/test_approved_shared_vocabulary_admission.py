"""A value added to a shared refusal or readiness vocabulary needs its own whole-diff proof.

`ExecutionErrorCode` is referenced by nine paths of the internal execution-control
contract, and `AdmissionReadinessInstance` is the shared per-instance schema on the
admission-readiness response. Adding one reviewed value widens every response that
enumerates the component without a response split or conditional branch move, so
`#1355` and `#1325` register each value and this proof, which approves findings only
when the whole ``contracts/`` diff is that single addition.

This file proves three things, in the same spirit as the other approval guards:

* every registered value is present in the real contract and its synthetic addition
  passes the whole-diff proof, so an approval is never granted to a change that does
  not exist;
* anything beside it still rejects -- a second value, a removed value, a sibling
  semantic edit in the same file, or a change in an unregistered contract;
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
UNREGISTERED_OTHER = "contracts/internal/runtime-control.openapi.yaml"

CASES = (
    (
        "contracts/internal/execution-control.openapi.yaml",
        ("components", "schemas", "ExecutionErrorCode", "enum"),
        ("components", "schemas", "ExecutionErrorCode"),
        "engine_unreachable",
        "execution_cleanup_pending",
    ),
    (
        "contracts/speech-openapi.yaml",
        (
            "components",
            "schemas",
            "AdmissionReadinessInstance",
            "properties",
            "readiness_state",
            "enum",
        ),
        ("components", "schemas", "AdmissionReadinessInstance", "properties", "readiness_state"),
        "unobserved",
        "expired",
    ),
)


def _kernel() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "contract_kernel", ROOT / "scripts/dev-env/check-openai-contract-compat.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _get_pointer(document: dict[str, Any], pointer: tuple[str, ...]) -> Any:
    node: Any = document
    for key in pointer:
        node = node[key]
    return node


def _set_pointer(document: dict[str, Any], pointer: tuple[str, ...], value: Any) -> None:
    node: Any = document
    for key in pointer[:-1]:
        node = node[key]
    node[pointer[-1]] = value


@pytest.fixture(params=CASES, ids=["execution-error-code-1355", "readiness-state-1325"])
def repository(
    request: pytest.FixtureRequest, tmp_path: Path
) -> Iterator[tuple[ModuleType, Path, str, str, tuple[str, ...], tuple[str, ...], str, str]]:
    """A frozen baseline that is today's contract without the reviewed value."""
    source, enum_pointer, schema_pointer, code, removable = request.param
    kernel = _kernel()
    current = yaml.safe_load((ROOT / source).read_text(encoding="utf-8"))
    baseline = copy.deepcopy(current)
    values = list(_get_pointer(baseline, enum_pointer))
    _set_pointer(baseline, enum_pointer, [value for value in values if value != code])
    target = tmp_path / source
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(yaml.safe_dump(baseline, sort_keys=False), encoding="utf-8")
    other = tmp_path / UNREGISTERED_OTHER
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_text((ROOT / UNREGISTERED_OTHER).read_text(encoding="utf-8"), encoding="utf-8")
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
    yield kernel, tmp_path, base, source, enum_pointer, schema_pointer, code, removable


def _document(path: Path) -> dict[str, Any]:
    return cast(dict[str, Any], yaml.safe_load(path.read_text(encoding="utf-8")))


def _write(path: Path, document: dict[str, Any]) -> None:
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")


def test_every_registered_entry_is_covered_by_cases() -> None:
    kernel = _kernel()
    registered = {
        (entry.path, entry.vocabulary, entry.code)
        for entry in kernel._REVIEWED_SHARED_VOCABULARY_ADDITIONS
    }
    covered = {(case[0], case[1], case[3]) for case in CASES}
    assert registered == covered


def test_the_registered_value_is_the_real_diff(
    repository: tuple[ModuleType, Path, str, str, tuple[str, ...], tuple[str, ...], str, str],
) -> None:
    kernel, root, base, source, enum_pointer, _schema_pointer, code, _removable = repository

    assert kernel.reviewed_shared_vocabulary_admission(root, base) is None
    document = _document(root / source)
    values = _get_pointer(document, enum_pointer)
    assert code in values


def test_a_second_value_rejects(
    repository: tuple[ModuleType, Path, str, str, tuple[str, ...], tuple[str, ...], str, str],
) -> None:
    kernel, root, base, source, enum_pointer, _schema_pointer, _code, _removable = repository
    document = _document(root / source)
    _get_pointer(document, enum_pointer).append("synthetic_bogus_value")
    _write(root / source, document)

    problem = kernel.reviewed_shared_vocabulary_admission(root, base)

    assert problem is not None and "synthetic_bogus_value" in str(problem)


def test_a_removed_value_rejects(
    repository: tuple[ModuleType, Path, str, str, tuple[str, ...], tuple[str, ...], str, str],
) -> None:
    kernel, root, base, source, enum_pointer, _schema_pointer, _code, removable = repository
    document = _document(root / source)
    _get_pointer(document, enum_pointer).remove(removable)
    _write(root / source, document)

    problem = kernel.reviewed_shared_vocabulary_admission(root, base)

    assert problem is not None


def test_a_sibling_semantic_edit_rejects(
    repository: tuple[ModuleType, Path, str, str, tuple[str, ...], tuple[str, ...], str, str],
) -> None:
    kernel, root, base, source, _enum_pointer, schema_pointer, _code, _removable = repository
    document = _document(root / source)
    _get_pointer(document, schema_pointer)["type"] = ["string", "null"]
    _write(root / source, document)

    problem = kernel.reviewed_shared_vocabulary_admission(root, base)

    assert problem is not None


def test_a_change_in_another_contract_rejects(
    repository: tuple[ModuleType, Path, str, str, tuple[str, ...], tuple[str, ...], str, str],
) -> None:
    kernel, root, base, _source, _enum_pointer, _schema_pointer, _code, _removable = repository
    document = _document(root / UNREGISTERED_OTHER)
    # A real semantic edit, not an annotation: rename one operation.
    for operation in document["paths"].values():
        for method in ("get", "post", "put", "patch", "delete"):
            if isinstance(operation.get(method), dict):
                operation[method]["operationId"] = "syntheticRenamedOperation"
                break
        else:
            continue
        break
    _write(root / UNREGISTERED_OTHER, document)

    problem = kernel.reviewed_shared_vocabulary_admission(root, base)

    assert problem is not None and UNREGISTERED_OTHER in str(problem)


@pytest.mark.parametrize("source", [case[0] for case in CASES])
def test_a_contract_already_carrying_the_value_needs_no_approval(
    tmp_path: Path, source: str
) -> None:
    kernel = _kernel()
    root = tmp_path / "tree"
    root.mkdir()
    current = (ROOT / source).read_text(encoding="utf-8")
    target = root / source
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

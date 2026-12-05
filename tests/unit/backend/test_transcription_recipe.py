"""The private ASR recipe is bounded, owner-only and internally consistent."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import rfc8785

from speechnexus_backend.speech.infrastructure.transcription_recipe import (
    AsrParameters,
    load_transcription_recipe,
    private_file,
)

_DIGEST = "sha256:" + "a" * 64
_TEMPERATURE = 0.0


def _document() -> dict[str, Any]:
    physical = {
        "unified_physical_memory_bytes": 0,
        "device_memory_bytes": 8_000_000_000,
        "host_memory_bytes": 2_000_000_000,
        "cpu_decode_millicores": 1_000,
        "host_pcm_buffer_bytes": 0,
        "scratch_disk_bytes": 0,
    }
    per_slot = {
        "unified_physical_memory_bytes": 0,
        "device_memory_bytes": 1_000_000_000,
        "host_memory_bytes": 500_000_000,
        "cpu_decode_millicores": 100,
        "host_pcm_buffer_bytes": 0,
        "scratch_disk_bytes": 0,
    }
    document: dict[str, Any] = {
        "protocol": "transcription_admission_v1",
        "model_id": "asr-quality",
        "binding_publication_id": "binding-rev-3",
        "binding_revision_id": "binding-rev-3",
        "manifest_id": "manifest-1",
        "policy_revision_id": "policy-rev-1",
        "service_class": "batch",
        "admission_expires_at_us": 4_000_000_000_000_000,
        "quota_dimensions": ["concurrent_attempts"],
        "stage": {
            "stage_id": "stage-asr-1",
            "instance_id": "instance-1",
            "minimum_slots": 1,
            "reserved_slots": 1,
        },
        "runtime_plan": {
            "binding": {
                "target_node_id": "node-1",
                "pool_id": "asr-batch",
                "gateway_id": "gateway-1",
                "approved_template_id": "template-1",
                "binding_revision_id": "binding-rev-3",
                "manifest_id": "manifest-1",
                "config_digest": _DIGEST,
            },
            "topology_digest": _DIGEST,
            "qualification_digest": _DIGEST,
            "memory_architecture": "discrete_device_memory",
            "service_class": "batch",
            "loading_policy": "resident",
            "max_slots": 1,
            "realtime_reserved_slots": 0,
            "peak": physical,
            "steady": physical,
            "per_slot": per_slot,
        },
        "asr": {
            "silence_duration_ms": 400,
            "preview_interval_ms": 1_000,
            "temperature": _TEMPERATURE,
            "final_deadline_ms": 1_000,
            "auxiliary_deadline_ms": 5_000,
        },
    }
    body = rfc8785.dumps(document)
    document["recipe_digest"] = "sha256:" + hashlib.sha256(body).hexdigest()
    return document


def _write(tmp_path: Path, document: dict[str, Any], *, mode: int = 0o600) -> Path:
    path = tmp_path / "recipe.json"
    path.write_text(json.dumps(document, separators=(",", ":")))
    path.chmod(mode)
    return path


def test_valid_private_recipe_loads_frozen_facts(tmp_path: Path) -> None:
    recipe = load_transcription_recipe(_write(tmp_path, _document()))

    assert recipe.model_id == "asr-quality"
    assert recipe.binding_publication_id == "binding-rev-3"
    assert recipe.stage_id == "stage-asr-1"
    assert recipe.instance_id == "instance-1"
    assert recipe.reserved_slots == 1
    assert recipe.asr.preview_interval_ms == 1_000
    assert recipe.asr.final_deadline_ms == 1_000
    assert recipe.approved.binding_revision_id == "binding-rev-3"
    assert recipe.approved.quota_dimensions == frozenset({"concurrent_attempts"})


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        (None, None),
        ("base_recipe_digest", _DIGEST),
        ("basis_report_digest", "sha256:" + "c" * 64),
        ("memory_limit_bytes", 900_000),
        ("topology_digest", "sha256:" + "d" * 64),
    ],
)
def test_capacity_renewal_companion_keeps_the_original_file_recipe(
    tmp_path: Path, field: str | None, replacement: int | str | None
) -> None:
    document = _document()
    runtime = document["runtime_plan"]
    runtime["memory_architecture"] = "unified_memory"
    for budget in ("peak", "steady", "per_slot"):
        vector = runtime[budget].copy()
        memory = vector["host_memory_bytes"] + vector["device_memory_bytes"]
        runtime[budget] = {
            **vector,
            "unified_physical_memory_bytes": memory,
            "host_memory_bytes": 0,
            "device_memory_bytes": 0,
        }
    del document["recipe_digest"]
    document["recipe_digest"] = "sha256:" + hashlib.sha256(rfc8785.dumps(document)).hexdigest()
    expiry = document["admission_expires_at_us"]
    renewal = {
        "protocol": "asr_capacity_renewal_v1",
        "renewal_id": "renewal-file-asr",
        "base_recipe_digest": document["recipe_digest"],
        "basis_report_digest": runtime["qualification_digest"],
        "binding": runtime["binding"],
        "topology_digest": runtime["topology_digest"],
        "instance_id": document["stage"]["instance_id"],
        "instance_generation": 8,
        "fencing_token": 19,
        "pod_uid": "12b24943-3b82-4919-bde0-07dcc987f272",
        "image_digest": _DIGEST,
        "template_digest": _DIGEST,
        "native_evidence_digest": _DIGEST,
        "memory_limit_bytes": runtime["peak"]["unified_physical_memory_bytes"],
        "cpu_limit_millicores": runtime["peak"]["cpu_decode_millicores"],
        "verified_at_us": expiry - 10,
        "expires_at_us": expiry + 40,
    }
    if field is not None:
        renewal[field] = replacement
    renewal["renewal_digest"] = "sha256:" + hashlib.sha256(rfc8785.dumps(renewal)).hexdigest()
    path = _write(tmp_path, document)
    companion = path.with_name(path.name + ".capacity-renewal.json")
    companion.write_text(json.dumps(renewal))
    companion.chmod(0o600)
    if field is not None:
        with pytest.raises(ValueError):
            load_transcription_recipe(path)
    else:
        loaded = load_transcription_recipe(path)
        assert loaded.approved.admission_expires_at_us == expiry
        assert loaded.approved.recipe_digest == document["recipe_digest"]
        assert loaded.capacity_renewal is not None
        assert loaded.capacity_renewal.expires_at_us == expiry + 40


def test_relative_recipe_path_is_rejected() -> None:
    with pytest.raises(ValueError):
        load_transcription_recipe(Path("recipe.json"))


def test_publication_cannot_select_a_different_execution_revision(tmp_path: Path) -> None:
    document = _document()
    document["binding_publication_id"] = "another-published-revision"
    document["recipe_digest"] = (
        "sha256:"
        + hashlib.sha256(
            rfc8785.dumps({k: v for k, v in document.items() if k != "recipe_digest"})
        ).hexdigest()
    )
    with pytest.raises(ValueError):
        load_transcription_recipe(_write(tmp_path, document))


def test_in_memory_recipe_cannot_select_a_different_execution_revision(tmp_path: Path) -> None:
    recipe = load_transcription_recipe(_write(tmp_path, _document()))
    with pytest.raises(ValueError):
        replace(recipe, binding_publication_id="another-published-revision")


def test_group_readable_recipe_file_is_rejected(tmp_path: Path) -> None:
    path = _write(tmp_path, _document(), mode=0o640)
    with pytest.raises(ValueError):
        load_transcription_recipe(path)


def test_duplicate_json_keys_are_rejected(tmp_path: Path) -> None:
    path = tmp_path / "recipe.json"
    path.write_text('{"protocol":"transcription_admission_v1","protocol":"other"}')
    path.chmod(0o600)
    with pytest.raises(ValueError):
        load_transcription_recipe(path)


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_recipe_values_are_rejected(tmp_path: Path, constant: str) -> None:
    path = tmp_path / "recipe.json"
    path.write_text('{"asr":{"temperature":' + constant + "}}")
    path.chmod(0o600)
    with pytest.raises(ValueError):
        load_transcription_recipe(path)


def test_declared_digest_must_match_the_document(tmp_path: Path) -> None:
    document = _document()
    document["recipe_digest"] = _DIGEST
    with pytest.raises(ValueError):
        load_transcription_recipe(_write(tmp_path, document))


def test_asr_parameters_must_fit_the_frozen_command_ranges() -> None:
    for values in (
        (400, 0, 0.0, 5_000, 1_000),
        (400, 1_000, 0.0, 5_000, 99),
        (400, 6_000, 0.0, 5_000, 1_000),
        (400, 1_000, 1.5, 5_000, 1_000),
    ):
        with pytest.raises(ValueError):
            AsrParameters(*values)


def test_private_file_refuses_oversized_content(tmp_path: Path) -> None:
    path = tmp_path / "recipe.json"
    path.write_bytes(b"x" * 64)
    path.chmod(0o600)
    assert private_file(path, 64) == b"x" * 64
    with pytest.raises(ValueError):
        private_file(path, 63)

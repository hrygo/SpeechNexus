"""Exercise the offline renderer through its deployment command."""

import base64
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[3]
_COMPUTE = _ROOT / "deploy/cluster/compute"
_SCRIPT = _COMPUTE / "render-approved-realtime-templates.py"
_TTS_BODY = b'{ "model": "fixture-tts", "input": "Synthetic warmup.", "voice": "fixture" }\n'
_ASR_BODY = (
    b'--fixture\r\nContent-Disposition: form-data; name="model"\r\n'
    b'\r\nfixture-asr\r\n--fixture\r\nContent-Disposition: form-data; name="file";'
    b' filename="synthetic.wav"\r\nContent-Type: audio/wav\r\n\r\n'
    b"\xffsynthetic-audio\r\n--fixture--\r\n"
)


def _digest(body: bytes) -> str:
    return "sha256:" + hashlib.sha256(body).hexdigest()


def _lane(lane: str, *, body: bytes | None = None) -> dict[str, Any]:
    asr = lane == "asr"
    if body is None:
        body = _ASR_BODY if asr else _TTS_BODY
    return {
        "template_id": f"template-fixture-{lane}",
        "image_reference": f"local/fixture-{lane}:reviewed",
        "image_digest": _digest(lane.encode()),
        "memory_architecture": "unified_memory",
        "allowed_pool_ids": [f"{lane}-realtime"],
        "max_peak_memory_bytes": 8 * 1024**3,
        "container_memory_limit_bytes": 8 * 1024**3,
        "gpu_device_count": 1,
        "command": ["--served-model-name", f"fixture-{lane}"],
        **({} if asr else {"variant_slot": "tts-variant"}),
        "environment": {} if asr else {"VLLM_USE_V2_MODEL_RUNNER": "1"},
        "engine_auth": "vllm_api_key_v1",
        "readiness": {
            "kind": "http_warmup_ok",
            "port": 18190 if asr else 18191,
            "warmup": {
                "path": f"/v1/audio/{'transcriptions' if asr else 'speech'}",
                "content_type": "multipart/form-data; boundary=fixture"
                if asr
                else "application/json",
                "body_path": f"/etc/speechnexus/{lane}-warmup",
                "body_sha256": _digest(body),
            },
        },
    }


def _write_bundle(release_dir: Path, *templates: dict[str, Any]) -> bytes:
    approved = (_COMPUTE / "approved-templates.json").read_bytes()
    batch = json.loads(approved)["templates"]
    if templates:
        approved = json.dumps({"templates": [*batch, *templates]}, indent=2).encode() + b"\n"
    (release_dir / "approved-templates.json").write_bytes(approved)
    return approved


def _run(
    release_dir: Path, *lanes: str, node_id: str | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(_SCRIPT),
            "--release-dir",
            str(release_dir),
            *(part for lane in lanes for part in ("--lane", lane)),
            *(["--node-id", node_id] if node_id is not None else []),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )


def _assert_refused(result: subprocess.CompletedProcess[str], message: str) -> None:
    assert result.returncode == 2, result.stderr
    assert result.stdout == ""
    assert message in result.stderr


def test_projects_the_complete_approval_and_exact_binary_bodies(tmp_path: Path) -> None:
    approved = _write_bundle(tmp_path, _lane("asr"), _lane("tts"))
    (tmp_path / "asr-warmup").write_bytes(_ASR_BODY)
    (tmp_path / "tts-warmup").write_bytes(_TTS_BODY)

    result = _run(tmp_path, "asr", "tts")

    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    config = json.loads(result.stdout)
    assert config["kind"] == "ConfigMap"
    assert config["metadata"] == {
        "name": "controller-approved-templates",
        "namespace": "speechnexus",
    }
    assert config["data"]["approved-templates.json"].encode() == approved
    assert {key: base64.b64decode(value) for key, value in config["binaryData"].items()} == {
        "asr-warmup": _ASR_BODY,
        "tts-warmup": _TTS_BODY,
    }


def test_single_enabled_lane_needs_no_other_lane(tmp_path: Path) -> None:
    approved = _write_bundle(tmp_path, _lane("tts"))
    (tmp_path / "tts-warmup").write_bytes(_TTS_BODY)

    result = _run(tmp_path, "tts", node_id="node-fixture-b")

    assert result.returncode == 0, result.stderr
    config = json.loads(result.stdout)
    assert config["metadata"]["name"] == "controller-approved-templates-node-fixture-b"
    assert config["data"]["approved-templates.json"].encode() == approved


def test_checked_in_batch_approval_cannot_enable_realtime(tmp_path: Path) -> None:
    _write_bundle(tmp_path)

    _assert_refused(_run(tmp_path, "asr"), "asr-realtime")


def test_realtime_pool_cannot_use_unprotected_or_wrong_warmup(tmp_path: Path) -> None:
    template = _lane("asr")
    template["engine_auth"] = "none"
    _write_bundle(tmp_path, template)
    (tmp_path / "asr-warmup").write_bytes(_ASR_BODY)
    _assert_refused(_run(tmp_path, "asr"), "vllm_api_key_v1")

    template = _lane("asr")
    template["readiness"]["warmup"]["path"] = "/v1/audio/speech"
    _write_bundle(tmp_path, template)
    _assert_refused(_run(tmp_path, "asr"), "/v1/audio/transcriptions")


def test_modified_or_malformed_warmup_is_refused(tmp_path: Path) -> None:
    body_file = tmp_path / "tts-warmup"
    _write_bundle(tmp_path, _lane("tts"))
    body_file.write_bytes(_TTS_BODY + b" ")
    _assert_refused(_run(tmp_path, "tts"), "does not match the approved digest")

    invalid = b'{"model":"fixture-tts","input":"Synthetic warmup."}'
    _write_bundle(tmp_path, _lane("tts", body=invalid))
    body_file.write_bytes(invalid)
    _assert_refused(_run(tmp_path, "tts"), "CustomVoice JSON")


def test_realtime_tts_requires_the_mrv2_runner(tmp_path: Path) -> None:
    (tmp_path / "tts-warmup").write_bytes(_TTS_BODY)
    template = _lane("tts")
    for environment in ({}, {"VLLM_USE_V2_MODEL_RUNNER": "0"}):
        template["environment"] = environment
        _write_bundle(tmp_path, template)
        _assert_refused(_run(tmp_path, "tts"), "must set VLLM_USE_V2_MODEL_RUNNER=1")


def test_asr_rejects_hashed_body_without_the_declared_multipart_fields(tmp_path: Path) -> None:
    invalid = _ASR_BODY.replace(b'name="file"', b'name="missing"')
    _write_bundle(tmp_path, _lane("asr", body=invalid))
    (tmp_path / "asr-warmup").write_bytes(invalid)

    _assert_refused(_run(tmp_path, "asr"), "multipart form")

    invalid = _ASR_BODY.replace(b'; filename="synthetic.wav"', b"")
    _write_bundle(tmp_path, _lane("asr", body=invalid))
    (tmp_path / "asr-warmup").write_bytes(invalid)
    _assert_refused(_run(tmp_path, "asr"), "multipart form")


def test_duplicate_and_invalid_templates_are_refused_before_rendering(tmp_path: Path) -> None:
    template = _lane("tts")
    _write_bundle(tmp_path, template, template)
    _assert_refused(_run(tmp_path, "tts"), "invalid approved-templates.json")

    template["undeclared_field"] = "do-not-echo-input"
    _write_bundle(tmp_path, template)
    result = _run(tmp_path, "tts")
    _assert_refused(result, "invalid approved-templates.json")
    assert "do-not-echo-input" not in result.stderr


def test_rejects_unprojectable_path_and_unsafe_or_oversized_files(tmp_path: Path) -> None:
    template = _lane("tts")
    template["readiness"]["warmup"]["body_path"] = "/etc/speechnexus/subdir/tts-warmup"
    _write_bundle(tmp_path, template)
    _assert_refused(_run(tmp_path, "tts"), "ConfigMap key")

    _write_bundle(tmp_path, _lane("tts"))
    body = tmp_path / "tts-warmup"
    actual = tmp_path / "another-file"
    actual.write_bytes(_TTS_BODY)
    body.symlink_to(actual)
    _assert_refused(_run(tmp_path, "tts"), "bounded regular file")

    body.unlink()
    body.write_bytes(b"a" * (1024**2))
    _assert_refused(_run(tmp_path, "tts"), "ConfigMap size limit")

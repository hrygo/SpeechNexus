#!/usr/bin/env python3
"""Project a reviewed controller release directory into one Kubernetes ConfigMap.

Pass one --lane for each realtime pool the target controller must serve. The
directory supplies the complete approved-templates.json and the reviewed warmup
files named by its templates. The command only validates and renders the release.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import stat
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from controller_nodes import EXISTING_CONTROLLER_NODE, resource_suffix

from speechnexus_node_controller.domain.ports import NATIVE_SERVED_MODEL_PATTERN
from speechnexus_node_controller.domain.templates import (
    ApprovedTemplateRegistry,
    EngineAuthKind,
    WarmupRequest,
)
from speechnexus_node_controller.infrastructure.native_model_directory import asr_warmup_model
from speechnexus_node_controller.infrastructure.template_config import load_approved_templates

_CONFIGMAP = "controller-approved-templates"
_TEMPLATE_FILE = "approved-templates.json"
_MOUNT = Path("/etc/speechnexus")
_CONFIGMAP_LIMIT = 1024**2
_KEY = re.compile(r"[A-Za-z0-9_.-]{1,253}")
_REALTIME_PATHS = {
    "asr-realtime": "/v1/audio/transcriptions",
    "tts-realtime": "/v1/audio/speech",
}


class RenderError(ValueError):
    """An input cannot be safely projected into the controller deployment."""


def _read_file(directory: int, name: str, limit: int) -> bytes:
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                raise OSError
            content = file.read(limit + 1)
    except OSError:
        raise RenderError(f"{name} must be a readable bounded regular file") from None
    if not content:
        raise RenderError(f"{name} is empty")
    if len(content) > limit:
        raise RenderError(f"{name} exceeds the remaining ConfigMap size limit")
    return content


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _invalid_constant(_: str) -> None:
    raise ValueError("invalid JSON constant")


def _parse_json(text: str) -> Any:
    return json.loads(text, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)


def _load_reviewed_templates(content: bytes) -> ApprovedTemplateRegistry:
    try:
        _parse_json(content.decode("utf-8"))
        # Validate the exact bytes to be rendered. The production loader opens a
        # path, so use an isolated copy of the bounded snapshot, not the input path.
        with TemporaryDirectory(prefix="controller-approved-templates-") as directory:
            snapshot = Path(directory) / _TEMPLATE_FILE
            snapshot.write_bytes(content)
            return ApprovedTemplateRegistry(load_approved_templates(snapshot))
    except OSError, ValueError, RecursionError:
        raise RenderError(f"invalid {_TEMPLATE_FILE}") from None


def _warmup_key(warmup: WarmupRequest) -> str:
    path = Path(warmup.body_path)
    key = path.name
    if (
        warmup.body_path != str(_MOUNT / key)
        or _KEY.fullmatch(key) is None
        or key in {_TEMPLATE_FILE, "."}
        or key.startswith("..")
    ):
        raise RenderError("warmup body_path must name a ConfigMap key under /etc/speechnexus")
    return key


def _check_tts_body(warmup: WarmupRequest, body: bytes) -> None:
    try:
        document = _parse_json(body.decode("utf-8"))
        if (
            warmup.content_type == "application/json"
            and isinstance(document, dict)
            and all(
                isinstance(document.get(field), str) and document[field].strip()
                for field in ("model", "input", "voice")
            )
            and re.fullmatch(NATIVE_SERVED_MODEL_PATTERN, document["model"])
            and document.get("task_type", "CustomVoice") == "CustomVoice"
        ):
            return
    except ValueError, RecursionError:
        pass
    raise RenderError("tts-realtime warmup must be CustomVoice JSON with model, input and voice")


def _check_asr_body(warmup: WarmupRequest, body: bytes) -> None:
    if asr_warmup_model(warmup.content_type, body) is None:
        raise RenderError("asr-realtime warmup must be a valid multipart form with model and file")


def _configmap(directory: int, required_pools: set[str], name: str) -> dict[str, Any]:
    content = _read_file(directory, _TEMPLATE_FILE, _CONFIGMAP_LIMIT)
    registry = _load_reviewed_templates(content)
    warmup_files: dict[str, bytes] = {}
    present_pools: set[str] = set()
    remaining = _CONFIGMAP_LIMIT - len(content)
    for template_id in sorted(registry.template_ids):
        template = registry.require(template_id)
        realtime_pools = template.allowed_pool_ids & _REALTIME_PATHS.keys()
        present_pools.update(realtime_pools)
        warmup = template.readiness.warmup
        for pool in sorted(realtime_pools):
            if template.engine_auth is not EngineAuthKind.VLLM_API_KEY_V1:
                raise RenderError(f"{template_id} for {pool} must use vllm_api_key_v1")
            if warmup is None or warmup.path != _REALTIME_PATHS[pool]:
                raise RenderError(f"{template_id} for {pool} must warm up {_REALTIME_PATHS[pool]}")
        if warmup is None:
            continue
        key = _warmup_key(warmup)
        if key not in warmup_files:
            warmup_files[key] = _read_file(directory, key, remaining)
            remaining -= len(warmup_files[key])
        body = warmup_files[key]
        if "sha256:" + hashlib.sha256(body).hexdigest() != warmup.body_sha256:
            raise RenderError(f"{key} does not match the approved digest")
        if "asr-realtime" in realtime_pools:
            _check_asr_body(warmup, body)
        if "tts-realtime" in realtime_pools:
            if dict(template.environment).get("VLLM_USE_V2_MODEL_RUNNER") != "1":
                raise RenderError(
                    f"{template_id} for tts-realtime must set VLLM_USE_V2_MODEL_RUNNER=1"
                )
            _check_tts_body(warmup, body)

    missing = required_pools - present_pools
    if missing:
        raise RenderError(f"approval bundle has no template for {', '.join(sorted(missing))}")
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": name, "namespace": "speechnexus"},
        "data": {_TEMPLATE_FILE: content.decode("utf-8")},
        "binaryData": {
            key: base64.b64encode(body).decode("ascii") for key, body in warmup_files.items()
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release-dir", required=True, type=Path)
    parser.add_argument("--lane", required=True, action="append", choices=("asr", "tts"))
    parser.add_argument("--node-id", default=EXISTING_CONTROLLER_NODE)
    args = parser.parse_args()
    try:
        name = _CONFIGMAP + resource_suffix(args.node_id)
    except ValueError as error:
        parser.error(str(error))
    try:
        directory = os.open(args.release_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        parser.error("--release-dir must be a readable directory")
    try:
        output = _configmap(directory, {f"{lane}-realtime" for lane in args.lane}, name)
    except RenderError as error:
        parser.error(str(error))
    finally:
        os.close(directory)
    print(json.dumps(output, indent=2))


if __name__ == "__main__":
    main()

"""Canonical digest of the template used to qualify a native engine."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from typing import Any

from speechnexus_node_controller.domain.templates import ApprovedRuntimeTemplate


def runtime_document_digest(value: object) -> str:
    encoded = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode()
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _normalize(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _normalize(item) for key, item in value.items()}
    if isinstance(value, (set, frozenset)):
        return sorted(_normalize(item) for item in value)
    if isinstance(value, (list, tuple)):
        return [_normalize(item) for item in value]
    return value


def template_digest(template: ApprovedRuntimeTemplate) -> str:
    document = asdict(template)
    if template.initial_cpu_limit_millicores is None:
        # An existing approval hashes the legacy shape.
        del document["initial_cpu_limit_millicores"]
    return runtime_document_digest(
        {"format": "speechnexus-template-v1", "template": _normalize(document)}
    )

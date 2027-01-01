"""RFC 8785 JCS canonical JSON digest and bounded RFC 1123 ConfigMap receipt naming (S2.2).

Reuses the pure-Python ``rfc8785`` wheel locked in ``uv.lock`` instead of
hand-rolling UTF-16 key ordering or number formatting, while normalizing every
``datetime`` and RFC 3339 timestamp string (``+00:00``, explicit offsets, ``Z``,
and 0..9 fractional digits) to canonical UTC microsecond ``YYYY-MM-DDTHH:MM:SS.ffffffZ``
before JCS serialization so SQLite/HTTP timestamp spelling drift never alters a digest.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Final, Literal

import rfc8785

ReceiptKind = Literal["ready-obs", "stop-receipt"]

APP_MANAGED_BY_LABEL: Final = "app.kubernetes.io/managed-by"
MANAGED_BY_CONTROLLER_VALUE: Final = "speechnexus-node-controller"
INSTANCE_HASH_LABEL: Final = "speechnexus.io/instance-hash"
RECEIPT_KIND_LABEL: Final = "speechnexus.io/receipt-kind"
RECEIPT_GENERATION_LABEL: Final = "speechnexus.io/generation"
RECEIPT_NODE_ID_LABEL: Final = "speechnexus.io/node-id"

SETTLED_AT_US_ANNOTATION: Final = "speechnexus.io/settled-at-us"
INTENT_ID_ANNOTATION: Final = "speechnexus.io/intent-id"
INSTANCE_GENERATION_ANNOTATION: Final = "speechnexus.io/instance-generation"
PREPARE_JCS_SHA256_ANNOTATION: Final = "speechnexus.io/prepare-jcs-sha256"
WARMUP_DEADLINE_US_ANNOTATION: Final = "speechnexus.io/warmup-deadline-us"
PREPARE_REQUEST_JCS_ANNOTATION: Final = "speechnexus.io/prepare-request-jcs"
BINDING_REVISION_ID_ANNOTATION: Final = "speechnexus.io/binding-revision-id"
STOP_CHECKPOINT_JCS_ANNOTATION: Final = "speechnexus.io/stop-checkpoint-jcs"
PAYLOAD_JCS_SHA256_ANNOTATION: Final = "speechnexus.io/payload-jcs-sha256"

SETTLED_RECEIPT_RETENTION_GENERATIONS: Final = 4
MAX_RFC1123_NAME_LENGTH: Final = 63

_RFC1123_SUBDOMAIN_LABEL: Final = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")
_RFC3339_TIMESTAMP: Final = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[Tt](\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?([Zz]|[+-]\d{2}:\d{2})$"
)
_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)


def datetime_to_unix_micros(value: datetime) -> int:
    """Convert an aware ``datetime`` to exact integer epoch microseconds without float drift."""
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp requires an explicit timezone offset")
    utc_value = value.astimezone(UTC)
    delta = utc_value - _EPOCH
    return ((delta.days * 86_400) + delta.seconds) * 1_000_000 + delta.microseconds


def normalize_utc_timestamp(value: datetime | str) -> str:
    """Normalize an aware ``datetime`` or RFC 3339 string to ``YYYY-MM-DDTHH:MM:SS.ffffffZ``."""
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timestamp requires an explicit timezone offset")
        return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    if not isinstance(value, str):
        raise ValueError("timestamp must be a datetime or RFC 3339 string")
    match = _RFC3339_TIMESTAMP.fullmatch(value)
    if match is None:
        raise ValueError(f"invalid RFC 3339 timestamp: {value!r}")
    date_part, time_part, fraction, offset_part = match.groups()
    micro_fraction = (fraction or "").ljust(6, "0")[:6]
    iso_offset = "+00:00" if offset_part in ("Z", "z") else offset_part
    parsed = datetime.fromisoformat(f"{date_part}T{time_part}.{micro_fraction}{iso_offset}")
    return parsed.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def is_rfc3339_timestamp_string(value: str) -> bool:
    """Return True when ``value`` is a strict RFC 3339 timestamp string."""
    match = _RFC3339_TIMESTAMP.fullmatch(value)
    if match is None:
        return False
    date_part, time_part, fraction, offset_part = match.groups()
    micro_fraction = (fraction or "").ljust(6, "0")[:6]
    iso_offset = "+00:00" if offset_part in ("Z", "z") else offset_part
    try:
        datetime.fromisoformat(f"{date_part}T{time_part}.{micro_fraction}{iso_offset}")
    except ValueError:
        return False
    return True


def canonicalize_for_jcs(value: Any) -> Any:
    """Recursively normalize timestamps prior to RFC 8785 JCS serialization."""
    if isinstance(value, datetime):
        return normalize_utc_timestamp(value)
    if isinstance(value, str):
        if is_rfc3339_timestamp_string(value):
            return normalize_utc_timestamp(value)
        return value
    if isinstance(value, Mapping):
        return {str(key): canonicalize_for_jcs(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [canonicalize_for_jcs(item) for item in value]
    return value


def canonical_json_bytes(payload: Any) -> bytes:
    """Serialize ``payload`` via locked ``rfc8785.dumps`` after UTC microsecond normalization."""
    normalized = canonicalize_for_jcs(payload)
    encoded: bytes = rfc8785.dumps(normalized)
    return encoded


def canonical_json_text(payload: Any) -> str:
    """UTF-8 text representation of ``canonical_json_bytes(payload)``."""
    return canonical_json_bytes(payload).decode("utf-8")


def canonical_json_sha256(payload: Any) -> str:
    """Compute ``sha256:<64hex>`` over RFC 8785 canonical JSON bytes."""
    return "sha256:" + hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def instance_slug12(instance_id: str) -> str:
    """Fold ``instance_id`` into a lowercase ``[a-z0-9-]`` prefix of at most 12 characters."""
    if not isinstance(instance_id, str) or not instance_id.strip():
        raise ValueError("instance_id must be a non-empty string")
    folded = re.sub(r"[^a-z0-9]+", "-", instance_id.lower()).strip("-")
    truncated = folded[:12].strip("-")
    return truncated or "inst"


def instance_sha12(instance_id: str) -> str:
    """First 12 lowercase hex digits of ``SHA-256(instance_id UTF-8)`` preventing collisions."""
    if not isinstance(instance_id, str) or not instance_id:
        raise ValueError("instance_id must be a non-empty string")
    return hashlib.sha256(instance_id.encode("utf-8")).hexdigest()[:12]


def receipt_configmap_name(
    kind: ReceiptKind,
    instance_id: str,
    instance_generation: int,
    *,
    obs_seq: int | None = None,
) -> str:
    """Construct bounded RFC 1123 ConfigMap name (<= 63 chars)."""
    if kind not in ("ready-obs", "stop-receipt"):
        raise ValueError(f"unsupported receipt kind: {kind!r}")
    if type(instance_generation) is not int or instance_generation < 1:
        raise ValueError("instance_generation must be a positive integer")
    resolved_seq = 1 if (kind == "ready-obs" and obs_seq is None) else obs_seq
    if resolved_seq is not None and (type(resolved_seq) is not int or resolved_seq < 1):
        raise ValueError("obs_seq must be a positive integer")

    slug12 = instance_slug12(instance_id)
    sha12 = instance_sha12(instance_id)
    suffix = f"-r{resolved_seq}" if resolved_seq is not None else ""
    name = f"sn-{kind}-{slug12}-{sha12}-g{instance_generation}{suffix}"
    if len(name) > MAX_RFC1123_NAME_LENGTH or _RFC1123_SUBDOMAIN_LABEL.fullmatch(name) is None:
        raise ValueError(
            f"receipt ConfigMap name {name!r} violates RFC 1123 <= {MAX_RFC1123_NAME_LENGTH} bound"
        )
    return name

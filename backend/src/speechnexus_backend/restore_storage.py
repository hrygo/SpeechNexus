"""Immutable object-store witness shared by the restore commands."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from minio import Minio


def storage_origin(url: str) -> tuple[str, str | None, int]:
    parsed = urlsplit(url)
    return parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)


def storage_namespace_digest(endpoint: str, bucket: str) -> str:
    """Identify the logical bucket independently of its credentials."""
    raw = json.dumps([*storage_origin(endpoint), bucket], separators=(",", ":")).encode()
    return "sha256:" + hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True, slots=True)
class StorageWitness:
    """An immutable object recorded independently with a storage backup."""

    object_key: str = field(repr=False)
    version_id: str = field(repr=False)
    bytes: int
    sha256: str

    def __post_init__(self) -> None:
        if (
            not isinstance(self.object_key, str)
            or not self.object_key
            or not self.object_key.isprintable()
            or len(self.object_key.encode()) > 1024
            or not isinstance(self.version_id, str)
            or not self.version_id
            or not self.version_id.isprintable()
            or self.version_id == "null"
            or len(self.version_id.encode()) > 1024
            or type(self.bytes) is not int
            or not 1 <= self.bytes <= 64 * 1024
            or not isinstance(self.sha256, str)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", self.sha256)
        ):
            raise ValueError("Invalid pinned backup witness")


def load_storage_witness(path: Path) -> StorageWitness:
    with path.open("rb") as stream:
        payload = stream.read(16 * 1024 + 1)
    if len(payload) > 16 * 1024:
        raise ValueError("Backup witness record is too large")
    return StorageWitness(**json.loads(payload))


def storage_witness_matches(client: Minio, bucket: str, witness: StorageWitness) -> bool:
    try:
        response = client.get_object(bucket, witness.object_key, version_id=witness.version_id)
        try:
            if (
                response.status != 200
                or response.headers.get("x-amz-version-id") != witness.version_id
                or response.headers.get("content-length") != str(witness.bytes)
            ):
                return False
            payload = response.read(witness.bytes + 1, decode_content=False)
            digest = "sha256:" + hashlib.sha256(payload).hexdigest()
            return len(payload) == witness.bytes and digest == witness.sha256
        finally:
            response.close()
            response.release_conn()
    except Exception:
        # A missing or unreadable witness supplies no positive storage evidence.
        return False

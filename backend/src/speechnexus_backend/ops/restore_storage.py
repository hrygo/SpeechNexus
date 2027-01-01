"""Immutable object-store witness shared by the restore commands."""

from __future__ import annotations

from speechnexus_backend.runtimes.storage_witness import (
    StorageWitness,
    load_storage_witness,
    storage_namespace_digest,
    storage_origin,
    storage_witness_matches,
)

__all__ = [
    "StorageWitness",
    "load_storage_witness",
    "storage_namespace_digest",
    "storage_origin",
    "storage_witness_matches",
]

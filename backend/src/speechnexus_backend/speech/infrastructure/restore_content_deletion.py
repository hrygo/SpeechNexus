"""Verify restored Speech state and replay individual pinned object deletions."""

from __future__ import annotations

import argparse
import json
import sys
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from speechnexus_backend.ops.restore_storage import load_storage_witness
from speechnexus_backend.ops.restore_support import (
    RestoreError,
)
from speechnexus_backend.ops.restore_support import (
    RestorePoint as _RestorePoint,
)
from speechnexus_backend.ops.restore_support import (
    read_source_record as _read_source_record,
)
from speechnexus_backend.ops.restore_support import (
    restore_env as _env,
)
from speechnexus_backend.ops.restore_support import (
    verified_database as _verified_database,
)
from speechnexus_backend.speech.domain.artifacts import ArtifactError, ArtifactRecord
from speechnexus_backend.speech.domain.assets import (
    DIGEST,
    AssetError,
    AssetRecord,
    VerifiedObject,
    hash_bytes,
    identifier,
)
from speechnexus_backend.speech.infrastructure.artifacts_minio import MinioArtifactRemoval
from speechnexus_backend.speech.infrastructure.artifacts_postgres import _artifact
from speechnexus_backend.speech.infrastructure.assets_minio import (
    MinioAssetObjects,
    StorageWitness,
    storage_namespace_digest,
)
from speechnexus_backend.speech.infrastructure.assets_postgres import _asset
from speechnexus_backend.speech.infrastructure.claim_bucket_schema import CLAIM_BUCKET_TABLE
from speechnexus_portable_sql.psycopg_driver import PortableConnection
from speechnexus_portable_sql.vendor import psycopg

_ACCEPTED_PLAN = """
    SELECT l.target_id, l.target_revision, l.content_ledger_id, p.target_digest, p.content_snapshot,
        l.status, l.cleanup_state, l.completed_at
    FROM speech_deletion_ledger AS l
    JOIN speech_deletion_plans AS p ON p.id = l.plan_id AND p.workspace_id = l.workspace_id
        AND p.target_owner = l.target_owner AND p.target_kind = l.target_kind
        AND p.target_id = l.target_id AND p.target_revision = l.target_revision
        AND p.plan_revision = l.plan_revision AND p.plan_digest = l.plan_digest
    WHERE l.id = ? AND l.workspace_id = ? AND l.plan_digest = ?
        AND l.target_owner = 'speech' AND l.target_kind = ?
"""
_BATCH_RECEIPTS = """
    SELECT l.target_kind, l.id, l.workspace_id, l.plan_digest,
        l.status, l.cleanup_state, l.completed_at, l.content_ledger_id, l.purge_claimed_at, l.error
    FROM speech_deletion_ledger AS l
    WHERE l.target_owner = 'speech' AND l.target_kind IN ('asset', 'artifact')
    ORDER BY l.id
"""
_ARTIFACT = """
    SELECT artifact_id, workspace_id, artifact_kind, artifact_state, media_type, bytes, sha256,
        receipt_id, source_operation_id, created_at_us, expires_at_us, object_key,
        storage_version_id, deleted_at_us
    FROM speech_artifacts
    WHERE artifact_id = ? AND workspace_id = ? AND sha256 = ?
        AND artifact_state = 'deleted' AND deleted_at_us IS NOT NULL
"""
_ASSET = """
    SELECT a.asset_id, a.workspace_id, a.purpose, a.asset_state, a.upload_phase, a.bytes, a.sha256,
        a.request_digest, a.object_key, a.media_type, a.duration_ms, a.sample_rate_hz, a.channels,
        a.created_at_us, a.expires_at_us, a.writer_id, a.error_code, a.version,
        o.storage_version_id
    FROM speech_assets AS a
    JOIN speech_content_deletions AS c ON c.asset_id = a.asset_id AND c.sha256 = a.sha256
    JOIN speech_asset_objects AS o ON o.asset_id = a.asset_id AND o.writer_id = a.writer_id
        AND o.storage_version_id = c.storage_version_id
    WHERE a.asset_id = ? AND a.workspace_id = ? AND a.sha256 = ? AND c.ledger_id = ?
        AND a.asset_state = 'deleted' AND a.upload_phase = 'settled'
        AND c.deletion_state = 'complete' AND c.completed_at_us IS NOT NULL
"""
_STORAGE_NAMESPACE = "SELECT namespace_digest FROM speech_asset_storage_authority"
_RECORD_FORMAT = "speech-object-deletion-ledger-v1"
_FENCING_RECORD_FORMAT = "speech-fencing-state-v1"
_FENCING_READS = {
    "resource_pools": """
        SELECT pool_id, owner_id, fencing_token, owner_expires_at_us, owner_state, version
        FROM resource_pools ORDER BY pool_id
    """,
    "gateway_fencing_barriers": """
        SELECT gateway_id, pool_id, min_fencing_token, sealed_evidence_digest, version
        FROM gateway_fencing_barriers ORDER BY pool_id, gateway_id
    """,
    "runtime_instance_heads": """
        SELECT instance_id, current_generation, generation_high_water,
            current_prepare_intent_id, current_stop_intent_id, version
        FROM runtime_instance_heads ORDER BY instance_id
    """,
    "engine_instances": """
        SELECT instance_id, instance_generation, pool_id, host_node_id, gateway_id,
            last_fencing_token, instance_state, version
        FROM engine_instances ORDER BY instance_id, instance_generation
    """,
    CLAIM_BUCKET_TABLE: """
        SELECT bucket_no, claim_owner_id, version, lease_until
        FROM coordination_claim_buckets ORDER BY bucket_no
    """,
}

type _Content = ArtifactRecord | tuple[AssetRecord, VerifiedObject]


@dataclass(frozen=True, slots=True)
class _Receipt:
    kind: str
    deletion_id: str
    workspace_id: str
    plan_digest: str


type _ConfirmedDeletion = tuple[_Receipt, _Content]


def _completed(row: dict[str, Any]) -> bool:
    return (
        row["status"] == "succeeded"
        and row["cleanup_state"] == "complete"
        and row["completed_at"] is not None
    )


def _blocked_before_purge(row: dict[str, Any]) -> bool:
    error = row["error"]
    return (
        row["status"] == "blocked"
        and row["cleanup_state"] == "pending"
        and row["completed_at"] is None
        and row["content_ledger_id"] is None
        and row["purge_claimed_at"] is None
        and isinstance(error, dict)
        and error.get("code") == "deletion_target_in_use"
    )


def _storage_witness() -> StorageWitness:
    path = Path(_env("SPEECHNEXUS_RESTORE_STORAGE_WITNESS"))
    try:
        return load_storage_witness(path)
    except OSError, TypeError, ValueError:
        raise RestoreError("Unable to read a pinned object witness from the backup") from None


def _require_storage_witness(
    objects: MinioArtifactRemoval | MinioAssetObjects,
    witness: StorageWitness,
) -> None:
    if not objects.matches_restore_witness(witness):
        raise RestoreError("Restore storage does not prove the pinned backup witness")


def _confirmed_artifact(
    connection: PortableConnection, workspace_id: str, plan: dict[str, Any]
) -> ArtifactRecord:
    row = connection.execute(
        _ARTIFACT, (plan["target_id"], workspace_id, plan["target_digest"])
    ).fetchone()
    if row is None or plan["target_revision"] != "1":
        raise RestoreError("Restore database has no matching completed Artifact deletion")
    snapshot = plan["content_snapshot"]
    fields = (
        "artifact_id",
        "workspace_id",
        "artifact_kind",
        "media_type",
        "bytes",
        "sha256",
        "object_key",
        "storage_version_id",
    )
    if not isinstance(snapshot, dict) or any(snapshot.get(key) != row[key] for key in fields):
        raise RestoreError("Artifact tombstone disagrees with the confirmed object pin")
    return _artifact(row)


def _confirmed_asset(
    connection: PortableConnection, workspace_id: str, plan: dict[str, Any]
) -> tuple[AssetRecord, VerifiedObject]:
    row = connection.execute(
        _ASSET, (plan["target_id"], workspace_id, plan["target_digest"], plan["content_ledger_id"])
    ).fetchone()
    if row is None:
        raise RestoreError("Asset tombstone lacks a completed content ledger or storage identity")
    snapshot = plan["content_snapshot"]
    fields = ("asset_id", "workspace_id", "sha256", "object_key", "storage_version_id")
    if not isinstance(snapshot, dict) or any(snapshot.get(key) != row[key] for key in fields):
        raise RestoreError("Asset tombstone disagrees with the confirmed object pin")
    revision = snapshot.get("version")
    if (
        type(revision) is not int
        or str(revision) != plan["target_revision"]
        or not 1 <= revision < row["version"]
    ):
        raise RestoreError("Asset tombstone disagrees with the confirmed target revision")
    asset = _asset(row)
    verified = VerifiedObject(
        asset.asset_id,
        asset.object_key,
        row["storage_version_id"],
        asset.bytes,
        asset.sha256,
        row["writer_id"],
    )
    return asset, verified


def _confirmed_content(connection: PortableConnection, receipt: _Receipt) -> _Content:
    plan = connection.execute(
        _ACCEPTED_PLAN,
        (receipt.deletion_id, receipt.workspace_id, receipt.plan_digest, receipt.kind),
    ).fetchone()
    if plan is None or not _completed(plan):
        raise RestoreError(
            f"Restore database has no matching completed {receipt.kind.title()} deletion"
        )
    if receipt.kind == "asset":
        return _confirmed_asset(connection, receipt.workspace_id, plan)
    return _confirmed_artifact(connection, receipt.workspace_id, plan)


def _namespace(connection: PortableConnection) -> str:
    binding = connection.execute(_STORAGE_NAMESPACE).fetchone()
    if (
        binding is None
        or not isinstance(digest := binding["namespace_digest"], str)
        or not DIGEST.fullmatch(digest)
    ):
        raise RestoreError("Restore database lacks the confirmed Speech storage namespace")
    return digest


def _object_pin(content: _Content) -> tuple[str, str, int, str]:
    if isinstance(content, ArtifactRecord):
        return content.object_key, content.storage_version_id, content.bytes, content.sha256
    _, proof = content
    return proof.object_key, proof.version_id, proof.bytes, proof.sha256


def _content_id(content: _Content) -> str:
    return content.artifact_id if isinstance(content, ArtifactRecord) else content[0].asset_id


def _batch_snapshot(point: _RestorePoint) -> tuple[dict[str, Any], list[_ConfirmedDeletion]]:
    receipts: list[dict[str, str]] = []
    confirmed: list[_ConfirmedDeletion] = []
    with _verified_database(point) as connection:
        # As with pg_dump, refuse a policy-filtered view of the data.
        connection.execute("SET LOCAL row_security = off")
        namespace = _namespace(connection)
        for row in connection.execute(_BATCH_RECEIPTS).fetchall():
            if _blocked_before_purge(row):
                continue
            if not _completed(row):
                raise RestoreError(
                    f"Database has an unsettled Speech object deletion ({row['id']})"
                )
            receipt = _Receipt(
                row["target_kind"], row["id"], row["workspace_id"], row["plan_digest"]
            )
            content = _confirmed_content(connection, receipt)
            pin = json.dumps((_content_id(content), *_object_pin(content)), separators=(",", ":"))
            receipts.append({**asdict(receipt), "object_digest": hash_bytes(pin.encode())})
            confirmed.append((receipt, content))
    return {
        "format": _RECORD_FORMAT,
        "point": asdict(point),
        "namespace_digest": namespace,
        "receipts": receipts,
    }, confirmed


def _storage_config(kind: str, namespace: str) -> tuple[str, str, str, str]:
    prefix = f"SPEECHNEXUS_RESTORE_{kind.upper()}"
    endpoint = _env(f"{prefix}_ENDPOINT")
    bucket = _env(f"{prefix}_BUCKET")
    if storage_namespace_digest(endpoint, bucket) != namespace:
        raise RestoreError(f"Restore {kind.title()} storage disagrees with its database binding")
    return endpoint, bucket, _env(f"{prefix}_ACCESS_KEY"), _env(f"{prefix}_SECRET_KEY")


def _check_storage(confirmed: list[_ConfirmedDeletion], namespace: str, *, replay: bool) -> bool:
    artifacts = [(receipt, item) for receipt, item in confirmed if isinstance(item, ArtifactRecord)]
    assets = [
        (receipt, item) for receipt, item in confirmed if not isinstance(item, ArtifactRecord)
    ]
    artifact_config = _storage_config("artifact", namespace) if artifacts or not assets else None
    asset_config = _storage_config("asset", namespace) if assets else None
    witness = _storage_witness()
    for _, content in confirmed:
        key, version_id, _, _ = _object_pin(content)
        if (witness.object_key, witness.version_id) == (key, version_id):
            raise RestoreError("The backup witness must survive the deletion being checked")

    removed = False
    if artifact_config is not None:
        with closing(MinioArtifactRemoval(*artifact_config)) as artifact_objects:
            _require_storage_witness(artifact_objects, witness)
            for receipt, artifact in artifacts:
                if artifact_objects.verify_restored_version(artifact):
                    if not replay:
                        raise RestoreError(
                            "The deleted Artifact version is still present in the restore bucket "
                            f"({receipt.deletion_id})"
                        )
                    artifact_objects.delete_version(artifact)
                    removed = True
    if asset_config is not None:
        with closing(MinioAssetObjects(*asset_config)) as asset_objects:
            _require_storage_witness(asset_objects, witness)
            for receipt, (asset, proof) in assets:
                if asset_objects.verify_restored_version(asset, proof):
                    if not replay:
                        raise RestoreError(
                            "The deleted Asset version is still present in the restore bucket "
                            f"({receipt.deletion_id})"
                        )
                    asset_objects.delete_version(proof)
                    removed = True
    return removed


def _verify_batch(path: Path) -> dict[str, object]:
    source, point = _read_source_record(path, record_format=_RECORD_FORMAT, description="deletion")
    restored, confirmed = _batch_snapshot(point)
    if source != restored:
        raise RestoreError(
            "Restored deletion receipts or storage pins differ from the source record"
        )
    _check_storage(confirmed, restored["namespace_digest"], replay=False)
    return {
        "scope": "speech_asset_artifact",
        "verified_receipts": len(confirmed),
        "result": "verified_absent",
    }


def _format_fencing_value(value: object) -> str:
    # Keep the source-record representation independent of SQL casts and date formatting.
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        return value.isoformat(sep=" ", timespec="microseconds")
    raise TypeError("Unsupported fencing value")


def _fencing_snapshot(point: _RestorePoint) -> dict[str, Any]:
    witnesses: dict[str, dict[str, str | int]] = {}
    with _verified_database(point) as connection:
        # A filtered view cannot attest the complete restore state.
        connection.execute("SET LOCAL row_security = off")
        for table, statement in _FENCING_READS.items():
            rows = connection.execute(statement).fetchall()
            serialized = json.dumps(
                rows, sort_keys=True, separators=(",", ":"), default=_format_fencing_value
            )
            witnesses[table] = {"rows": len(rows), "sha256": hash_bytes(serialized.encode())}
    return {"format": _FENCING_RECORD_FORMAT, "point": asdict(point), "tables": witnesses}


def _verify_fencing(path: Path) -> dict[str, object]:
    source, point = _read_source_record(
        path, record_format=_FENCING_RECORD_FORMAT, description="fencing"
    )
    source_tables = source.get("tables")
    if (
        source.keys() != {"format", "point", "tables"}
        or not isinstance(source_tables, dict)
        or source_tables.keys() != _FENCING_READS.keys()
    ):
        raise RestoreError("Source fencing record does not cover the required Speech tables")
    restored_tables = _fencing_snapshot(point)["tables"]
    mismatches = [
        name for name, witness in restored_tables.items() if witness != source_tables[name]
    ]
    if mismatches:
        raise RestoreError(f"Restored Speech fencing state differs in {', '.join(mismatches)}")
    return {
        "scope": "speech_fencing",
        "verified_rows": {name: witness["rows"] for name, witness in restored_tables.items()},
        "result": "verified_match",
    }


def _add_point_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--schema", default="speech")
    parser.add_argument("--system-identifier", required=True)
    parser.add_argument("--timeline", type=int, required=True)
    parser.add_argument("--lsn", required=True)


def _parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Verify or replay one confirmed Speech deletion before opening a restored copy",
        epilog=(
            "For complete restore checks, pass --help to record-batch, verify-batch, "
            "record-fencing, or verify-fencing."
        ),
    )
    mode = argv[0] if argv else ""
    descriptions = {
        "verify-batch": "Verify the complete Speech Asset and Artifact deletion batch",
        "verify-fencing": "Verify restored Speech fencing and generation state",
        "record-batch": "Record the source Speech Asset and Artifact deletion batch",
        "record-fencing": "Record Speech fencing and generation state from the source",
    }
    if mode in descriptions:
        parser.description = descriptions[mode]
    if mode in ("verify-batch", "verify-fencing"):
        parser.add_argument("mode", choices=(mode,))
        parser.add_argument("--source-record", required=True, type=Path)
        return parser.parse_args(argv)
    if mode in ("record-batch", "record-fencing"):
        parser.add_argument("mode", choices=(mode,))
    else:
        parser.add_argument("mode", choices=("verify", "replay"))
        parser.add_argument("--kind", choices=("asset", "artifact"), default="artifact")
        parser.add_argument("--workspace-id", type=identifier, required=True)
        parser.add_argument("--deletion-id", type=identifier, required=True)
        parser.add_argument("--plan-digest", required=True)
    _add_point_arguments(parser)
    args = parser.parse_args(argv)
    if args.mode in ("verify", "replay") and not DIGEST.fullmatch(args.plan_digest):
        parser.error("invalid deletion plan digest")
    try:
        args.point = _RestorePoint(args.schema, args.system_identifier, args.timeline, args.lsn)
    except ValueError as error:
        parser.error(str(error))
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse(sys.argv[1:] if argv is None else argv)
    kind = args.kind.title() if args.mode in ("verify", "replay") else "Speech deletion batch"
    try:
        if args.mode == "record-batch":
            result, _ = _batch_snapshot(args.point)
        elif args.mode == "verify-batch":
            result = _verify_batch(args.source_record)
        elif args.mode == "record-fencing":
            result = _fencing_snapshot(args.point)
        elif args.mode == "verify-fencing":
            result = _verify_fencing(args.source_record)
        else:
            receipt = _Receipt(args.kind, args.deletion_id, args.workspace_id, args.plan_digest)
            with _verified_database(args.point) as connection:
                content = _confirmed_content(connection, receipt)
                namespace = _namespace(connection)
            removed = _check_storage([(receipt, content)], namespace, replay=args.mode == "replay")
            result = {
                "deletion_id": receipt.deletion_id,
                f"{receipt.kind}_id": _content_id(content),
                "result": "removed" if removed else "verified_absent",
            }
    except RestoreError as error:
        print(error, file=sys.stderr)
        return 1
    except (AssetError, ArtifactError) as error:
        print(f"Restored {kind} check failed ({error.code})", file=sys.stderr)
        return 1
    except psycopg.Error, TypeError, ValueError:
        print(
            "Unable to verify the restore database or object storage configuration",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

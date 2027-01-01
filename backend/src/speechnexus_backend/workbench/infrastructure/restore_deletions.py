"""Verify or replay Workbench object erasure against an independent recovery record."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sys
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path

from speechnexus_backend.ops.restore_storage import (
    StorageWitness,
    load_storage_witness,
    storage_namespace_digest,
)
from speechnexus_backend.ops.restore_support import (
    RestoreError,
    RestorePoint,
    read_source_record,
    restore_env,
    verified_database,
)
from speechnexus_backend.workbench.application.saved_assets import ObjectZoneUnavailableError
from speechnexus_backend.workbench.infrastructure.deletion_codec import canonical_bytes
from speechnexus_backend.workbench.infrastructure.minio_object_zone import MinioObjectZone
from speechnexus_backend.workbench.infrastructure.postgres_deletions import _PlanRow
from speechnexus_backend.workbench.infrastructure.postgres_owned_deletions import (
    accepted_project_prefixes,
)
from speechnexus_portable_sql.vendor import class_row, psycopg

_RECORD_FORMAT = "workbench-deletions-v1"
_STORAGE_ENV = "SPEECHNEXUS_RESTORE_WORKBENCH"
_RECEIPTS = """
    SELECT p.id, p.workspace_id, p.target_kind, p.target_id, p.target_revision,
        p.mode, p.created_at, p.expires_at, p.dependencies, p.plan_digest, p.content_snapshot,
        r.id AS deletion_id, r.workspace_id AS accepted_workspace_id,
        r.plan_digest AS accepted_plan_digest, l.id AS ledger_id,
        l.deleted, l.retained_independent_copies,
        COALESCE(o.completed_at = l.completed_at AND o.objects_erased_at IS NOT NULL,
            false) AS complete,
        (SELECT jsonb_agg(jsonb_build_array(t.resource_kind, t.resource_id,
                    CAST(t.resource_revision AS VARCHAR(19))))
            FROM resource_tombstones t WHERE t.deletion_id = r.id) AS tombstones,
        (SELECT jsonb_agg(jsonb_build_array(d.family, d.key_digest, d.intent_digest)
                    ORDER BY d.family, d.key_digest)
            FROM deletion_receipts d WHERE d.deletion_id = r.id OR d.plan_id = p.id) AS keys,
        (SELECT jsonb_agg(jsonb_build_array(e.operation, e.scope_id, e.key_digest, e.intent_digest)
                    ORDER BY e.operation, e.scope_id, e.key_digest)
            FROM erased_mutation_receipts e WHERE e.deletion_id = r.id) AS erased_keys
    FROM deletion_records r
    JOIN deletion_plans p ON p.id = r.plan_id
    LEFT JOIN deletion_outbox o ON o.deletion_id = r.id
    LEFT JOIN deletion_ledger l ON l.deletion_id = r.id
    ORDER BY r.id COLLATE "C"
"""
_REMAINS = """
    SELECT EXISTS (
        SELECT 1 FROM resource_tombstones t
        WHERE CASE t.resource_kind
            WHEN 'project' THEN EXISTS (SELECT 1 FROM projects WHERE id = t.resource_id)
            WHEN 'transcript' THEN EXISTS (SELECT 1 FROM transcripts WHERE id = t.resource_id)
            WHEN 'meeting' THEN EXISTS (SELECT 1 FROM meetings WHERE id = t.resource_id)
            WHEN 'audiobook' THEN EXISTS (SELECT 1 FROM books WHERE id = t.resource_id)
            WHEN 'saved_asset' THEN EXISTS (SELECT 1 FROM saved_assets WHERE id = t.resource_id)
            ELSE true END
    ) AS present
"""


@dataclass(frozen=True)
class _Receipt(_PlanRow):
    deletion_id: str
    accepted_workspace_id: str
    accepted_plan_digest: str
    ledger_id: str | None
    deleted: list[list[str]] | None
    retained_independent_copies: list[list[str]] | None
    complete: bool
    tombstones: list[list[str]] | None
    keys: list[list[str]] | None
    erased_keys: list[list[str]] | None


def _snapshot(point: RestorePoint) -> tuple[dict[str, object], tuple[str, ...]]:
    ledger = hashlib.sha256()
    prefixes: set[str] = set()
    with verified_database(point) as connection:
        connection.execute("SET LOCAL row_security = off")
        with connection.cursor(row_factory=class_row(_Receipt)) as cursor:
            cursor.execute(_RECEIPTS)
            rows: list[_Receipt] = cursor.fetchall()
        for receipt in rows:
            plan = receipt.domain()
            if not (
                receipt.complete
                and receipt.workspace_id == receipt.accepted_workspace_id
                and receipt.plan_digest == receipt.accepted_plan_digest
            ):
                raise RestoreError("Database has an unsettled or inconsistent Workbench deletion")
            targets = [
                [target.owner, target.kind, target.id, str(target.revision)]
                for target in plan.confirmed_targets
            ]
            if receipt.deleted != targets or sorted(receipt.tombstones or []) != sorted(
                target[1:] for target in targets
            ):
                raise RestoreError("Workbench deletion targets or tombstones differ from the plan")
            scope = (
                accepted_project_prefixes(plan.target.id, receipt.content_snapshot)
                if plan.target.kind == "project"
                else ()
            )
            prefixes.update(scope)
            pin = (
                receipt.deletion_id,
                receipt.workspace_id,
                receipt.plan_digest,
                receipt.ledger_id,
                targets,
                receipt.retained_independent_copies,
                receipt.keys,
                receipt.erased_keys,
                scope,
            )
            ledger.update(canonical_bytes(pin) + b"\n")
        remaining = connection.execute(_REMAINS).fetchone()
        if remaining is None or remaining["present"]:
            raise RestoreError("Restored Workbench database still contains confirmed deleted rows")
    return {"verified_receipts": len(rows), "ledger_digest": f"sha256:{ledger.hexdigest()}"}, tuple(
        sorted(prefixes)
    )


def _storage_config() -> tuple[MinioObjectZone, list[str]]:
    endpoint = restore_env(f"{_STORAGE_ENV}_ENDPOINT")
    bucket = restore_env(f"{_STORAGE_ENV}_BUCKET")
    prefix = restore_env(f"{_STORAGE_ENV}_PREFIX")
    return MinioObjectZone(
        endpoint,
        bucket,
        restore_env(f"{_STORAGE_ENV}_ACCESS_KEY"),
        restore_env(f"{_STORAGE_ENV}_SECRET_KEY"),
        prefix=prefix,
    ), [storage_namespace_digest(endpoint, bucket), prefix]


def _require_witness(zone: MinioObjectZone, prefix: str, witness: StorageWitness) -> None:
    if witness.object_key.startswith(prefix + "/"):
        raise RestoreError("Keep the backup witness outside the Workbench object prefix")
    if not zone.matches_restore_witness(witness):
        raise RestoreError("Restore storage does not prove the pinned Workbench backup witness")


async def _replay(zone: MinioObjectZone, prefixes: tuple[str, ...]) -> int:
    removed = 0
    for prefix in prefixes:
        removed += await zone.erase_prefix(prefix=prefix)
    return removed


def _record(point: RestorePoint) -> dict[str, object]:
    snapshot, _ = _snapshot(point)
    try:
        witness = load_storage_witness(Path(restore_env("SPEECHNEXUS_RESTORE_STORAGE_WITNESS")))
    except OSError, TypeError, ValueError:
        raise RestoreError("Unable to read the Workbench storage backup witness") from None
    zone, namespace = _storage_config()
    with closing(zone):
        _require_witness(zone, namespace[1], witness)
    return {
        "format": _RECORD_FORMAT,
        "point": asdict(point),
        "ledger": snapshot,
        "namespace": namespace,
        "witness": asdict(witness),
    }


def _check(path: Path, *, replay: bool) -> dict[str, object]:
    source, point = read_source_record(
        path, record_format=_RECORD_FORMAT, description="Workbench deletion"
    )
    if source.keys() != {"format", "point", "ledger", "namespace", "witness"}:
        raise RestoreError("Invalid Workbench deletion source record")
    snapshot, prefixes = _snapshot(point)
    if source["ledger"] != snapshot:
        raise RestoreError("Restored Workbench deletion receipts or scope differ from the source")
    witness = StorageWitness(**source["witness"])
    zone, namespace = _storage_config()
    with closing(zone):
        if source["namespace"] != namespace:
            raise RestoreError("Restore storage disagrees with the recorded Workbench namespace")
        _require_witness(zone, namespace[1], witness)
        removed = asyncio.run(_replay(zone, prefixes)) if replay else 0
        if any(zone.has_restored_versions(prefix=prefix) for prefix in prefixes):
            raise RestoreError("A confirmed Workbench deletion still has object versions")
    return {
        "scope": "workbench_deletions",
        "verified_receipts": snapshot["verified_receipts"],
        "verified_prefixes": len(prefixes),
        "removed_versions": removed,
        "result": "verified_absent",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    record = modes.add_parser("record", help="Save the source ledger and pinned backup witness")
    record.add_argument("--schema", default="workbench")
    record.add_argument("--system-identifier", required=True)
    record.add_argument("--timeline", type=int, required=True)
    record.add_argument("--lsn", required=True)
    for mode in ("verify", "replay"):
        modes.add_parser(mode).add_argument("--source-record", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        result = (
            _record(RestorePoint(args.schema, args.system_identifier, args.timeline, args.lsn))
            if args.mode == "record"
            else _check(args.source_record, replay=args.mode == "replay")
        )
    except RestoreError as error:
        print(error, file=sys.stderr)
        return 1
    except psycopg.Error, ObjectZoneUnavailableError, KeyError, TypeError, ValueError:
        print("Unable to verify the Workbench restore database or object storage", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())

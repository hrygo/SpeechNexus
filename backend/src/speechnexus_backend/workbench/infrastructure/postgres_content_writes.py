"""Short transactions fence each external object write before deletion can be accepted."""

import hashlib
import json
from dataclasses import dataclass
from uuid import uuid4

from speechnexus_backend.workbench.application.content_writes import ContentWrite
from speechnexus_backend.workbench.application.export_worker import (
    ExportCancelledError,
    ExportLeaseLostError,
)
from speechnexus_backend.workbench.application.versions import (
    IdempotencyConflictError,
    ResourceNotFoundError,
)
from speechnexus_backend.workbench.infrastructure.postgres_versions import (
    PostgresVersionUnitOfWork,
    VersionStoreError,
    _Session,
)
from speechnexus_portable_sql.vendor import Jsonb


@dataclass(frozen=True)
class _Pending:
    present: bool


async def pending_content_write(base: _Session, project_id: str) -> bool:
    row = await base._one(
        _Pending,
        "SELECT EXISTS(SELECT 1 FROM {s}.content_write_intents "
        "WHERE project_id=? AND state <> 'settled') AS present",
        (project_id,),
    )
    assert row is not None
    return row.present


@dataclass(frozen=True)
class _Write:
    id: str
    resource_id: str
    intent_digest: str
    state: str


@dataclass(frozen=True)
class _Export:
    project_id: str
    status: str
    claim_version: int
    attempt_no: int


@dataclass(frozen=True)
class _Changed:
    id: str


class PostgresContentWrites:
    def __init__(self, versions: PostgresVersionUnitOfWork) -> None:
        self._versions = versions

    async def reserve_asset(
        self,
        *,
        project_id: str,
        workspace_id: str,
        asset_id: str,
        source_artifact_id: str,
        source_receipt_id: str,
        display_name: str | None,
        key: str | None,
        intent_digest: str,
    ) -> ContentWrite:
        intent: dict[str, object] = {
            "workspace_id": workspace_id,
            "source_artifact_id": source_artifact_id,
            "source_receipt_id": source_receipt_id,
            "display_name": display_name,
        }
        async with self._versions.transaction() as base:
            assert isinstance(base, _Session)
            project = await base.get_project(project_id, for_update=True)
            if project is None or project.workspace_id != workspace_id:
                raise ResourceNotFoundError
            return await self._reserve(
                base, project_id, "saved_asset", asset_id, key, intent_digest, intent
            )

    async def reserve_export(
        self,
        *,
        export_id: str,
        artifact_id: str,
        claim_version: int | None = None,
        attempt_no: int | None = None,
    ) -> ContentWrite:
        async with self._versions.transaction() as base:
            assert isinstance(base, _Session)
            row = await base._one(
                _Export,
                "SELECT project_id,status,claim_version,attempt_no FROM {s}.export_jobs WHERE id=?",
                (export_id,),
            )
            if row is None or await base.get_project(row.project_id, for_update=True) is None:
                raise ResourceNotFoundError
            row = await base._one(
                _Export,
                "SELECT project_id,status,claim_version,attempt_no "
                "FROM {s}.export_jobs WHERE id=? FOR UPDATE",
                (export_id,),
            )
            if row is None:
                raise ResourceNotFoundError
            if (claim_version is not None and int(row.claim_version) != claim_version) or (
                attempt_no is not None and int(row.attempt_no) != attempt_no
            ):
                raise ExportLeaseLostError
            if row.status == "cancelling":
                raise ExportCancelledError
            if row.status != "running":
                raise VersionStoreError(failure=None, commit_unknown=True)
            intent: dict[str, object] = {"export_id": export_id, "artifact_id": artifact_id}
            if attempt_no is not None and attempt_no > 1:
                intent["attempt_no"] = attempt_no
            digest = hashlib.sha256(json.dumps(intent, sort_keys=True).encode()).hexdigest()
            reserve_key = (
                export_id
                if (attempt_no is None or attempt_no <= 1)
                else f"{export_id}:attempt:{attempt_no}"
            )
            return await self._reserve(
                base, row.project_id, "book_export", artifact_id, reserve_key, digest, intent
            )

    async def _reserve(
        self,
        base: _Session,
        project_id: str,
        kind: str,
        resource_id: str,
        key: str | None,
        digest: str,
        intent: dict[str, object],
    ) -> ContentWrite:
        key_digest = hashlib.sha256(key.encode()).hexdigest() if key is not None else None
        previous = (
            await base._one(
                _Write,
                "SELECT id,resource_id,intent_digest,state FROM {s}.content_write_intents "
                "WHERE project_id=? AND resource_kind=? AND key_digest=?",
                (project_id, kind, key_digest),
            )
            if key_digest is not None
            else None
        )
        token = uuid4().hex
        now = await base.now()
        if previous is not None:
            if previous.intent_digest != digest:
                raise IdempotencyConflictError
            # A reserved owner cannot send PUT until its token wins the writing CAS.
            # Writing/unknown owners must never be stolen based on time or a retry.
            if previous.state in {"writing", "unknown"}:
                raise VersionStoreError(failure=None, commit_unknown=True)
            await base._execute(
                "UPDATE {s}.content_write_intents SET token=?,intent=?,state='reserved',"
                "object_key=NULL,sha256=NULL,bytes=NULL,updated_at=? WHERE id=?",
                (token, Jsonb(intent), now, previous.id),
            )
            return ContentWrite(previous.id, project_id, previous.resource_id, token)
        identity = uuid4().hex
        await base._execute(
            "INSERT INTO {s}.content_write_intents "
            "(id,project_id,resource_kind,resource_id,token,key_digest,intent_digest,intent,"
            "state,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,'reserved',?,?)",
            (
                identity,
                project_id,
                kind,
                resource_id,
                token,
                key_digest,
                digest,
                Jsonb(intent),
                now,
                now,
            ),
        )
        return ContentWrite(identity, project_id, resource_id, token)

    async def writing(
        self, write: ContentWrite, *, object_key: str, sha256: str, size: int
    ) -> None:
        async with self._versions.transaction() as base:
            assert isinstance(base, _Session)
            if await base.get_project(write.project_id, for_update=True) is None:
                raise ResourceNotFoundError
            changed = await base._one(
                _Changed,
                "UPDATE {s}.content_write_intents SET state='writing',object_key=?,sha256=?,"
                "bytes=?,updated_at=? WHERE id=? AND token=? AND state='reserved' RETURNING id",
                (object_key, sha256, size, await base.now(), write.id, write.token),
            )
            if changed is None:
                raise VersionStoreError(failure=None, commit_unknown=True)

    async def settle(self, write: ContentWrite) -> None:
        await self._finish(write, unknown=False)

    async def unknown(self, write: ContentWrite) -> None:
        await self._finish(write, unknown=True)

    async def _finish(self, write: ContentWrite, *, unknown: bool) -> None:
        async with self._versions.transaction() as base:
            assert isinstance(base, _Session)
            await base._execute(
                "UPDATE {s}.content_write_intents SET state=?,"
                "intent=CASE WHEN ? THEN intent ELSE NULL END,updated_at=? "
                "WHERE id=? AND token=? AND state IN ('reserved','writing')",
                (
                    "unknown" if unknown else "settled",
                    unknown,
                    await base.now(),
                    write.id,
                    write.token,
                ),
            )

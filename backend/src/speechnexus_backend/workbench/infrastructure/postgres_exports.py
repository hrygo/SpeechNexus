"""Export job rows with their book scope, receipts, bucket locks, and lease fencing.

Cancelling is idempotent by state: repeating it reports no change instead of
inventing a second cancellation, and a finished export refuses to be cancelled.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import cast
from uuid import uuid4

from speechnexus_backend.workbench.application.downloads import DownloadContent, DownloadError
from speechnexus_backend.workbench.application.export_worker import (
    EXPORT_LEASE_TTL_SECONDS,
    EXPORT_MAX_ATTEMPTS,
    ExportClaimBatch,
    ExportLeaseClaim,
    ExportLeaseLostError,
)
from speechnexus_backend.workbench.application.exports import ExportJobStore
from speechnexus_backend.workbench.application.versions import (
    IdempotencyConflictError,
    ResourceNotFoundError,
)
from speechnexus_backend.workbench.domain.exports import (
    ExportArtifact,
    ExportError,
    ExportFormat,
    ExportJob,
    ExportStatus,
)
from speechnexus_backend.workbench.domain.versions import (
    InvalidVersionChangeError,
    RevisionConflictError,
)
from speechnexus_backend.workbench.infrastructure.exports_schema import export_bucket_no
from speechnexus_backend.workbench.infrastructure.postgres_content_writes import (
    PostgresContentWrites,
)
from speechnexus_backend.workbench.infrastructure.postgres_versions import (
    PostgresVersionUnitOfWork,
    _Session,
)
from speechnexus_portable_sql.contract import ContractError, ListMarker
from speechnexus_portable_sql.keyed_lock import KEYED_LOCK_TABLE, lock_statements
from speechnexus_portable_sql.transaction import insert_if_absent_async
from speechnexus_portable_sql.vendor import Jsonb

_SELECT_EXPORT_BY_ID = """
    SELECT id, project_id, book_id, bucket_no, status, export_format, manifest_revision,
        progress_completed, progress_total, claim_owner_id, claim_version, claim_until,
        attempt_no, unit_ids, artifact, error, created_at, updated_at
    FROM {s}.export_jobs WHERE id = ?
"""

_SELECT_EXPORT_BY_ID_FOR_UPDATE = """
    SELECT id, project_id, book_id, bucket_no, status, export_format, manifest_revision,
        progress_completed, progress_total, claim_owner_id, claim_version, claim_until,
        attempt_no, unit_ids, artifact, error, created_at, updated_at
    FROM {s}.export_jobs WHERE id = ? FOR UPDATE
"""

_SELECT_QUEUED_EXPORTS = """
    SELECT id, project_id, book_id, bucket_no, status, export_format, manifest_revision,
        progress_completed, progress_total, claim_owner_id, claim_version, claim_until,
        attempt_no, unit_ids, artifact, error, created_at, updated_at
    FROM {s}.export_jobs
    WHERE status = 'queued'
    ORDER BY created_at, id
"""

_SELECT_CLAIMABLE_EXPORTS = """
    SELECT id, project_id, book_id, bucket_no, status, export_format, manifest_revision,
        progress_completed, progress_total, claim_owner_id, claim_version, claim_until,
        attempt_no, unit_ids, artifact, error, created_at, updated_at
    FROM {s}.export_jobs
    WHERE status = 'queued'
        OR (status = 'running' AND claim_until <= ?)
        OR (status = 'cancelling' AND (claim_until IS NULL OR claim_until <= ?))
    ORDER BY created_at, id
"""


@dataclass(frozen=True)
class _ScopeRow:
    project_id: str
    casting_revision: Decimal
    units: int


@dataclass(frozen=True)
class _ExportRow:
    id: str
    project_id: str
    book_id: str
    bucket_no: int
    status: str
    export_format: str
    manifest_revision: Decimal
    progress_completed: int
    progress_total: int
    claim_owner_id: str | None
    claim_version: int
    claim_until: datetime | None
    attempt_no: int
    unit_ids: list[str] | None
    artifact: dict[str, object] | None
    error: dict[str, object] | None
    created_at: datetime
    updated_at: datetime

    def failure(self) -> ExportError | None:
        if self.error is None:
            return None
        code, message, retryable = (
            self.error.get("code"),
            self.error.get("message"),
            self.error.get("retryable"),
        )
        if (
            not isinstance(code, str)
            or not isinstance(message, str)
            or not isinstance(retryable, bool)
        ):
            raise ValueError("invalid stored export error")
        return ExportError(code, message, retryable)

    def published(self) -> ExportArtifact | None:
        if self.artifact is None:
            return None
        stored = self.artifact
        ident, export_id = stored.get("id"), stored.get("export_id")
        revision, media_type = stored.get("manifest_revision"), stored.get("media_type")
        size, digest, created = (
            stored.get("bytes"),
            stored.get("sha256"),
            stored.get("created_at"),
        )
        if (
            not isinstance(ident, str)
            or not isinstance(export_id, str)
            or not isinstance(revision, int)
            or not isinstance(media_type, str)
            or not isinstance(size, int)
            or not isinstance(digest, str)
            or not isinstance(created, str)
        ):
            raise ValueError("invalid stored export artifact")
        return ExportArtifact(
            id=ident,
            export_id=export_id,
            manifest_revision=revision,
            media_type=media_type,
            bytes=size,
            sha256=digest,
            created_at=datetime.fromisoformat(created),
        )

    def domain(self) -> ExportJob:
        return ExportJob(
            id=self.id,
            book_id=self.book_id,
            status=cast(ExportStatus, self.status),
            format=cast(ExportFormat, self.export_format),
            manifest_revision=int(self.manifest_revision),
            progress_completed=int(self.progress_completed),
            progress_total=int(self.progress_total),
            created_at=self.created_at,
            updated_at=self.updated_at,
            artifact=self.published(),
            error=self.failure(),
        )


@dataclass(frozen=True)
class _ReceiptRow:
    intent_digest: str
    export_id: str


def _digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


def _artifact_json(value: ExportArtifact) -> dict[str, object]:
    return {
        "id": value.id,
        "export_id": value.export_id,
        "manifest_revision": value.manifest_revision,
        "media_type": value.media_type,
        "bytes": value.bytes,
        "sha256": value.sha256,
        "created_at": value.created_at.isoformat(),
    }


def _error_json(value: ExportError, *, attempt_no: int | None = None) -> dict[str, object]:
    payload: dict[str, object] = {
        "code": value.code,
        "message": value.message,
        "retryable": value.retryable,
    }
    if attempt_no is not None:
        payload["attempt_no"] = int(attempt_no)
    return payload


def _lease_exhausted_error(attempt_no: int) -> tuple[ExportError, dict[str, object]]:
    domain_err = ExportError(
        code="export_lease_attempts_exhausted",
        message=(
            f"export lease exceeded max_attempts={EXPORT_MAX_ATTEMPTS} (attempt_no={attempt_no})"
        ),
        retryable=False,
    )
    return domain_err, _error_json(domain_err, attempt_no=attempt_no)


class PostgresExports(ExportJobStore):
    def __init__(self, versions: PostgresVersionUnitOfWork) -> None:
        self._versions = versions
        self.content_writes = PostgresContentWrites(versions)

    async def _lock_bucket(self, base: _Session, bucket_no: int) -> None:
        """Acquire workbench.keyed_locks(bucket_no) FOR UPDATE via keyed_lock template."""
        insert_statement, lock_statement = lock_statements(
            base._schema_name, table=KEYED_LOCK_TABLE
        )
        bucket = Decimal(int(bucket_no))
        cursor = base._connection.cursor()
        try:
            await insert_if_absent_async(cursor, insert_statement, (bucket,))
            await cursor.execute(lock_statement, (bucket,))
            if len(await cursor.fetchall()) != 1:
                raise ContractError(f"{KEYED_LOCK_TABLE} row {bucket} disappeared before lock")
        finally:
            await cursor.close()

    async def _scope(self, base: _Session, book_id: str) -> _ScopeRow | None:
        return await base._one(
            _ScopeRow,
            """
            SELECT b.project_id, b.casting_revision,
                (SELECT count(*) FROM {s}.render_units u WHERE u.book_id = b.id) AS units
            FROM {s}.books b WHERE b.id = ?
        """,
            (book_id,),
        )

    async def _project(
        self, base: _Session, project_id: str, workspace_id: str, *, lock: bool
    ) -> None:
        project = await base.get_project(project_id, for_update=lock)
        if project is None or project.workspace_id != workspace_id:
            raise ResourceNotFoundError

    async def _row(
        self, base: _Session, export_id: str, *, lock: bool = False
    ) -> _ExportRow | None:
        query = _SELECT_EXPORT_BY_ID_FOR_UPDATE if lock else _SELECT_EXPORT_BY_ID
        return await base._one(_ExportRow, query, (export_id,))

    async def _receipt(self, base: _Session, scope_id: str, key_digest: str) -> _ReceiptRow | None:
        return await base._one(
            _ReceiptRow,
            """
            SELECT intent_digest, export_id FROM {s}.export_job_receipts
            WHERE scope_id = ? AND key_digest = ?
        """,
            (scope_id, key_digest),
        )

    async def _selected(self, base: _Session, book_id: str, unit_ids: list[str]) -> int:
        row = await base._one(
            _ScopeRow,
            """
            SELECT b.project_id, b.casting_revision,
                (SELECT count(*) FROM {s}.render_units u
                    WHERE u.book_id = b.id AND u.id IN (?)) AS units
            FROM {s}.books b WHERE b.id = ?
        """,
            (ListMarker(list(unit_ids)), book_id),
        )
        if row is None or int(row.units) != len(unit_ids):
            # An export may only name units of the book it pins.
            raise ResourceNotFoundError
        return len(unit_ids)

    async def create_export(
        self,
        *,
        workspace_id: str,
        book_id: str,
        export_format: str,
        expected_casting_revision: int,
        unit_ids: list[str] | None,
        key: str | None,
    ) -> ExportJob:
        async with self._versions.transaction() as base:
            assert isinstance(base, _Session)
            scope = await self._scope(base, book_id)
            if scope is None:
                raise ResourceNotFoundError
            await self._project(base, scope.project_id, workspace_id, lock=True)
            if int(scope.casting_revision) != expected_casting_revision:
                # The caller asked to export a manifest that is no longer current.
                raise RevisionConflictError(expected_casting_revision, int(scope.casting_revision))
            digest, intent = (
                (None, "")
                if key is None
                else (
                    hashlib.sha256(key.encode("utf-8")).hexdigest(),
                    _digest(
                        [
                            "export.create",
                            scope.project_id,
                            book_id,
                            export_format,
                            expected_casting_revision,
                            None if unit_ids is None else sorted(unit_ids),
                        ]
                    ),
                )
            )
            if digest is not None:
                stored = await self._receipt(base, scope.project_id, digest)
                if stored is not None:
                    if stored.intent_digest != intent:
                        raise IdempotencyConflictError
                    previous = await self._row(base, stored.export_id)
                    if previous is None:
                        raise ResourceNotFoundError
                    return previous.domain()
            if unit_ids is None:
                total = int(scope.units)
                if total < 1:
                    raise InvalidVersionChangeError("empty workbench export")
                selection: list[str] | None = None
            else:
                total = await self._selected(base, book_id, unit_ids)
                selection = list(unit_ids)
            now = await base.now()
            export = ExportJob.create(
                export_id=uuid4().hex,
                book_id=book_id,
                export_format=export_format,
                manifest_revision=int(scope.casting_revision),
                progress_total=total,
                now=now,
            )
            bucket_no = export_bucket_no(export.id)
            await base._execute(
                """
                INSERT INTO {s}.export_jobs (
                    id, project_id, book_id, bucket_no, status, export_format, manifest_revision,
                    progress_completed, progress_total, claim_owner_id, claim_version, claim_until,
                    attempt_no, unit_ids, artifact, error, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, NULL, 0, ?, NULL, NULL, ?, ?)
            """,
                (
                    export.id,
                    scope.project_id,
                    book_id,
                    bucket_no,
                    export.status,
                    export.format,
                    export.manifest_revision,
                    export.progress_completed,
                    export.progress_total,
                    None if selection is None else Jsonb(selection),
                    now,
                    now,
                ),
            )
            if digest is not None:
                await base._execute(
                    """
                    INSERT INTO {s}.export_job_receipts
                        (scope_id, key_digest, intent_digest, export_id, created_at)
                    VALUES (?, ?, ?, ?, ?)
                """,
                    (scope.project_id, digest, intent, export.id, now),
                )
            return export

    async def get_export(self, *, export_id: str, workspace_id: str) -> ExportJob:
        async with self._versions.transaction() as base:
            assert isinstance(base, _Session)
            row = await self._row(base, export_id)
            if row is None:
                raise ResourceNotFoundError
            await self._project(base, row.project_id, workspace_id, lock=False)
            return row.domain()

    async def download_content(self, *, export_id: str, workspace_id: str) -> DownloadContent:
        async with self._versions.transaction() as base:
            assert isinstance(base, _Session)
            row = await self._row(base, export_id)
            if row is None:
                raise ResourceNotFoundError
            await self._project(base, row.project_id, workspace_id, lock=False)
            job = row.domain()
            if job.status == "expired":
                raise DownloadError("download_expired")
            if job.status != "succeeded":
                raise DownloadError("download_not_ready")
            assert job.artifact is not None
            return DownloadContent(
                f"{row.project_id}/exports/{job.id}/{job.artifact.id}",
                job.artifact.bytes,
                job.artifact.sha256,
            )

    async def cancel_export(self, *, export_id: str, workspace_id: str) -> tuple[ExportJob, bool]:
        async with self._versions.transaction() as base:
            assert isinstance(base, _Session)
            row = await self._row(base, export_id)
            if row is None:
                raise ResourceNotFoundError
            await self._lock_bucket(base, int(row.bucket_no))
            await self._project(base, row.project_id, workspace_id, lock=True)
            row = await self._row(base, export_id, lock=True)
            if row is None:
                raise ResourceNotFoundError
            current = row.domain()
            if current.status in {"cancelling", "cancelled"}:
                return current, False
            # A finished export refuses cancellation: the domain owns that rule.
            cancelled = current.request_cancel(now=await base.now())
            await base._execute(
                """
                UPDATE {s}.export_jobs SET status = ?, updated_at = ? WHERE id = ?
            """,
                (cancelled.status, cancelled.updated_at, export_id),
            )
            return cancelled, True

    async def _advance(
        self, export_id: str, move: Callable[[ExportJob, datetime], ExportJob]
    ) -> ExportJob:
        """Apply one domain transition to the locked row and persist its columns."""
        async with self._versions.transaction() as base:
            assert isinstance(base, _Session)
            row = await self._row(base, export_id)
            if row is None:
                raise ResourceNotFoundError
            await self._lock_bucket(base, int(row.bucket_no))
            if await base.get_project(row.project_id, for_update=True) is None:
                raise ResourceNotFoundError
            row = await self._row(base, export_id, lock=True)
            if row is None:
                raise ResourceNotFoundError
            advanced = move(row.domain(), await base.now())
            await base._execute(
                """
                UPDATE {s}.export_jobs SET status = ?, progress_completed = ?,
                    progress_total = ?, artifact = ?, error = ?, updated_at = ?
                WHERE id = ?
            """,
                (
                    advanced.status,
                    advanced.progress_completed,
                    advanced.progress_total,
                    None if advanced.artifact is None else Jsonb(_artifact_json(advanced.artifact)),
                    None if advanced.error is None else Jsonb(_error_json(advanced.error)),
                    advanced.updated_at,
                    export_id,
                ),
            )
            return advanced

    async def start_export(self, *, export_id: str) -> ExportJob:
        return await self._advance(export_id, lambda job, now: job.start(now=now))

    async def renew_export_lease(
        self,
        *,
        export_id: str,
        claim_owner_id: str,
        claim_version: int,
        attempt_no: int,
        lease_ttl_seconds: int = EXPORT_LEASE_TTL_SECONDS,
    ) -> datetime:
        """Extend claim_until by TTL while the active worker holds (claim_version, attempt_no)."""
        async with self._versions.transaction() as base:
            assert isinstance(base, _Session)
            row = await self._row(base, export_id)
            if row is None:
                raise ExportLeaseLostError
            await self._lock_bucket(base, int(row.bucket_no))
            if await base.get_project(row.project_id, for_update=True) is None:
                raise ExportLeaseLostError
            now = await base.now()
            new_until = now + timedelta(seconds=lease_ttl_seconds)
            changed = await base._execute_changed(
                """
                UPDATE {s}.export_jobs
                SET claim_until = ?, updated_at = ?
                WHERE id = ? AND status = 'running' AND claim_owner_id = ?
                    AND claim_version = ? AND attempt_no = ?
            """,
                (new_until, now, export_id, claim_owner_id, claim_version, attempt_no),
            )
            if changed == 0:
                raise ExportLeaseLostError
            return new_until

    async def record_export_progress(
        self,
        *,
        export_id: str,
        completed: int,
        claim_version: int | None = None,
        attempt_no: int | None = None,
        lease_ttl_seconds: int = EXPORT_LEASE_TTL_SECONDS,
    ) -> ExportJob:
        if claim_version is None and attempt_no is None:
            return await self._advance(
                export_id, lambda job, now: job.record_progress(completed=completed, now=now)
            )
        async with self._versions.transaction() as base:
            assert isinstance(base, _Session)
            row = await self._row(base, export_id)
            if row is None:
                raise ResourceNotFoundError
            await self._lock_bucket(base, int(row.bucket_no))
            if await base.get_project(row.project_id, for_update=True) is None:
                raise ResourceNotFoundError
            row = await self._row(base, export_id, lock=True)
            if row is None:
                raise ResourceNotFoundError
            if (claim_version is not None and int(row.claim_version) != claim_version) or (
                attempt_no is not None and int(row.attempt_no) != attempt_no
            ):
                raise ExportLeaseLostError
            now = await base.now()
            advanced = row.domain().record_progress(completed=completed, now=now)
            new_until = now + timedelta(seconds=lease_ttl_seconds)
            changed = await base._execute_changed(
                """
                UPDATE {s}.export_jobs
                SET progress_completed = ?, claim_until = ?, updated_at = ?
                WHERE id = ? AND status = 'running' AND claim_version = ? AND attempt_no = ?
            """,
                (
                    advanced.progress_completed,
                    new_until,
                    advanced.updated_at,
                    export_id,
                    int(row.claim_version) if claim_version is None else claim_version,
                    int(row.attempt_no) if attempt_no is None else attempt_no,
                ),
            )
            if changed == 0:
                raise ExportLeaseLostError
            return advanced

    async def complete_export(
        self,
        *,
        export_id: str,
        artifact: ExportArtifact,
        claim_version: int | None = None,
        attempt_no: int | None = None,
    ) -> ExportJob:
        if claim_version is None and attempt_no is None:
            return await self._advance(
                export_id, lambda job, now: job.complete(artifact=artifact, now=now)
            )
        async with self._versions.transaction() as base:
            assert isinstance(base, _Session)
            row = await self._row(base, export_id)
            if row is None:
                raise ResourceNotFoundError
            await self._lock_bucket(base, int(row.bucket_no))
            if await base.get_project(row.project_id, for_update=True) is None:
                raise ResourceNotFoundError
            row = await self._row(base, export_id, lock=True)
            if row is None:
                raise ResourceNotFoundError
            now = await base.now()
            expected_ver = int(row.claim_version) if claim_version is None else claim_version
            expected_att = int(row.attempt_no) if attempt_no is None else attempt_no
            if int(row.claim_version) != expected_ver or int(row.attempt_no) != expected_att:
                # Execute the CAS predicate directly so rowcount == 0 proves stale rejection.
                changed = await base._execute_changed(
                    """
                    UPDATE {s}.export_jobs
                    SET status = 'succeeded', artifact = ?, claim_owner_id = NULL,
                        claim_until = NULL, updated_at = ?
                    WHERE id = ? AND status = 'running' AND claim_version = ? AND attempt_no = ?
                """,
                    (
                        Jsonb(_artifact_json(artifact)),
                        now,
                        export_id,
                        expected_ver,
                        expected_att,
                    ),
                )
                assert changed == 0
                raise ExportLeaseLostError
            advanced = row.domain().complete(artifact=artifact, now=now)
            changed = await base._execute_changed(
                """
                UPDATE {s}.export_jobs
                SET status = ?, progress_completed = ?, progress_total = ?, artifact = ?,
                    error = NULL, claim_owner_id = NULL, claim_until = NULL, updated_at = ?
                WHERE id = ? AND status = 'running' AND claim_version = ? AND attempt_no = ?
            """,
                (
                    advanced.status,
                    advanced.progress_completed,
                    advanced.progress_total,
                    Jsonb(_artifact_json(artifact)),
                    advanced.updated_at,
                    export_id,
                    expected_ver,
                    expected_att,
                ),
            )
            if changed == 0:
                raise ExportLeaseLostError
            return advanced

    async def fail_export(
        self,
        *,
        export_id: str,
        error: ExportError,
        claim_version: int | None = None,
        attempt_no: int | None = None,
    ) -> ExportJob:
        if claim_version is None and attempt_no is None:
            return await self._advance(export_id, lambda job, now: job.fail(error=error, now=now))
        async with self._versions.transaction() as base:
            assert isinstance(base, _Session)
            row = await self._row(base, export_id)
            if row is None:
                raise ResourceNotFoundError
            await self._lock_bucket(base, int(row.bucket_no))
            if await base.get_project(row.project_id, for_update=True) is None:
                raise ResourceNotFoundError
            row = await self._row(base, export_id, lock=True)
            if row is None:
                raise ResourceNotFoundError
            expected_ver = int(row.claim_version) if claim_version is None else claim_version
            expected_att = int(row.attempt_no) if attempt_no is None else attempt_no
            if int(row.claim_version) != expected_ver or int(row.attempt_no) != expected_att:
                raise ExportLeaseLostError
            advanced = row.domain().fail(error=error, now=await base.now())
            changed = await base._execute_changed(
                """
                UPDATE {s}.export_jobs
                SET status = ?, error = ?, artifact = NULL, claim_owner_id = NULL,
                    claim_until = NULL, updated_at = ?
                WHERE id = ? AND status = 'running' AND claim_version = ? AND attempt_no = ?
            """,
                (
                    advanced.status,
                    Jsonb(_error_json(error, attempt_no=expected_att)),
                    advanced.updated_at,
                    export_id,
                    expected_ver,
                    expected_att,
                ),
            )
            if changed == 0:
                raise ExportLeaseLostError
            return advanced

    async def expire_export(self, *, export_id: str) -> ExportJob:
        return await self._advance(export_id, lambda job, now: job.expire(now=now))

    async def claim_export_leases(
        self,
        *,
        owner_id: str,
        limit: int,
        lease_ttl_seconds: int = EXPORT_LEASE_TTL_SECONDS,
    ) -> ExportClaimBatch:
        """Claim queued or expired-lease exports under workbench.keyed_locks(bucket_no)."""
        if type(limit) is not int or limit < 1:
            raise InvalidVersionChangeError("invalid workbench export claim")
        if not isinstance(owner_id, str) or not 1 <= len(owner_id) <= 128:
            raise InvalidVersionChangeError("invalid workbench export claim owner")
        async with self._versions.transaction() as base:
            assert isinstance(base, _Session)
            scan_now = await base.now()
            rows = await base._page(
                _ExportRow,
                _SELECT_CLAIMABLE_EXPORTS,
                (scan_now, scan_now),
                limit,
            )
            claimed: list[ExportLeaseClaim] = []
            terminal_ids: list[str] = []
            # Global lock order: keyed_locks(bucket_no) -> projects(project_id) -> export_jobs(id).
            for candidate in sorted(
                rows, key=lambda row: (int(row.bucket_no), row.project_id, row.id)
            ):
                await self._lock_bucket(base, int(candidate.bucket_no))
                if await base.get_project(candidate.project_id, for_update=True) is None:
                    continue
                row = await self._row(base, candidate.id, lock=True)
                if row is None:
                    continue
                now = await base.now()
                if row.status == "cancelling" and (
                    row.claim_until is None or row.claim_until <= now
                ):
                    settled = row.domain().settle_cancel(now=now)
                    changed = await base._execute_changed(
                        """
                        UPDATE {s}.export_jobs
                        SET status = ?, claim_owner_id = NULL, claim_until = NULL,
                            claim_version = ?, updated_at = ?
                        WHERE id = ? AND status = 'cancelling' AND claim_version = ?
                    """,
                        (
                            settled.status,
                            int(row.claim_version) + 1,
                            settled.updated_at,
                            row.id,
                            int(row.claim_version),
                        ),
                    )
                    if changed == 1:
                        terminal_ids.append(row.id)
                    continue

                eligible = row.status == "queued" or (
                    row.status == "running"
                    and row.claim_until is not None
                    and row.claim_until <= now
                )
                if not eligible:
                    continue

                if int(row.attempt_no) >= EXPORT_MAX_ATTEMPTS:
                    _, exhausted_payload = _lease_exhausted_error(int(row.attempt_no))
                    changed = await base._execute_changed(
                        """
                        UPDATE {s}.export_jobs
                        SET status = 'failed', error = ?, artifact = NULL,
                            claim_owner_id = NULL, claim_until = NULL,
                            claim_version = ?, updated_at = ?
                        WHERE id = ? AND claim_version = ?
                    """,
                        (
                            Jsonb(exhausted_payload),
                            int(row.claim_version) + 1,
                            now,
                            row.id,
                            int(row.claim_version),
                        ),
                    )
                    if changed == 1:
                        terminal_ids.append(row.id)
                    continue

                new_version = int(row.claim_version) + 1
                new_attempt = int(row.attempt_no) + 1
                claim_until = now + timedelta(seconds=lease_ttl_seconds)
                # When taking over an already-running row, reset progress_completed to 0 so
                # the new attempt reports monotonic progress from 1..progress_total cleanly.
                base_job = row.domain()
                if base_job.status == "queued":
                    running_job = base_job.start(now=now)
                else:
                    running_job = ExportJob(
                        id=base_job.id,
                        book_id=base_job.book_id,
                        status="running",
                        format=base_job.format,
                        manifest_revision=base_job.manifest_revision,
                        progress_completed=0,
                        progress_total=base_job.progress_total,
                        created_at=base_job.created_at,
                        updated_at=now,
                    )
                changed = await base._execute_changed(
                    """
                    UPDATE {s}.export_jobs
                    SET status = 'running', progress_completed = 0, claim_owner_id = ?,
                        claim_version = ?, claim_until = ?, attempt_no = ?, updated_at = ?
                    WHERE id = ? AND claim_version = ?
                """,
                    (
                        owner_id,
                        new_version,
                        claim_until,
                        new_attempt,
                        running_job.updated_at,
                        row.id,
                        int(row.claim_version),
                    ),
                )
                if changed == 1:
                    claimed.append(
                        ExportLeaseClaim(
                            job=running_job,
                            bucket_no=int(row.bucket_no),
                            claim_owner_id=owner_id,
                            claim_version=new_version,
                            claim_until=claim_until,
                            attempt_no=new_attempt,
                        )
                    )
            order = {row.id: index for index, row in enumerate(rows)}
            ordered_claims = tuple(sorted(claimed, key=lambda item: order[item.job.id]))
            return ExportClaimBatch(
                claimed=ordered_claims,
                terminal_export_ids=tuple(terminal_ids),
            )

    async def claim_queued_exports(self, *, limit: int) -> list[ExportJob]:
        """Claim up to `limit` queued exports for this worker, marking them running."""
        if type(limit) is not int or limit < 1:
            raise InvalidVersionChangeError("invalid workbench export claim")
        async with self._versions.transaction() as base:
            assert isinstance(base, _Session)
            rows = await base._page(_ExportRow, _SELECT_QUEUED_EXPORTS, (), limit)
            claimed: list[ExportJob] = []
            # All lifecycle changes share bucket -> project -> export lock order.
            for candidate in sorted(
                rows, key=lambda row: (int(row.bucket_no), row.project_id, row.id)
            ):
                await self._lock_bucket(base, int(candidate.bucket_no))
                if await base.get_project(candidate.project_id, for_update=True) is None:
                    continue
                row = await self._row(base, candidate.id, lock=True)
                if row is None or row.status != "queued":
                    continue
                now = await base.now()
                running = row.domain().start(now=now)
                claim_until = now + timedelta(seconds=EXPORT_LEASE_TTL_SECONDS)
                await base._execute(
                    """
                    UPDATE {s}.export_jobs
                    SET status = ?, claim_owner_id = 'legacy-queued-claim',
                        claim_version = ?, claim_until = ?, attempt_no = ?, updated_at = ?
                    WHERE id = ?
                """,
                    (
                        running.status,
                        int(row.claim_version) + 1,
                        claim_until,
                        int(row.attempt_no) + 1,
                        running.updated_at,
                        running.id,
                    ),
                )
                claimed.append(running)
            order = {row.id: index for index, row in enumerate(rows)}
            return sorted(claimed, key=lambda job: order[job.id])

    async def settle_cancel_export(
        self,
        *,
        export_id: str,
        claim_version: int | None = None,
        attempt_no: int | None = None,
    ) -> ExportJob:
        if claim_version is None and attempt_no is None:
            return await self._advance(export_id, lambda job, now: job.settle_cancel(now=now))
        async with self._versions.transaction() as base:
            assert isinstance(base, _Session)
            row = await self._row(base, export_id)
            if row is None:
                raise ResourceNotFoundError
            await self._lock_bucket(base, int(row.bucket_no))
            if await base.get_project(row.project_id, for_update=True) is None:
                raise ResourceNotFoundError
            row = await self._row(base, export_id, lock=True)
            if row is None:
                raise ResourceNotFoundError
            expected_ver = int(row.claim_version) if claim_version is None else claim_version
            expected_att = int(row.attempt_no) if attempt_no is None else attempt_no
            if int(row.claim_version) != expected_ver or int(row.attempt_no) != expected_att:
                raise ExportLeaseLostError
            advanced = row.domain().settle_cancel(now=await base.now())
            changed = await base._execute_changed(
                """
                UPDATE {s}.export_jobs
                SET status = ?, claim_owner_id = NULL, claim_until = NULL, updated_at = ?
                WHERE id = ? AND status = 'cancelling' AND claim_version = ? AND attempt_no = ?
            """,
                (
                    advanced.status,
                    advanced.updated_at,
                    export_id,
                    expected_ver,
                    expected_att,
                ),
            )
            if changed == 0:
                raise ExportLeaseLostError
            return advanced

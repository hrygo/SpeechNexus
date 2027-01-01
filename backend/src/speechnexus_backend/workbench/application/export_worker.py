"""Export worker: bucket-fenced lease claim, per-attempt staging, CAS publish & cleanup.

The producer assembles a fixed selection of saved audio; it must not invoke inference.
Without a producer and validator the worker is disabled and jobs stay queued:
an unconfigured deployment must never invent an artifact. Cancellation is cooperative:
the worker notices it at the next progress check, so an export is not stopped instantly.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import os
import socket
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from io import BytesIO
from typing import Any, Protocol
from uuid import uuid4

from speechnexus_backend.workbench.application.content_writes import ContentWrites
from speechnexus_backend.workbench.domain.exports import (
    ExportArtifact,
    ExportError,
    ExportJob,
    ExportStateConflictError,
)

EXPORT_MAX_ATTEMPTS = 3
EXPORT_LEASE_TTL_SECONDS = 300
EXPORT_HEARTBEAT_INTERVAL_SECONDS = 60

ReportProgress = Callable[[int], Awaitable[None]]

_log = logging.getLogger(__name__)


def _default_worker_owner_id() -> str:
    host = os.environ.get("HOSTNAME") or socket.gethostname() or "workbench-worker"
    cleaned = "".join(ch if ch.isalnum() or ch in "-_." else "-" for ch in host)[:80]
    return f"{cleaned}-{uuid4().hex[:8]}"


class ExportCancelledError(Exception):
    """Raised inside a producer when the export was cancelled while producing."""


class ExportLeaseLostError(Exception):
    """Raised when a worker's (claim_version, attempt_no) lease was superseded."""


@dataclass(frozen=True)
class ExportLeaseClaim:
    """One claimed or taken-over export lease fenced by (claim_version, attempt_no)."""

    job: ExportJob
    bucket_no: int
    claim_owner_id: str
    claim_version: int
    claim_until: datetime
    attempt_no: int


@dataclass(frozen=True)
class ExportClaimBatch:
    """Active claims plus export IDs converged directly to terminal state during scan."""

    claimed: tuple[ExportLeaseClaim, ...]
    terminal_export_ids: tuple[str, ...] = ()


class ObjectZone(Protocol):
    async def put(self, *, key: str, body: BytesIO, length: int) -> None: ...


class ExportProducer(Protocol):
    async def produce_export(self, job: ExportJob, *, report: ReportProgress) -> ProducedExport: ...


class ExportValidator(Protocol):
    async def validate_export(self, job: ExportJob, produced: ProducedExport) -> None: ...


class ExportWorkerStore(Protocol):
    @property
    def content_writes(self) -> ContentWrites: ...

    async def claim_queued_exports(self, *, limit: int) -> list[ExportJob]: ...

    async def record_export_progress(self, *, export_id: str, completed: int) -> ExportJob: ...

    async def complete_export(self, *, export_id: str, artifact: ExportArtifact) -> ExportJob: ...

    async def fail_export(self, *, export_id: str, error: ExportError) -> ExportJob: ...

    async def settle_cancel_export(self, *, export_id: str) -> ExportJob: ...


@dataclass(frozen=True)
class ProducedExport:
    """What a producer hands back: the bundle bytes and the type it really is."""

    content: bytes
    media_type: str


def staging_attempt_key(export_id: str, attempt_no: int) -> str:
    return f"staging/exports/{export_id}/attempt-{attempt_no}"


def staging_export_attempts_prefix(export_id: str) -> str:
    return f"staging/exports/{export_id}/attempt-"


def _accepts_lease_fence(method: Any) -> bool:
    try:
        params = inspect.signature(method).parameters
    except TypeError, ValueError:
        return False
    return "claim_version" in params or any(
        param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
    )


class ExportWorker:
    def __init__(
        self,
        store: ExportWorkerStore,
        zone: ObjectZone | None = None,
        producer: ExportProducer | None = None,
        validator: ExportValidator | None = None,
        *,
        owner_id: str | None = None,
        lease_ttl_seconds: int = EXPORT_LEASE_TTL_SECONDS,
        heartbeat_interval_seconds: float = EXPORT_HEARTBEAT_INTERVAL_SECONDS,
    ) -> None:
        self._store = store
        self._zone = zone
        self._producer = producer
        self._validator = validator
        self._owner_id = owner_id or _default_worker_owner_id()
        self._lease_ttl_seconds = lease_ttl_seconds
        self._heartbeat_interval_seconds = heartbeat_interval_seconds

    @property
    def owner_id(self) -> str:
        return self._owner_id

    @property
    def enabled(self) -> bool:
        return self._producer is not None and self._zone is not None and self._validator is not None

    def _supports_leases(self) -> bool:
        return callable(getattr(self._store, "claim_export_leases", None))

    async def _write_attempt_staging(self, export_id: str, attempt_no: int, content: bytes) -> None:
        if self._zone is None or attempt_no < 1:
            return
        put_staging = getattr(self._zone, "put_staging", None)
        if callable(put_staging):
            await put_staging(
                key=staging_attempt_key(export_id, attempt_no),
                body=BytesIO(content),
                length=len(content),
            )

    async def _cleanup_attempt_staging(self, export_id: str, attempt_no: int) -> None:
        if self._zone is None or attempt_no < 1:
            return
        delete_staging = getattr(self._zone, "delete_staging_prefix", None)
        if not callable(delete_staging):
            return
        try:
            await delete_staging(prefix=staging_attempt_key(export_id, attempt_no))
        except Exception:
            _log.warning("export attempt staging cleanup deferred to 72h lifecycle rule")

    async def _cleanup_all_staging(self, export_id: str) -> None:
        if self._zone is None:
            return
        delete_staging = getattr(self._zone, "delete_staging_prefix", None)
        if not callable(delete_staging):
            return
        try:
            await delete_staging(prefix=staging_export_attempts_prefix(export_id))
        except Exception:
            _log.warning("export terminal staging cleanup deferred to 72h lifecycle rule")

    async def expire_export(self, *, export_id: str) -> ExportJob:
        """Transition a succeeded export to expired and clean up staging/exports/<id>/attempt-*."""
        expire_fn = getattr(self._store, "expire_export", None)
        if not callable(expire_fn):
            raise RuntimeError("export store does not implement expire_export")
        expired: ExportJob = await expire_fn(export_id=export_id)
        await self._cleanup_all_staging(export_id)
        return expired

    async def _heartbeat_loop(self, claim: ExportLeaseClaim) -> None:
        renew_fn = getattr(self._store, "renew_export_lease", None)
        if not callable(renew_fn) or self._heartbeat_interval_seconds <= 0:
            return
        while True:
            await asyncio.sleep(self._heartbeat_interval_seconds)
            try:
                await renew_fn(
                    export_id=claim.job.id,
                    claim_owner_id=claim.claim_owner_id,
                    claim_version=claim.claim_version,
                    attempt_no=claim.attempt_no,
                    lease_ttl_seconds=self._lease_ttl_seconds,
                )
            except asyncio.CancelledError:
                raise
            except ExportLeaseLostError:
                return
            except Exception:
                _log.warning("export lease heartbeat renewal failed; CAS fence guards publication")

    async def _store_record_progress(
        self, export_id: str, completed: int, claim: ExportLeaseClaim | None
    ) -> ExportJob:
        method = self._store.record_export_progress
        if claim is None or not _accepts_lease_fence(method):
            return await method(export_id=export_id, completed=completed)
        store_any: Any = self._store
        return await store_any.record_export_progress(  # type: ignore[no-any-return]
            export_id=export_id,
            completed=completed,
            claim_version=claim.claim_version,
            attempt_no=claim.attempt_no,
            lease_ttl_seconds=self._lease_ttl_seconds,
        )

    async def _store_complete(
        self, export_id: str, artifact: ExportArtifact, claim: ExportLeaseClaim | None
    ) -> ExportJob:
        method = self._store.complete_export
        if claim is None or not _accepts_lease_fence(method):
            return await method(export_id=export_id, artifact=artifact)
        store_any: Any = self._store
        return await store_any.complete_export(  # type: ignore[no-any-return]
            export_id=export_id,
            artifact=artifact,
            claim_version=claim.claim_version,
            attempt_no=claim.attempt_no,
        )

    async def _store_fail(
        self, export_id: str, error: ExportError, claim: ExportLeaseClaim | None
    ) -> ExportJob:
        method = self._store.fail_export
        if claim is None or not _accepts_lease_fence(method):
            return await method(export_id=export_id, error=error)
        store_any: Any = self._store
        return await store_any.fail_export(  # type: ignore[no-any-return]
            export_id=export_id,
            error=error,
            claim_version=claim.claim_version,
            attempt_no=claim.attempt_no,
        )

    async def _store_settle_cancel(
        self, export_id: str, claim: ExportLeaseClaim | None
    ) -> ExportJob:
        method = self._store.settle_cancel_export
        if claim is None or not _accepts_lease_fence(method):
            return await method(export_id=export_id)
        store_any: Any = self._store
        return await store_any.settle_cancel_export(  # type: ignore[no-any-return]
            export_id=export_id,
            claim_version=claim.claim_version,
            attempt_no=claim.attempt_no,
        )

    async def run_once(self, *, limit: int = 4) -> int:
        """Return how many queued/expired-lease exports this call claimed and settled."""
        if not self.enabled:
            return 0
        assert self._producer is not None and self._zone is not None and self._validator is not None

        leased_mode = self._supports_leases()
        claims: list[tuple[ExportJob, ExportLeaseClaim | None]] = []
        settled_during_scan = 0
        if leased_mode:
            store_any: Any = self._store
            batch: ExportClaimBatch = await store_any.claim_export_leases(
                owner_id=self._owner_id,
                limit=limit,
                lease_ttl_seconds=self._lease_ttl_seconds,
            )
            for terminal_id in batch.terminal_export_ids:
                await self._cleanup_all_staging(terminal_id)
            settled_during_scan = len(batch.terminal_export_ids)
            claims = [(item.job, item) for item in batch.claimed]
        else:
            queued = await self._store.claim_queued_exports(limit=limit)
            claims = [(item, None) for item in queued]

        for job, claim in claims:
            heartbeat: asyncio.Task[None] | None = None
            if claim is not None:
                heartbeat = asyncio.create_task(self._heartbeat_loop(claim))
            try:
                try:
                    progress, produced = await self._produce(job, claim)
                    await self._validator.validate_export(progress, produced)
                    # Re-acknowledge only the already persisted count. This checks a
                    # cancellation accepted while decoding before reserving any write.
                    progress = await self._record_progress(
                        progress, progress.progress_completed, claim
                    )
                    artifact = await self._publish(progress, produced, claim)
                finally:
                    if heartbeat is not None:
                        heartbeat.cancel()
                        with suppress(asyncio.CancelledError):
                            await heartbeat
                        heartbeat = None
            except ExportLeaseLostError:
                if claim is not None:
                    await self._cleanup_attempt_staging(job.id, claim.attempt_no)
                continue
            except ExportCancelledError:
                try:
                    # The cancellation was requested while producing; settle it as asked.
                    await self._store_settle_cancel(job.id, claim)
                except ExportLeaseLostError:
                    if claim is not None:
                        await self._cleanup_attempt_staging(job.id, claim.attempt_no)
                    continue
                except ExportStateConflictError:
                    # A producer may only stop for a cancellation that really exists;
                    # aborting a live export is recorded as a failure, not as cancelled.
                    try:
                        await self._store_fail(
                            job.id,
                            ExportError("aborted", "export production was aborted", True),
                            claim,
                        )
                    except ExportLeaseLostError:
                        if claim is not None:
                            await self._cleanup_attempt_staging(job.id, claim.attempt_no)
                        continue
                await self._cleanup_all_staging(job.id)
                continue
            except Exception:
                # Only a stable, provider-free code reaches callers.
                try:
                    await self._store_fail(
                        job.id,
                        ExportError("unavailable", "export production failed", True),
                        claim,
                    )
                except ExportLeaseLostError:
                    if claim is not None:
                        await self._cleanup_attempt_staging(job.id, claim.attempt_no)
                    continue
                except ExportStateConflictError:
                    # A persisted cancellation can win while validation fails.
                    # Production/validation has stopped, so settle that request.
                    # Unknown failure commits still propagate without compensation.
                    try:
                        await self._store_settle_cancel(job.id, claim)
                    except ExportLeaseLostError:
                        if claim is not None:
                            await self._cleanup_attempt_staging(job.id, claim.attempt_no)
                        continue
                await self._cleanup_all_staging(job.id)
                continue

            # A completion reply may be lost after commit. Let the store's original
            # outcome remain authoritative instead of recording a compensating failure.
            try:
                await self._store_complete(job.id, artifact, claim)
            except ExportLeaseLostError:
                if claim is not None:
                    await self._cleanup_attempt_staging(job.id, claim.attempt_no)
                continue
            except ExportStateConflictError:
                # PUT is confirmed and the producer has stopped. Only a persisted
                # cancellation may settle here; unknown completion still propagates.
                try:
                    await self._store_settle_cancel(job.id, claim)
                except ExportLeaseLostError:
                    if claim is not None:
                        await self._cleanup_attempt_staging(job.id, claim.attempt_no)
                    continue
            await self._cleanup_all_staging(job.id)
        return len(claims) + settled_during_scan

    async def _produce(
        self, job: ExportJob, claim: ExportLeaseClaim | None
    ) -> tuple[ExportJob, ProducedExport]:
        assert self._producer is not None
        progress, reporting = job, True

        async def report(completed: int) -> None:
            nonlocal progress
            if not reporting:
                raise ValueError("export producer has finished reporting")
            progress = await self._record_progress(job, completed, claim)

        try:
            produced = await self._producer.produce_export(job, report=report)
        finally:
            reporting = False
        if progress.progress_completed != job.progress_total:
            raise ValueError("export production is incomplete")
        return progress, produced

    async def _record_progress(
        self, job: ExportJob, completed: int, claim: ExportLeaseClaim | None
    ) -> ExportJob:
        try:
            current = await self._store_record_progress(job.id, completed, claim)
        except ExportStateConflictError as error:
            raise ExportCancelledError from error
        if (
            current.id != job.id
            or current.book_id != job.book_id
            or current.manifest_revision != job.manifest_revision
            or current.format != job.format
            or current.progress_total != job.progress_total
            or current.status != "running"
            or current.progress_completed != completed
        ):
            raise ValueError("export progress acknowledgement does not match its intent")
        return current

    async def _publish(
        self,
        job: ExportJob,
        produced: ProducedExport,
        claim: ExportLeaseClaim | None,
    ) -> ExportArtifact:
        assert self._zone is not None
        artifact_id = uuid4().hex
        digest = "sha256:" + hashlib.sha256(produced.content).hexdigest()
        # Validate domain metadata before persisting any content: an empty or
        # malformed producer result is a failed export, never a published object.
        artifact = ExportArtifact(
            id=artifact_id,
            export_id=job.id,
            manifest_revision=job.manifest_revision,
            media_type=produced.media_type,
            bytes=len(produced.content),
            sha256=digest,
            created_at=datetime.now(UTC),
        )
        if claim is not None:
            await self._write_attempt_staging(job.id, claim.attempt_no, produced.content)
        writes = self._store.content_writes
        if claim is not None and _accepts_lease_fence(writes.reserve_export):
            write = await writes.reserve_export(
                export_id=job.id,
                artifact_id=artifact_id,
                claim_version=claim.claim_version,
                attempt_no=claim.attempt_no,
            )
        else:
            write = await writes.reserve_export(
                export_id=job.id,
                artifact_id=artifact_id,
            )
        key = f"{write.project_id}/exports/{job.id}/{artifact_id}"
        put_started, put_confirmed = False, False
        try:
            await writes.writing(write, object_key=key, sha256=digest, size=artifact.bytes)
            put_started = True
            await self._zone.put(key=key, body=BytesIO(produced.content), length=artifact.bytes)
            put_confirmed = True
        finally:
            if not put_started or put_confirmed:
                await writes.settle(write)
            else:
                await writes.unknown(write)
        return artifact

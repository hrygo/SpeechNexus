"""Admit one public realtime connection and retain its original execution identity."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable
from uuid import uuid4

from speechnexus_contracts.execution_stream_models import ExecutionStreamControlEvent, StreamOpened
from starlette.concurrency import run_in_threadpool

from speechnexus_backend.speech.domain.public_jobs import idempotency_digest
from speechnexus_backend.speech.domain.realtime_sessions import (
    CancelMode,
    RealtimeConnectionAdmission,
    RealtimeOperation,
    RealtimeSession,
    RealtimeSessionStore,
    RealtimeStreamHandoff,
    RealtimeTtsCancellation,
    RealtimeTtsSlotWaitingError,
    SessionConflictError,
    SessionNotFoundError,
    SessionOutcomeUnknownError,
    SessionRejectedError,
    SessionUnavailableError,
    deferred_tts_connection_id,
)
from speechnexus_portable_sql.clock import to_epoch_us

_LOGGER = logging.getLogger(__name__)


class RealtimePublicStreamError(RuntimeError):
    """The private stream cannot deliver an attributable public result."""


class RealtimeStreamStore(RealtimeSessionStore, Protocol):
    def get_operation(self, deployment_id: str, operation_id: str) -> RealtimeOperation: ...

    def cancel_tts_operation(
        self,
        deployment_id: str,
        operation_id: str,
        key_digest: str | None,
        *,
        connection_id: str | None = None,
    ) -> RealtimeTtsCancellation: ...

    def reserve_connection(
        self, deployment_id: str, session_id: str, connection_id: str
    ) -> RealtimeConnectionAdmission: ...

    def query_connection(
        self, deployment_id: str, session_id: str, connection_id: str
    ) -> RealtimeConnectionAdmission: ...

    def read_stream_handoff(
        self, deployment_id: str, session_id: str, connection_id: str
    ) -> RealtimeStreamHandoff: ...

    def request_disconnect(
        self, deployment_id: str, session_id: str, connection_id: str
    ) -> RealtimeSession: ...


@runtime_checkable
class DeferredDuplexTtsStore(Protocol):
    def begin_duplex_tts(
        self, deployment_id: str, session_id: str, connection_id: str, command: dict[str, Any]
    ) -> RealtimeSession: ...

    def finish_duplex_tts(
        self, deployment_id: str, session_id: str, connection_id: str
    ) -> None: ...


class RealtimeExecutionStream(Protocol):
    @property
    def opened(self) -> StreamOpened: ...

    @property
    def max_pcm_chunk_bytes(self) -> int: ...

    async def send_pcm(self, pcm: bytes, *, start_sample: int, chunk_seq: int) -> None: ...

    async def commit(self, segment_seq: int, start_sample: int, end_sample: int) -> None: ...

    async def receive(self) -> ExecutionStreamControlEvent: ...

    async def close(self, mode: CancelMode) -> None: ...


class RealtimeAsrPreviewStream(RealtimeExecutionStream, Protocol):
    async def reset_preview(self, segment_seq: int, through_sample: int) -> None: ...


@dataclass(frozen=True, slots=True)
class RealtimeOutputPcm:
    start_sample: int
    pcm: bytes


@runtime_checkable
class RealtimeTtsExecutionStream(RealtimeExecutionStream, Protocol):
    async def append_text(self, seq: int, offset: int, text: str) -> None: ...

    async def commit_text(self, seq: int, through: int) -> None: ...

    async def finish_text(self, seq: int, through: int) -> None: ...

    async def acknowledge_output(self, consumed: int, credit: int) -> None: ...

    async def receive_tts(self) -> ExecutionStreamControlEvent | RealtimeOutputPcm | None: ...


class RealtimeExecutionGateway(Protocol):
    def open(
        self, handoff: RealtimeStreamHandoff
    ) -> AbstractAsyncContextManager[RealtimeExecutionStream]: ...


@runtime_checkable
class RealtimeDuplexExecutionGateway(RealtimeExecutionGateway, Protocol):
    def open_duplex(
        self, handoff: RealtimeStreamHandoff
    ) -> AbstractAsyncContextManager[tuple[RealtimeExecutionStream, RealtimeExecutionStream]]: ...


@dataclass(frozen=True, slots=True)
class RealtimeExecutionLanes:
    execution: RealtimeExecutionStream
    tts: RealtimeExecutionStream | None = None
    asr_preview: RealtimeAsrPreviewStream | None = None


@runtime_checkable
class RealtimeAsrPreviewGateway(RealtimeExecutionGateway, Protocol):
    def open_with_asr_preview(
        self, handoff: RealtimeStreamHandoff, *, duplex: bool
    ) -> AbstractAsyncContextManager[RealtimeExecutionLanes]: ...


@dataclass(slots=True)
class RealtimePublicConnection:
    session: RealtimeSession
    admission: RealtimeConnectionAdmission
    handoff: RealtimeStreamHandoff
    execution: RealtimeExecutionStream
    close_requested: bool = False
    tts_execution: RealtimeExecutionStream | None = None
    asr_preview_execution: RealtimeAsrPreviewStream | None = None
    drain_on_disconnect: bool = False

    @property
    def duration_seconds(self) -> float:
        deadline = min(stage.deadline_at_us for stage in self.handoff.stages)
        return (deadline - to_epoch_us(self.admission.admitted_at)) / 1_000_000


class RealtimePublicStream:
    def __init__(
        self,
        *,
        store: RealtimeStreamStore,
        deployment_id: str,
        gateway: RealtimeExecutionGateway,
    ) -> None:
        self._store = store
        self._deployment_id = deployment_id
        self._gateway = gateway

    async def session(self, session_id: str) -> RealtimeSession:
        return await run_in_threadpool(self._store.get, self._deployment_id, session_id)

    async def operation(self, operation_id: str) -> RealtimeOperation:
        return await run_in_threadpool(self._store.get_operation, self._deployment_id, operation_id)

    async def cancel_tts_operation(
        self,
        operation_id: str,
        key: str | None,
        *,
        connection_id: str | None = None,
    ) -> RealtimeTtsCancellation:
        return await run_in_threadpool(
            self._store.cancel_tts_operation,
            self._deployment_id,
            operation_id,
            idempotency_digest(key) if key is not None else None,
            connection_id=connection_id,
        )

    async def close(self, session_id: str, mode: CancelMode) -> RealtimeSession:
        return await run_in_threadpool(
            self._store.cancel, self._deployment_id, session_id, mode, None
        )

    async def begin_duplex_tts(
        self, parent: RealtimePublicConnection, command: dict[str, Any]
    ) -> RealtimeSession:
        store = self._store
        if (
            not isinstance(store, DeferredDuplexTtsStore)
            or not parent.session.plan.defers_duplex_tts
        ):
            raise RealtimePublicStreamError("Deferred duplex speech is unavailable")
        return await run_in_threadpool(
            store.begin_duplex_tts,
            self._deployment_id,
            parent.session.session_id,
            parent.admission.connection_id,
            command,
        )

    async def finish_duplex_tts(
        self, parent: RealtimePublicConnection, child: RealtimePublicConnection
    ) -> None:
        store = self._store
        if (
            not isinstance(store, DeferredDuplexTtsStore)
            or not parent.session.plan.defers_duplex_tts
        ):
            raise RealtimePublicStreamError("Deferred duplex speech is unavailable")
        await run_in_threadpool(
            store.finish_duplex_tts,
            self._deployment_id,
            parent.session.session_id,
            parent.admission.connection_id,
        )
        child.close_requested = True

    @asynccontextmanager
    async def open_duplex_tts(
        self, child: RealtimeSession
    ) -> AsyncIterator[RealtimePublicConnection]:
        if child.deployment_id != self._deployment_id or not child.plan.supports_public_tts:
            raise RealtimePublicStreamError("Invalid private duplex TTS session")
        async with self._open_address(
            child, deferred_tts_connection_id(child.session_id)
        ) as active:
            yield active

    def _reserve(self, address: tuple[str, str, str]) -> RealtimeConnectionAdmission:
        try:
            return self._store.reserve_connection(*address)
        except SessionOutcomeUnknownError:
            # Recover only the original generated connection, without another admission.
            return self._store.query_connection(*address)

    async def _reserve_when_available(
        self, address: tuple[str, str, str]
    ) -> RealtimeConnectionAdmission:
        while True:
            reserving = asyncio.create_task(run_in_threadpool(self._reserve, address))
            try:
                return await asyncio.shield(reserving)
            except RealtimeTtsSlotWaitingError:
                await asyncio.sleep(0.25)
            except asyncio.CancelledError:
                # A worker can still commit. Observe the original write before disconnection.
                with suppress(SessionConflictError, SessionRejectedError, SessionUnavailableError):
                    await asyncio.shield(reserving)
                raise

    @asynccontextmanager
    async def _open_execution(
        self, session: RealtimeSession, handoff: RealtimeStreamHandoff
    ) -> AsyncIterator[RealtimeExecutionLanes]:
        duplex = session.plan.supports_public_duplex and not session.plan.defers_duplex_tts
        if session.plan.has_public_asr_preview:
            if not isinstance(self._gateway, RealtimeAsrPreviewGateway):
                raise RealtimePublicStreamError("Gateway has no ASR preview transport")
            async with self._gateway.open_with_asr_preview(handoff, duplex=duplex) as lanes:
                yield lanes
        elif duplex:
            if not isinstance(self._gateway, RealtimeDuplexExecutionGateway):
                raise RealtimePublicStreamError("Gateway has no realtime duplex transport")
            async with self._gateway.open_duplex(handoff) as (asr, tts):
                yield RealtimeExecutionLanes(asr, tts=tts)
        else:
            async with self._gateway.open(handoff) as execution:
                yield RealtimeExecutionLanes(execution)

    @asynccontextmanager
    async def open(self, session: RealtimeSession) -> AsyncIterator[RealtimePublicConnection]:
        if session.deployment_id != self._deployment_id or session.status != "created":
            raise SessionConflictError("the original session cannot open another stream")
        if not (
            session.plan.supports_public_review
            or session.plan.supports_public_tts
            or session.plan.supports_public_duplex
        ):
            raise RealtimePublicStreamError("the approved recipe requires another stream processor")
        if session.plan.has_public_asr_preview:
            if not isinstance(self._gateway, RealtimeAsrPreviewGateway):
                raise RealtimePublicStreamError("Gateway has no ASR preview transport")
        elif (
            session.plan.supports_public_duplex
            and not session.plan.defers_duplex_tts
            and not isinstance(self._gateway, RealtimeDuplexExecutionGateway)
        ):
            raise RealtimePublicStreamError("Gateway has no realtime duplex transport")
        async with self._open_address(session, "conn-" + uuid4().hex) as active:
            yield active

    @asynccontextmanager
    async def _open_address(
        self, session: RealtimeSession, connection_id: str
    ) -> AsyncIterator[RealtimePublicConnection]:
        address = (self._deployment_id, session.session_id, connection_id)
        current: RealtimePublicConnection | None = None
        try:
            admission = await self._reserve_when_available(address)
            handoff = await run_in_threadpool(self._store.read_stream_handoff, *address)
            if (
                admission.connection_id != connection_id
                or handoff.connection_id != connection_id
                or handoff.session_id != session.session_id
                or handoff.operation_id != admission.fact.identity.operation_id
                or handoff.attempt_id != admission.fact.identity.attempt_id
                or handoff.stream_epoch != admission.stream_epoch
            ):
                raise SessionUnavailableError
            async with self._open_execution(session, handoff) as lanes:
                current = RealtimePublicConnection(
                    session,
                    admission,
                    handoff,
                    lanes.execution,
                    tts_execution=lanes.tts,
                    asr_preview_execution=lanes.asr_preview,
                )
                if current.duration_seconds <= 0:
                    raise SessionUnavailableError
                yield current
        finally:
            if current is None or not current.close_requested:
                try:
                    if current is not None and current.drain_on_disconnect:
                        # A lost graceful-close acknowledgement can only repeat the same drain.
                        await self.close(session.session_id, "drain")
                    else:
                        await run_in_threadpool(self._store.request_disconnect, *address)
                except SessionConflictError, SessionNotFoundError:
                    # A refused connection doesn't own a pin and cannot close another.
                    pass
                except SessionOutcomeUnknownError, SessionUnavailableError:
                    _LOGGER.warning("realtime stream disconnect still requires reconciliation")

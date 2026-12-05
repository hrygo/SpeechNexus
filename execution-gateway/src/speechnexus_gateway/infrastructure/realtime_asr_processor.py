"""Drive native ASR using the Gateway's durable segment and ingress guards."""

import asyncio
import hashlib
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import ExitStack, asynccontextmanager
from time import monotonic

from speechnexus_gateway.application.ingress import GatewayIngress
from speechnexus_gateway.application.realtime_asr_processing import (
    RealtimeAsrCompletedSegment,
    RealtimeAsrSegment,
    RealtimeAsrSegmentProcessor,
)
from speechnexus_gateway.application.realtime_asr_segments import (
    RealtimeAsrSegmentDispatch,
    RealtimeAsrSegmentIntent,
    RealtimeAsrSegmentLedger,
    realtime_asr_request_id,
)
from speechnexus_gateway.domain.realtime_stream import RealtimeStreamClaim
from speechnexus_gateway.domain.submission import SubmissionStoreError
from speechnexus_gateway.infrastructure.realtime_asr_native import RealtimeAsrNative
from speechnexus_gateway.infrastructure.thread_lifecycle import join_thread_call


class RealtimeAsrRuntime:
    def __init__(
        self, ingress: GatewayIngress, ledger: RealtimeAsrSegmentLedger, native: RealtimeAsrNative
    ) -> None:
        self._ingress, self._ledger, self._native = ingress, ledger, native

    @asynccontextmanager
    async def open(self, claim: RealtimeStreamClaim) -> AsyncIterator[RealtimeAsrSegmentProcessor]:
        self._native.validate_request(claim.request)
        remaining = (claim.request.identity.deadline_at - claim.claimed_at).total_seconds()
        yield _ClaimedAsrProcessor(
            self._ingress, self._ledger, self._native, claim, deadline=monotonic() + remaining
        )


class _ClaimedAsrProcessor:
    def __init__(
        self,
        ingress: GatewayIngress,
        ledger: RealtimeAsrSegmentLedger,
        native: RealtimeAsrNative,
        claim: RealtimeStreamClaim,
        *,
        deadline: float,
    ) -> None:
        self._ingress, self._ledger, self._native = ingress, ledger, native
        self._claim, self._deadline = claim, deadline

    async def transcribe(
        self, segment: RealtimeAsrSegment, *, on_preview: Callable[[str], Awaitable[None]]
    ) -> RealtimeAsrCompletedSegment:
        claim = self._claim
        prepared = await self._native.prepare(claim.request, segment)
        intent = RealtimeAsrSegmentIntent(
            segment_seq=segment.segment_seq,
            start_sample=segment.start_sample,
            end_sample=segment.end_sample,
            sample_rate_hz=segment.sample_rate_hz,
            wire_pcm_digest="sha256:" + hashlib.sha256(segment.pcm).hexdigest(),
            native_pcm_digest=prepared.pcm_digest,
            native_sample_count=prepared.sample_count,
            policy=prepared.policy,
            served_model=prepared.served_model,
        )
        native_id = realtime_asr_request_id(claim.opening.submit_intent_id, segment.segment_seq)
        remaining = self._deadline - monotonic()
        dispatch: RealtimeAsrSegmentDispatch | None = None

        @asynccontextmanager
        async def send_guard() -> AsyncIterator[None]:
            nonlocal dispatch
            with ExitStack() as guard:

                def begin() -> RealtimeAsrSegmentDispatch:
                    # Ingress holds a primitive Lock across the dispatch, and
                    # releases it on the async owner after the native handshake.
                    guard.enter_context(self._ingress.dispatch(claim.request.identity))
                    return self._ledger.begin_realtime_asr_segment(
                        claim.opening,
                        claim,
                        intent,
                        gateway_id=self._ingress.gateway_id,
                        host_node_id=self._ingress.node_id,
                    )

                acquired, interrupted = await join_thread_call(begin)
                if interrupted:
                    raise asyncio.CancelledError
                if acquired.request_id != native_id:
                    raise SubmissionStoreError("realtime ASR dispatch identity diverged")
                dispatch = acquired
                yield

        result = await self._native.transcribe_prepared(
            prepared,
            native_request_id=native_id,
            on_preview=on_preview,
            cancelled=lambda: monotonic() >= self._deadline,
            remaining_timeout_s=remaining,
            send_guard=send_guard,
        )
        if dispatch is None or result.request_id != native_id:
            raise SubmissionStoreError("realtime ASR lacks an attributable native response")
        completed = dispatch
        _, interrupted = await join_thread_call(
            lambda: self._ledger.record_realtime_asr_segment_terminal(
                completed,
                engine_request_id=result.engine_request_id,
                policy_digest=result.policy_digest,
                gateway_id=self._ingress.gateway_id,
                host_node_id=self._ingress.node_id,
            )
        )
        if interrupted:
            raise asyncio.CancelledError
        return RealtimeAsrCompletedSegment(completed, result.text)

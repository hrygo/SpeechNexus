"""Claim an admitted realtime connection under the local Gateway fence."""

from collections.abc import Callable
from typing import Protocol

from speechnexus_gateway.application.ingress import GatewayIngress
from speechnexus_gateway.application.realtime_asr_segments import RealtimeAsrSegmentDispatch
from speechnexus_gateway.domain.realtime_stream import (
    RealtimeStreamClaim,
    RealtimeStreamIdentity,
    RealtimeStreamNotFoundError,
)
from speechnexus_gateway.domain.submission import SubmissionIntent, SubmitRequest


class RealtimeStreamClaimLedger(Protocol):
    def get(self, submit_intent_id: str) -> SubmissionIntent | None: ...

    def claim_realtime_stream(
        self,
        opening: RealtimeStreamIdentity,
        *,
        gateway_id: str,
        host_node_id: str,
        pcm_sample_rate_hz: int | None = None,
        required_stage_role: str | None = None,
        validate_request: Callable[[SubmitRequest], None] | None = None,
    ) -> RealtimeStreamClaim: ...

    def check_realtime_stream(
        self,
        opening: RealtimeStreamIdentity,
        claim: RealtimeStreamClaim,
        *,
        gateway_id: str,
        host_node_id: str,
    ) -> None: ...

    def check_realtime_asr_final(
        self,
        opening: RealtimeStreamIdentity,
        claim: RealtimeStreamClaim,
        dispatch: RealtimeAsrSegmentDispatch,
        *,
        gateway_id: str,
        host_node_id: str,
        draining: bool,
    ) -> bool: ...


class RealtimeStreamOpening:
    def __init__(
        self,
        ingress: GatewayIngress,
        ledger: RealtimeStreamClaimLedger,
        *,
        validate_request: Callable[[SubmitRequest], None] | None = None,
    ) -> None:
        self._ingress = ingress
        self._ledger = ledger
        self._validate_request = validate_request

    def claim(
        self,
        opening: RealtimeStreamIdentity,
        *,
        pcm_sample_rate_hz: int | None = None,
        required_stage_role: str | None = None,
    ) -> RealtimeStreamClaim:
        """Apply the local fence, then recheck durable facts inside the claim transaction."""
        original = self._ledger.get(opening.submit_intent_id)
        if original is None:
            raise RealtimeStreamNotFoundError("the prepared realtime submit is unavailable")
        # Holding the local ingress prevents a concurrent seal from advancing
        # while this process claims the transport. The lock never covers media I/O.
        with self._ingress.dispatch(original.identity):
            return self._ledger.claim_realtime_stream(
                opening,
                gateway_id=self._ingress.gateway_id,
                host_node_id=self._ingress.node_id,
                pcm_sample_rate_hz=pcm_sample_rate_hz,
                required_stage_role=required_stage_role,
                validate_request=self._validate_request,
            )

    def ensure_current(self, opening: RealtimeStreamIdentity, claim: RealtimeStreamClaim) -> None:
        """Recheck process ownership and durable authority before media work or output."""
        with self._ingress.dispatch(claim.request.identity):
            self._ledger.check_realtime_stream(
                opening,
                claim,
                gateway_id=self._ingress.gateway_id,
                host_node_id=self._ingress.node_id,
            )

    def ensure_asr_final(
        self,
        opening: RealtimeStreamIdentity,
        claim: RealtimeStreamClaim,
        dispatch: RealtimeAsrSegmentDispatch,
        *,
        draining: bool,
    ) -> bool:
        """Recheck the exact native terminal and report whether durable drain fenced input."""
        with self._ingress.dispatch(claim.request.identity):
            return self._ledger.check_realtime_asr_final(
                opening,
                claim,
                dispatch,
                gateway_id=self._ingress.gateway_id,
                host_node_id=self._ingress.node_id,
                draining=draining,
            )

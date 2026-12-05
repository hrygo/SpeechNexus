"""Persist the original submit for a separately claimed realtime stream."""

from collections.abc import Callable
from datetime import UTC, datetime

from speechnexus_gateway.application.ingress import GatewayIngress
from speechnexus_gateway.application.submit_execution import SubmissionOutcome
from speechnexus_gateway.domain.canonical import command_digest
from speechnexus_gateway.domain.ports import SubmissionLedger
from speechnexus_gateway.domain.realtime_stream import realtime_submit_stream
from speechnexus_gateway.domain.submission import (
    GatewayBarrierFencedError,
    InvalidExecutionRequestError,
    SubmissionIntent,
    SubmitRequest,
)


class RealtimeStreamPreparation:
    def __init__(
        self,
        ingress: GatewayIngress,
        ledger: SubmissionLedger,
        *,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._ingress = ingress
        self._ledger = ledger
        self._now = now or (lambda: datetime.now(UTC))

    def prepare(self, request: SubmitRequest) -> SubmissionOutcome:
        """Persist or replay the original intent under the local ingress fence."""
        identity = request.identity
        command = request.command
        realtime_submit_stream(request)

        try:
            digest = command_digest(command)
            request_digest = request.request_digest
            request_document = request.request_document
        except RecursionError, ValueError:
            raise InvalidExecutionRequestError(
                "the realtime request cannot be canonicalized"
            ) from None
        if digest != identity.command_digest:
            raise InvalidExecutionRequestError(
                "command_digest does not match the canonical command"
            )

        with self._ingress.dispatch(identity):
            at = self._now()
            intent = SubmissionIntent(
                identity=identity,
                recorded_at=at,
                updated_at=at,
                request_digest=request_digest,
                output_stream_id=request.output_stream_id,
            )
            original = self._ledger.add(intent, request_document=request_document)
        if original is None:
            return SubmissionOutcome(intent=intent, idempotent_replay=False)
        if original.refused_before_execution:
            raise GatewayBarrierFencedError(
                "a durable cancellation fence forbids creating this execution"
            )
        return SubmissionOutcome(intent=original, idempotent_replay=True)

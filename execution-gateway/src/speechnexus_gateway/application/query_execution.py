"""Query the recorded original identity, without engine observation or execution."""

from collections.abc import Callable

from speechnexus_gateway.application.ingress import GatewayIngress
from speechnexus_gateway.domain.ports import ExecutionQueryPort
from speechnexus_gateway.domain.realtime_stream import realtime_execution_pool
from speechnexus_gateway.domain.recovery import ExecutionSnapshot
from speechnexus_gateway.domain.submission import SubmissionIntent


class ExecutionQueryService:
    def __init__(
        self,
        *,
        ingress: GatewayIngress,
        ledger: ExecutionQueryPort,
        is_realtime_tts: Callable[[SubmissionIntent], bool] | None = None,
    ) -> None:
        self._ingress = ingress
        self._ledger = ledger
        self._is_realtime_tts = is_realtime_tts

    def query_outcome(
        self, submit_intent_id: str, *, realtime_only: bool = False
    ) -> ExecutionSnapshot | None:
        self._ingress.check_ownership()
        snapshot = self._ledger.query_outcome(submit_intent_id)
        if snapshot is None:
            return None
        identity = snapshot.intent.identity
        if (identity.gateway_id, identity.host_node_id) != (
            self._ingress.gateway_id,
            self._ingress.node_id,
        ):
            return None
        if realtime_only and (
            realtime_execution_pool(snapshot.intent, self._is_realtime_tts) is None
        ):
            return None
        return snapshot

    def query(self, submit_intent_id: str) -> SubmissionIntent | None:
        """The recovery query port shares the HTTP query's ownership/scope checks."""
        snapshot = self.query_outcome(submit_intent_id)
        return None if snapshot is None else snapshot.intent

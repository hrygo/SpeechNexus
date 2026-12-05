"""Resume a durably closing realtime session against its original Gateway."""

import asyncio
from collections.abc import Callable

from speechnexus_contracts.execution_models import (
    ExecutionRecoveryStatusResponse,
    ExecutionStatusResponse,
)

from speechnexus_backend.speech.domain.realtime_sessions import RealtimeAbortTarget
from speechnexus_backend.speech.domain.runtime_intents import identifier
from speechnexus_backend.speech.infrastructure.gateway_execution_client import (
    GatewayExecutionClient,
    GatewayExecutionError,
)

_ABORT_WAIT_MS = 5_000
_REQUEST_GROUP_TIMEOUT_SECONDS = 12
_MAX_PARALLEL_REQUESTS = 4
_ABORTABLE_STATES = frozenset({"submitting", "executing", "stopping", "unknown_quarantined"})


class GatewayRealtimeAbortClient:
    """One scoped Gateway route. Only the lease ledger can settle capacity."""

    def __init__(
        self,
        open_client: Callable[[], GatewayExecutionClient],
        *,
        gateway_id: str,
        host_node_id: str,
        realtime_only: bool = False,
    ) -> None:
        identifier(gateway_id)
        identifier(host_node_id)
        self.gateway_id = gateway_id
        self.host_node_id = host_node_id
        self._open_client = open_client
        self._realtime_only = realtime_only

    def request_abort(self, targets: tuple[RealtimeAbortTarget, ...]) -> bool:
        """Report whether the original request is known, including an existing receipt."""
        try:
            return asyncio.run(self._request_group(targets))
        except GatewayExecutionError, TimeoutError, ValueError:
            return False

    async def _request_group(self, targets: tuple[RealtimeAbortTarget, ...]) -> bool:
        limit = asyncio.Semaphore(_MAX_PARALLEL_REQUESTS)
        async with asyncio.timeout(_REQUEST_GROUP_TIMEOUT_SECONDS), self._open_client() as client:

            async def request(target: RealtimeAbortTarget) -> bool:
                async with limit:
                    try:
                        return await self._request(client, target)
                    except GatewayExecutionError, ValueError:
                        # A write may have committed; the next pass reads the original.
                        return False

            return all(await asyncio.gather(*(request(target) for target in targets)))

    async def _request(self, client: GatewayExecutionClient, target: RealtimeAbortTarget) -> bool:
        current = await client.query_abort_recovery(
            target.submit_intent_id, realtime_only=self._realtime_only
        )
        if not self._matches(current, target):
            return False
        if (
            current["abort_recovery"]["receipt"] is not None
            or current["execution_state"] not in _ABORTABLE_STATES
        ):
            # Gateway's recovery worker owns delivery of an already-recorded abort.
            return True
        response = await client.abort_intent(
            target.submit_intent_id,
            operation_id=target.operation_id,
            attempt_id=target.attempt_id,
            fencing_token=target.fencing_token,
            reason=target.reason,
            wait_timeout_ms=_ABORT_WAIT_MS,
            realtime_only=self._realtime_only,
        )
        return self._matches(response, target)

    def _matches(
        self,
        status: ExecutionRecoveryStatusResponse | ExecutionStatusResponse,
        target: RealtimeAbortTarget,
    ) -> bool:
        return (
            status["submit_intent_id"] == target.submit_intent_id
            and status["operation_id"] == target.operation_id
            and status["attempt_id"] == target.attempt_id
            and status["fencing_token"] == target.fencing_token
            and status["pool_id"] == target.pool_id
            and status["gateway_id"] == self.gateway_id
            and status["host_node_id"] == self.host_node_id
        )

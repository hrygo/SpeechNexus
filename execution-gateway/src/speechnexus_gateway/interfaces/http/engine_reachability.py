"""Read one settled engine-reachability fact over HTTP.

The gateway's execution path already knows the endpoint; this read-only endpoint is
how an operator or a check learns whether that endpoint answers *right now*. It is
deliberately narrow: the fact carries the address, the port and the generation
identity, never the bearer token, a request body or an exception message.
"""

from __future__ import annotations

from collections.abc import Callable

from fastapi import APIRouter

from speechnexus_gateway.application.engine_reachability import EngineReachabilityMonitor


def create_engine_reachability_router(
    *, monitor: Callable[[], EngineReachabilityMonitor | None]
) -> APIRouter:
    router = APIRouter(tags=["operations"])

    @router.get(
        "/engine-reachability",
        operation_id="getEngineReachability",
        summary="Report the last observed engine reachability fact",
    )
    async def engine_reachability() -> dict[str, object]:
        current = monitor()
        if current is None:
            return {"status": "unconfigured"}
        return current.as_json()

    return router

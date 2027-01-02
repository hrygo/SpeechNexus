"""Administrative topology, observability, tier, usage, and funnel HTTP routes."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import cast

from fastapi import APIRouter, Request
from speechnexus_contracts import ContractValidationError
from speechnexus_contracts.admin import parse
from speechnexus_contracts.admin_http import validate_request, validate_response
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from speechnexus_backend.speech.application.admin_observability import (
    AdminObservabilityService,
    TelemetryRollupSink,
)
from speechnexus_backend.speech.application.readiness import ReadinessService
from speechnexus_backend.speech.domain.admin_observability import (
    AdminObservabilityUnavailableError,
    ObservabilityWindow,
    TelemetryEventSample,
    WorkspaceUsageNotFoundError,
    classify_business_telemetry_pipeline,
)

TOPOLOGY_PATH = "/v1/nexus/admin/topology"
OBS_SUMMARY_PATH = "/v1/nexus/admin/observability/summary"
OBS_TIMESERIES_PATH = "/v1/nexus/admin/observability/timeseries"
MODEL_TIER_COMBOS_PATH = "/v1/nexus/admin/model-tier-combos"
WORKSPACE_USAGE_PATH = "/v1/nexus/workspaces/{workspace_id}/usage-summary"
JOBS_FUNNEL_PATH = "/v1/nexus/admin/jobs/funnel"

_ERRORS: dict[str, tuple[int, str, str]] = {
    "invalid_admin_observability_request": (
        400,
        "invalid_request_error",
        "Invalid administrative observability request.",
    ),
    "workspace_not_found": (
        404,
        "not_found_error",
        "The workspace was not found.",
    ),
    "admin_observability_unavailable": (
        503,
        "service_unavailable_error",
        "Administrative observability data is unavailable.",
    ),
}


def admin_observability_error(code: str, request_id: str) -> JSONResponse:
    if code not in _ERRORS:
        code = "admin_observability_unavailable"
    status, kind, message = _ERRORS[code]
    return JSONResponse(
        status_code=status,
        headers={"Cache-Control": "no-store", "X-Should-Retry": "false"},
        content=parse(
            "ErrorResponse",
            {
                "error": {
                    "code": code,
                    "type": kind,
                    "message": message,
                    "param": None,
                    "request_id": request_id,
                    "retryable": False,
                }
            },
        ),
    )


async def _validate_empty_get_body(request: Request) -> None:
    lengths = request.headers.getlist("content-length")
    if (
        len(lengths) > 1
        or (lengths and lengths[0] != "0")
        or request.headers.getlist("transfer-encoding")
    ):
        raise ContractValidationError("A read operation accepts no request body")
    async with asyncio.timeout(1):
        for _ in range(8):
            message = await request.receive()
            if message["type"] != "http.request" or message.get("body"):
                raise ContractValidationError("A read operation accepts no request body")
            if not message.get("more_body", False):
                break
        else:
            raise ContractValidationError("Receive frame budget exceeded")


def _single_query_map(request: Request) -> dict[str, str]:
    if len(request.scope.get("query_string", b"")) > 4096:
        raise ContractValidationError("Query string too long")
    pairs = list(request.query_params.multi_items())
    query: dict[str, str] = {}
    for key, value in pairs:
        if key in query:
            raise ContractValidationError("Duplicate query parameter")
        query[key] = value
    return query


def _single_request_id_headers(request: Request) -> dict[str, str]:
    ids = request.headers.getlist("x-request-id")
    if len(ids) > 1:
        raise ContractValidationError("Duplicate X-Request-ID header")
    return {"x-request-id": ids[0]} if ids else {}


class TelemetryObservationMiddleware:
    """Record settled business HTTP responses into low-cardinality rollups.

    Must sit *inside* ``RequestIdMiddleware`` and never wrap ``receive`` so the
    stalled-stream abort capture probe remains untouched. Health probes, version
    checks, admin reads, and 405 method refusals are excluded unconditionally.
    """

    def __init__(
        self,
        app: ASGIApp,
        get_sink: Callable[[], TelemetryRollupSink | None],
        *,
        now_us: Callable[[], int] | None = None,
    ) -> None:
        self._app = app
        self._get_sink = get_sink
        self._now_us = now_us or (lambda: int(time.time() * 1_000_000))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        method = str(scope.get("method", ""))
        path = str(scope.get("path", "")).removeprefix(str(scope.get("root_path", "")))
        pipeline = classify_business_telemetry_pipeline(method, path)
        if pipeline is None:
            await self._app(scope, receive, send)
            return
        sink = self._get_sink()
        if sink is None:
            await self._app(scope, receive, send)
            return

        started = time.monotonic()
        status_holder: list[int] = []

        async def observing_send(message: Message) -> None:
            if message["type"] == "http.response.start" and not status_holder:
                status_holder.append(int(message["status"]))
            await send(message)

        try:
            await self._app(scope, receive, observing_send)
        finally:
            if status_holder and status_holder[0] != 405:
                elapsed_ms = max(0, round((time.monotonic() - started) * 1000))
                sample = TelemetryEventSample(
                    occurred_at_us=self._now_us(),
                    pipeline_kind=pipeline,
                    succeeded=status_holder[0] < 500,
                    latency_ms=elapsed_ms,
                )
                with contextlib.suppress(Exception):
                    await run_in_threadpool(sink.record_sample, sample)


def create_admin_observability_router(
    get_service: Callable[[], AdminObservabilityService | None],
    *,
    readiness: ReadinessService | None = None,
    now: Callable[[], datetime] | None = None,
) -> APIRouter:
    router = APIRouter(tags=["observability"])
    clock = now or (lambda: datetime.now(UTC))

    @router.get(TOPOLOGY_PATH, operation_id="getAdminTopology")
    async def get_admin_topology(request: Request) -> Response:
        request_id = str(request.state.request_id)
        service = get_service()
        if service is None:
            return admin_observability_error("admin_observability_unavailable", request_id)
        operation = "getAdminTopology"
        try:
            query = _single_query_map(request)
            headers = _single_request_id_headers(request)
            if query:
                raise ContractValidationError("getAdminTopology accepts no query parameter")
            await _validate_empty_get_body(request)
            validate_request(operation, {"path": {}, "query": {}, "headers": headers})
        except ContractValidationError, TimeoutError, ClientDisconnect:
            return admin_observability_error("invalid_admin_observability_request", request_id)
        try:
            report = await readiness.inspect() if readiness is not None else None
            raw = await run_in_threadpool(
                lambda: service.topology(readiness_report=report, now=clock())
            )
            body = dict(parse("ClusterTopologySnapshot", raw))
            validate_response(
                operation, 200, {"body": body, "headers": {"X-Request-ID": request_id}}
            )
        except AdminObservabilityUnavailableError, ContractValidationError, ValueError:
            return admin_observability_error("admin_observability_unavailable", request_id)
        return JSONResponse(content=body, headers={"Cache-Control": "no-store"})

    @router.get(OBS_SUMMARY_PATH, operation_id="getObservabilitySummary")
    async def get_observability_summary(request: Request) -> Response:
        request_id = str(request.state.request_id)
        service = get_service()
        if service is None:
            return admin_observability_error("admin_observability_unavailable", request_id)
        operation = "getObservabilitySummary"
        try:
            query = _single_query_map(request)
            headers = _single_request_id_headers(request)
            await _validate_empty_get_body(request)
            validate_request(operation, {"path": {}, "query": query, "headers": headers})
            window = cast(ObservabilityWindow, query.get("window", "24h"))
        except ContractValidationError, TimeoutError, ClientDisconnect:
            return admin_observability_error("invalid_admin_observability_request", request_id)
        try:
            raw = await run_in_threadpool(
                lambda: service.observability_summary(window=window, now=clock())
            )
            body = dict(parse("ObservabilitySummary", raw))
            validate_response(
                operation, 200, {"body": body, "headers": {"X-Request-ID": request_id}}
            )
        except AdminObservabilityUnavailableError, ContractValidationError, ValueError:
            return admin_observability_error("admin_observability_unavailable", request_id)
        return JSONResponse(content=body, headers={"Cache-Control": "no-store"})

    @router.get(OBS_TIMESERIES_PATH, operation_id="getObservabilityTimeseries")
    async def get_observability_timeseries(request: Request) -> Response:
        request_id = str(request.state.request_id)
        service = get_service()
        if service is None:
            return admin_observability_error("admin_observability_unavailable", request_id)
        operation = "getObservabilityTimeseries"
        try:
            query = _single_query_map(request)
            headers = _single_request_id_headers(request)
            await _validate_empty_get_body(request)
            validate_request(operation, {"path": {}, "query": query, "headers": headers})
            window = cast(ObservabilityWindow, query.get("window", "24h"))
        except ContractValidationError, TimeoutError, ClientDisconnect:
            return admin_observability_error("invalid_admin_observability_request", request_id)
        try:
            raw = await run_in_threadpool(
                lambda: service.observability_timeseries(window=window, now=clock())
            )
            body = dict(parse("ObservabilityTimeseries", raw))
            validate_response(
                operation, 200, {"body": body, "headers": {"X-Request-ID": request_id}}
            )
        except AdminObservabilityUnavailableError, ContractValidationError, ValueError:
            return admin_observability_error("admin_observability_unavailable", request_id)
        return JSONResponse(content=body, headers={"Cache-Control": "no-store"})

    @router.get(MODEL_TIER_COMBOS_PATH, operation_id="listModelTierCombos")
    async def list_model_tier_combos(request: Request) -> Response:
        request_id = str(request.state.request_id)
        service = get_service()
        if service is None:
            return admin_observability_error("admin_observability_unavailable", request_id)
        operation = "listModelTierCombos"
        try:
            query = _single_query_map(request)
            headers = _single_request_id_headers(request)
            if query:
                raise ContractValidationError("listModelTierCombos accepts no query parameter")
            await _validate_empty_get_body(request)
            validate_request(operation, {"path": {}, "query": {}, "headers": headers})
        except ContractValidationError, TimeoutError, ClientDisconnect:
            return admin_observability_error("invalid_admin_observability_request", request_id)
        try:
            raw = await run_in_threadpool(service.model_tier_combos)
            body = dict(parse("ModelTierComboList", raw))
            validate_response(
                operation, 200, {"body": body, "headers": {"X-Request-ID": request_id}}
            )
        except AdminObservabilityUnavailableError, ContractValidationError, ValueError:
            return admin_observability_error("admin_observability_unavailable", request_id)
        return JSONResponse(content=body, headers={"Cache-Control": "no-store"})

    @router.get(WORKSPACE_USAGE_PATH, operation_id="getWorkspaceUsageSummary")
    async def get_workspace_usage_summary(workspace_id: str, request: Request) -> Response:
        request_id = str(request.state.request_id)
        service = get_service()
        if service is None:
            return admin_observability_error("admin_observability_unavailable", request_id)
        operation = "getWorkspaceUsageSummary"
        try:
            query = _single_query_map(request)
            headers = _single_request_id_headers(request)
            if query:
                raise ContractValidationError("getWorkspaceUsageSummary accepts no query parameter")
            await _validate_empty_get_body(request)
            validate_request(
                operation,
                {"path": {"workspace_id": workspace_id}, "query": {}, "headers": headers},
            )
        except ContractValidationError, TimeoutError, ClientDisconnect:
            return admin_observability_error("invalid_admin_observability_request", request_id)
        try:
            raw = await run_in_threadpool(
                lambda: service.workspace_usage_summary(workspace_id=workspace_id, now=clock())
            )
            body = dict(parse("WorkspaceUsageSummary", raw))
            validate_response(
                operation, 200, {"body": body, "headers": {"X-Request-ID": request_id}}
            )
        except WorkspaceUsageNotFoundError:
            return admin_observability_error("workspace_not_found", request_id)
        except AdminObservabilityUnavailableError, ContractValidationError, ValueError:
            return admin_observability_error("admin_observability_unavailable", request_id)
        return JSONResponse(content=body, headers={"Cache-Control": "no-store"})

    @router.get(JOBS_FUNNEL_PATH, operation_id="getAdminJobsFunnel")
    async def get_admin_jobs_funnel(request: Request) -> Response:
        request_id = str(request.state.request_id)
        service = get_service()
        if service is None:
            return admin_observability_error("admin_observability_unavailable", request_id)
        operation = "getAdminJobsFunnel"
        try:
            query = _single_query_map(request)
            headers = _single_request_id_headers(request)
            await _validate_empty_get_body(request)
            validate_request(operation, {"path": {}, "query": query, "headers": headers})
            workspace_id = query.get("workspace_id")
        except ContractValidationError, TimeoutError, ClientDisconnect:
            return admin_observability_error("invalid_admin_observability_request", request_id)
        try:
            raw = await run_in_threadpool(
                lambda: service.jobs_funnel(workspace_id=workspace_id, now=clock())
            )
            body = dict(parse("AdminJobsFunnel", raw))
            validate_response(
                operation, 200, {"body": body, "headers": {"X-Request-ID": request_id}}
            )
        except AdminObservabilityUnavailableError, ContractValidationError, ValueError:
            return admin_observability_error("admin_observability_unavailable", request_id)
        return JSONResponse(content=body, headers={"Cache-Control": "no-store"})

    return router

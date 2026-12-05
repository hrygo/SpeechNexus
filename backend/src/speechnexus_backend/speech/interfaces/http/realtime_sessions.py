"""Public realtime session creation, recovery and cancellation projection."""

import asyncio
import json
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Request
from speechnexus_contracts.realtime import parse
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse

from speechnexus_backend.speech.application.realtime_sessions import RealtimeSessions
from speechnexus_backend.speech.domain.public_jobs import identifier
from speechnexus_backend.speech.domain.realtime_sessions import (
    RealtimeSession,
    SessionConflictError,
    SessionNotFoundError,
    SessionOutcomeUnknownError,
    SessionRejectedError,
    SessionUnavailableError,
)
from speechnexus_backend.speech.interfaces.http.origin_policy import rejected_authority
from speechnexus_backend.speech.interfaces.http.realtime_operation import (
    operation_wire,
    realtime_idempotency_key,
    realtime_operation_error,
    realtime_wire_time,
    terminal_operation_reference,
)

PREFIX = "/v1/nexus/realtime/sessions"
REALTIME_STREAM_PATH = "/v1/realtime"
_LIMIT_BYTES = 65_536
_RECEIVE_SECONDS = 5
_CANCEL_RETRY_AFTER = "1"
_ERRORS = {
    "invalid_realtime_request": (400, "Enter a valid realtime session request."),
    "realtime_feature_disabled": (403, "Realtime session admission is not enabled."),
    "realtime_origin_rejected": (403, "The request authority is not allowed."),
    "realtime_session_not_found": (404, "The session was not found."),
    "idempotency_conflict": (409, "The idempotency key belongs to another command."),
    "workspace_not_found": (422, "The requested workspace was not found."),
    "voice_not_published": (422, "The requested voice is not qualified for realtime speech."),
    "workspace_disabled": (422, "The requested workspace is disabled."),
    "profile_not_published": (422, "The requested profile revision is not published."),
    "profile_not_eligible": (422, "The requested profile is not eligible for this realtime path."),
    "model_binding_not_published": (422, "The requested model binding is not published."),
    "model_binding_mismatch": (422, "The exact model binding revision is not selected."),
    "model_binding_task_not_supported": (422, "The binding does not support the realtime recipe."),
    "unsupported_parameter": (422, "The requested realtime parameters are not supported."),
    "realtime_session_unavailable": (503, "The realtime session authority is unavailable."),
    "realtime_session_outcome_unknown": (503, "The original realtime session outcome is unknown."),
    "realtime_session_keyless_outcome_unknown": (
        409,
        "The original session outcome is unknown. Reconcile before creating a new command.",
    ),
}


def _error(code: str, request: Request, *, retryable: bool = False) -> JSONResponse:
    status, message = _ERRORS[code]
    return JSONResponse(
        {
            "error": {
                "type": "service_unavailable_error" if status == 503 else "invalid_request_error",
                "code": code,
                "message": message,
                "param": None,
                "request_id": str(request.state.request_id),
                "retryable": retryable,
            }
        },
        status_code=status,
        headers={"Cache-Control": "no-store", "X-Should-Retry": str(retryable).lower()},
    )


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("Duplicate session request property")
        result[name] = value
    return result


def _nonfinite(_: str) -> Any:
    raise ValueError("Nonfinite session request value")


async def _body(request: Request) -> Any:
    content_type, *_ = request.headers.get("content-type", "").split(";", 1)
    if content_type.strip().lower() != "application/json":
        raise ValueError("Expected a JSON session request")
    body = bytearray()
    async with asyncio.timeout(_RECEIVE_SECONDS):
        async for chunk in request.stream():
            if len(body) + len(chunk) > _LIMIT_BYTES:
                raise ValueError("Session request exceeds its body limit")
            body.extend(chunk)
    return json.loads(body.decode("utf-8"), object_pairs_hook=_object, parse_constant=_nonfinite)


def _wire(result: RealtimeSession) -> dict[str, Any]:
    identifier(result.session_id)
    if result.cleanup_complete and result.status not in ("closed", "failed"):
        raise SessionUnavailableError
    terminals = []
    seen = set()
    for operation in result.public_operations:
        if operation.session_id != result.session_id or operation.operation_id in seen:
            raise SessionUnavailableError
        seen.add(operation.operation_id)
        terminal = terminal_operation_reference(operation_wire(operation))
        if terminal is not None:
            terminals.append(terminal)
    cleanup_state = "not_required"
    if result.status in ("active", "draining"):
        cleanup_state = "pending"
    elif result.cleanup_complete:
        cleanup_state = "complete"
    error = None
    if result.status == "failed":
        failed = next((op for op in result.public_operations if op.status == "failed"), None)
        if failed is None:
            raise SessionUnavailableError
        error = realtime_operation_error(failed)
        if not result.cleanup_complete:
            cleanup_state = failed.cleanup_state
    document: dict[str, Any] = {
        "id": result.session_id,
        "object": "nexus.realtime_session",
        "status": result.status,
        "expires_at": realtime_wire_time(result.expires_at),
        "connection_url": (
            f"{REALTIME_STREAM_PATH}?session_id={result.session_id}"
            if result.status in ("created", "admitting", "active", "draining")
            else None
        ),
        "effective_configuration": result.plan.effective_configuration,
        "limits": result.plan.public_limits,
        "cleanup_state": cleanup_state,
        "terminal_operations": terminals,
        "closed_at": realtime_wire_time(result.closed_at) if result.closed_at is not None else None,
        "error": error,
    }
    parse("RealtimeSession", document)
    return document


def _unknown_write(request: Request, key: str | None) -> JSONResponse:
    if key is None:
        return _error("realtime_session_keyless_outcome_unknown", request)
    return _error("realtime_session_outcome_unknown", request, retryable=True)


async def _mutate(
    request: Request, call: Callable[[], RealtimeSession], key: str | None
) -> dict[str, Any] | JSONResponse:
    try:
        result = await run_in_threadpool(call)
    except SessionConflictError:
        return _error("idempotency_conflict", request)
    except SessionOutcomeUnknownError:
        return _unknown_write(request, key)
    except SessionUnavailableError:
        return _error("realtime_session_unavailable", request, retryable=True)
    try:
        return _wire(result)
    except SessionUnavailableError, ValueError, TypeError, OverflowError:
        return _unknown_write(request, key)


def create_realtime_session_router(
    get_service: Callable[[], RealtimeSessions | None],
    *,
    allowed_hosts: frozenset[str],
    allowed_origins: frozenset[str],
) -> APIRouter:
    # Advertise only after the matching WebSocket producer can admit this session.
    router = APIRouter(tags=["realtime"], include_in_schema=False)

    def rejected(request: Request) -> bool:
        return rejected_authority(request.headers, allowed_hosts, allowed_origins) is not None

    @router.post(PREFIX, operation_id="createRealtimeSession", status_code=201)
    async def create_session(request: Request) -> JSONResponse:
        service = get_service()
        if service is None:
            return _error("realtime_feature_disabled", request)
        if rejected(request):
            return _error("realtime_origin_rejected", request)
        try:
            key = realtime_idempotency_key(request)
            body = parse("RealtimeSessionCreateRequest", await _body(request))
        except ValueError, TimeoutError, ClientDisconnect, RecursionError:
            return _error("invalid_realtime_request", request)
        try:
            response = await _mutate(request, lambda: service.create(dict(body), key), key)
        except SessionRejectedError as refused:
            if refused.code in _ERRORS and _ERRORS[refused.code][0] in (400, 422):
                return _error(refused.code, request)
            return _error("realtime_session_unavailable", request, retryable=True)
        if isinstance(response, JSONResponse):
            return response
        return JSONResponse(
            response,
            status_code=201,
            headers={"Cache-Control": "no-store", "Location": f"{PREFIX}/{response['id']}"},
        )

    @router.get(PREFIX + "/{session_id}", operation_id="getRealtimeSession")
    async def read_session(request: Request, session_id: str) -> JSONResponse:
        service = get_service()
        if service is None:
            return _error("realtime_feature_disabled", request)
        if rejected(request):
            return _error("realtime_origin_rejected", request)
        try:
            identifier(session_id)
        except ValueError:
            return _error("realtime_session_not_found", request)
        try:
            result = await run_in_threadpool(service.get, session_id)
            body = _wire(result)
        except SessionNotFoundError:
            return _error("realtime_session_not_found", request)
        except SessionUnavailableError, ValueError, TypeError, OverflowError:
            return _error("realtime_session_unavailable", request, retryable=True)
        return JSONResponse(body, headers={"Cache-Control": "no-store"})

    @router.post(PREFIX + "/{session_id}/cancellations", operation_id="cancelRealtimeSession")
    async def cancel_session(request: Request, session_id: str) -> JSONResponse:
        service = get_service()
        if service is None:
            return _error("realtime_feature_disabled", request)
        if rejected(request):
            return _error("realtime_origin_rejected", request)
        try:
            identifier(session_id)
        except ValueError:
            return _error("realtime_session_not_found", request)
        try:
            key = realtime_idempotency_key(request)
            body = parse("RealtimeSessionCancelRequest", await _body(request))
        except ValueError, TimeoutError, ClientDisconnect, RecursionError:
            return _error("invalid_realtime_request", request)
        try:
            response = await _mutate(
                request, lambda: service.cancel(session_id, body["mode"], key), key
            )
        except SessionNotFoundError:
            return _error("realtime_session_not_found", request)
        except SessionRejectedError:
            return _error("realtime_session_unavailable", request, retryable=True)
        if isinstance(response, JSONResponse):
            return response
        headers = {"Cache-Control": "no-store"}
        if response["status"] == "draining":
            headers["Retry-After"] = _CANCEL_RETRY_AFTER
            return JSONResponse(response, status_code=202, headers=headers)
        if response["status"] in ("closed", "expired", "failed"):
            return JSONResponse(response, headers=headers)
        return _unknown_write(request, key)

    return router

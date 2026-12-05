"""Read the original realtime operation and accept an independent TTS cancellation."""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime

from fastapi import APIRouter, Request
from speechnexus_contracts import parse
from speechnexus_contracts.models import JobError, Operation
from speechnexus_contracts.realtime_models import RealtimeTerminalOperation
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse

from speechnexus_backend.speech.application.realtime_public_stream import RealtimePublicStream
from speechnexus_backend.speech.domain.public_jobs import identifier
from speechnexus_backend.speech.domain.realtime_sessions import (
    RealtimeOperation,
    SessionConflictError,
    SessionNotFoundError,
    SessionOutcomeUnknownError,
    SessionUnavailableError,
)
from speechnexus_backend.speech.interfaces.http.origin_policy import rejected_authority
from speechnexus_backend.speech.interfaces.http.unimplemented_errors import (
    OPERATION_NOT_IMPLEMENTED,
    operation_not_implemented_error,
)

_ERRORS = {
    "invalid_operation_cancellation": (
        400,
        "invalid_request_error",
        "Operation cancellation requires an empty body and valid key.",
        False,
    ),
    "realtime_origin_rejected": (
        403,
        "invalid_request_error",
        "The request authority is not allowed.",
        False,
    ),
    "operation_not_found": (404, "not_found_error", "The operation was not found.", False),
    "idempotency_conflict": (
        409,
        "invalid_request_error",
        "The idempotency key belongs to another operation.",
        False,
    ),
    "operation_cancellation_not_supported": (
        409,
        "invalid_request_error",
        "This operation does not support independent cancellation.",
        False,
    ),
    "operation_cancellation_keyless_outcome_unknown": (
        409,
        "invalid_request_error",
        "Read the original operation before submitting another cancellation.",
        False,
    ),
    "operation_cancellation_outcome_unknown": (
        503,
        "service_unavailable_error",
        "Reconcile with the original operation and idempotency key.",
        True,
    ),
    "operation_unavailable": (
        503,
        "service_unavailable_error",
        "The original operation is unavailable.",
        True,
    ),
}


def is_realtime_idempotency_key(value: str) -> bool:
    return 8 <= len(value) <= 128 and all(32 <= ord(char) < 127 for char in value)


def realtime_idempotency_key(request: Request) -> str | None:
    values = request.headers.getlist("idempotency-key")
    if not values:
        return None
    if len(values) != 1 or not is_realtime_idempotency_key(values[0]):
        raise ValueError("Invalid Idempotency-Key")
    return values[0]


def _error(code: str, request: Request) -> JSONResponse:
    status, kind, message, retryable = _ERRORS[code]
    return JSONResponse(
        parse(
            "ErrorResponse",
            {
                "error": {
                    "code": code,
                    "type": kind,
                    "message": message,
                    "param": None,
                    "request_id": str(request.state.request_id),
                    "retryable": retryable,
                }
            },
        ),
        status_code=status,
        headers={"Cache-Control": "no-store", "X-Should-Retry": str(retryable).lower()},
    )


def realtime_wire_time(value: datetime) -> str:
    if value.utcoffset() is None:
        raise SessionUnavailableError
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def realtime_operation_error(operation: RealtimeOperation) -> JobError | None:
    if operation.error_code is None:
        return None
    return {
        "code": operation.error_code,
        "message": "The original realtime operation failed.",
        "retryable": False,
        "param": None,
    }


def operation_wire(operation: RealtimeOperation) -> Operation:
    """Expose the owned state, timestamps and validated public receipt."""
    return parse(
        "Operation",
        {
            "id": operation.operation_id,
            "object": "nexus.operation",
            "kind": operation.kind,
            "status": operation.status,
            "cleanup_state": operation.cleanup_state,
            "session_id": operation.session_id,
            # Realtime retains the original execution for the life of this identity.
            "execution_revision": "1",
            "receipt": operation.receipt,
            "error": realtime_operation_error(operation),
            "created_at": realtime_wire_time(operation.created_at),
            "updated_at": realtime_wire_time(operation.updated_at),
        },
    )


def terminal_operation_reference(wire: Operation) -> RealtimeTerminalOperation | None:
    """Derive a terminal reference from the validated original Operation."""
    status = wire["status"]
    if status == "accepted" or status == "running":
        return None
    receipt = wire.get("receipt")
    return {
        "operation_id": wire["id"],
        "kind": wire["kind"],
        "status": status,
        "cleanup_state": wire["cleanup_state"],
        "receipt_id": receipt["receipt_id"] if receipt is not None else None,
    }


def create_realtime_operation_router(
    get_stream: Callable[[], RealtimePublicStream | None],
    *,
    allowed_hosts: frozenset[str],
    allowed_origins: frozenset[str],
) -> APIRouter:
    router = APIRouter(tags=["operations"], include_in_schema=False)

    @router.get("/v1/nexus/operations/{operation_id}", operation_id="getOperation")
    async def read_operation(request: Request, operation_id: str) -> JSONResponse:
        stream = get_stream()
        if stream is None:
            return operation_not_implemented_error(
                OPERATION_NOT_IMPLEMENTED, str(request.state.request_id)
            )
        try:
            identifier(operation_id)
        except ValueError:
            return _error("operation_not_found", request)
        try:
            operation = await stream.operation(operation_id)
            if operation.operation_id != operation_id:
                raise SessionUnavailableError
            document = operation_wire(operation)
        except SessionNotFoundError:
            return _error("operation_not_found", request)
        except SessionUnavailableError, ValueError, TypeError, OverflowError:
            return _error("operation_unavailable", request)
        return JSONResponse(document, headers={"Cache-Control": "no-store"})

    @router.post(
        "/v1/nexus/operations/{operation_id}/cancellations", operation_id="cancelOperation"
    )
    async def cancel_operation(request: Request, operation_id: str) -> JSONResponse:
        stream = get_stream()
        if stream is None:
            return _error("operation_unavailable", request)
        if rejected_authority(request.headers, allowed_hosts, allowed_origins) is not None:
            return _error("realtime_origin_rejected", request)
        try:
            identifier(operation_id)
        except ValueError:
            return _error("operation_not_found", request)
        try:
            key = realtime_idempotency_key(request)
            async with asyncio.timeout(5):
                async for chunk in request.stream():
                    if chunk:
                        return _error("invalid_operation_cancellation", request)
        except ClientDisconnect, TimeoutError, ValueError:
            return _error("invalid_operation_cancellation", request)

        try:
            result = await stream.cancel_tts_operation(operation_id, key)
            if result.operation_id != operation_id:
                raise SessionOutcomeUnknownError
            document = parse(
                "OperationCancellation",
                {
                    "operation_id": result.operation_id,
                    "accepted": result.accepted,
                    "status": result.status,
                    "cleanup_state": result.cleanup_state,
                    "cancellation_requested_at": realtime_wire_time(result.requested_at),
                },
            )
        except SessionNotFoundError:
            # The shared endpoint can also name a realtime operation owned by
            # another cancellation path. Its presence does not grant this write.
            try:
                await stream.operation(operation_id)
            except SessionNotFoundError:
                return _error("operation_not_found", request)
            except SessionUnavailableError:
                return _error("operation_unavailable", request)
            return _error("operation_cancellation_not_supported", request)
        except SessionConflictError:
            return _error("idempotency_conflict", request)
        except SessionOutcomeUnknownError, ValueError, TypeError, OverflowError:
            return _error(
                "operation_cancellation_outcome_unknown"
                if key is not None
                else "operation_cancellation_keyless_outcome_unknown",
                request,
            )
        except SessionUnavailableError:
            return _error("operation_unavailable", request)

        headers = {"Cache-Control": "no-store"}
        if result.accepted:
            headers["Retry-After"] = "1"
        return JSONResponse(document, status_code=202 if result.accepted else 200, headers=headers)

    return router

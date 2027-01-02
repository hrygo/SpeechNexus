"""HTTP routes for acoustic preflight, pause-split preview, v2 voices, and voice activations."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Request
from speechnexus_contracts import ContractValidationError, parse
from speechnexus_contracts.acoustic_voice_http import (
    validate_request,
    validate_response,
)
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse, Response

from speechnexus_backend.speech.application.acoustic_preflight import (
    AcousticInspectionService,
    AcousticServiceError,
)
from speechnexus_backend.speech.application.voice_activations import VoiceActivations
from speechnexus_backend.speech.application.voice_catalogue import VoiceFamilyCatalogue
from speechnexus_backend.speech.domain.publications import PublicationUnavailableError
from speechnexus_backend.speech.domain.voice_lifecycle import (
    VoiceActivationCommand,
    VoiceActivationConflictError,
    VoiceActivationUnavailableError,
    VoiceRevisionNotFoundError,
)
from speechnexus_backend.speech.interfaces.http.origin_policy import rejected_authority

ACOUSTIC_PREFLIGHT_PATH = "/v1/nexus/assets/{asset_id}/acoustic-preflight"
PAUSE_SPLIT_PREVIEW_PATH = "/v1/nexus/profiles/pause-split-preview"
VOICE_FAMILIES_V2_PATH = "/v2/nexus/voices"
VOICE_ACTIVATION_PATH = "/v1/nexus/voices/{voice_id}/revisions/{revision}/activations"

_MAX_BODY_BYTES = 16_384
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

_ERRORS: dict[str, tuple[int, str, str]] = {
    "invalid_acoustic_request": (
        400,
        "invalid_request_error",
        "The acoustic or voice request is invalid.",
    ),
    "origin_rejected": (
        403,
        "permission_error",
        "The request Host or Origin is not allowed.",
    ),
    "asset_not_found": (
        404,
        "not_found_error",
        "The referenced asset was not found.",
    ),
    "voice_not_found": (
        404,
        "not_found_error",
        "The voice revision was not found.",
    ),
    "asset_not_ready": (
        409,
        "invalid_request_error",
        "The referenced asset is not in ready state for acoustic analysis.",
    ),
    "voice_revision_retired": (
        409,
        "invalid_request_error",
        "A retired or disabled voice revision cannot be activated.",
    ),
    "voice_active_revision_conflict": (
        409,
        "invalid_request_error",
        "The current active voice revision does not match expected_active_revision.",
    ),
    "unsupported_acoustic_media": (
        422,
        "invalid_request_error",
        "Only bounded PCM16LE WAV or raw PCM audio is supported for acoustic analysis.",
    ),
    "acoustic_service_unavailable": (
        503,
        "service_unavailable_error",
        "The acoustic inspection service is unavailable.",
    ),
    "voice_catalogue_unavailable": (
        503,
        "service_unavailable_error",
        "The voice catalogue is unavailable.",
    ),
    "voice_activation_unavailable": (
        503,
        "service_unavailable_error",
        "Voice revision activation storage is unavailable.",
    ),
}


def _iso_utc(us: int) -> str:
    return (_EPOCH + timedelta(microseconds=us)).isoformat().replace("+00:00", "Z")


def _parse_json_strict(raw: bytes) -> Any:
    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in items:
            if key in result:
                raise ValueError("Duplicate JSON key")
            result[key] = value
        return result

    def constant(_: str) -> Any:
        raise ValueError("Nonfinite JSON number")

    return json.loads(raw.decode("utf-8"), object_pairs_hook=pairs, parse_constant=constant)


async def _read_bounded_body(request: Request, *, allow_empty: bool) -> bytes:
    lengths = request.headers.getlist("content-length")
    if len(lengths) > 1:
        raise ContractValidationError("Duplicate Content-Length header")
    if lengths:
        try:
            declared = int(lengths[0])
        except ValueError:
            raise ContractValidationError("Invalid Content-Length header") from None
        if declared < 0 or declared > _MAX_BODY_BYTES:
            raise ContractValidationError("Request body exceeds byte limit")
    chunks: list[bytes] = []
    size = 0
    async with asyncio.timeout(2):
        while True:
            message = await request.receive()
            if message["type"] != "http.request":
                raise ContractValidationError("Unexpected ASGI message")
            part = message.get("body", b"")
            if part:
                size += len(part)
                if size > _MAX_BODY_BYTES:
                    raise ContractValidationError("Request body exceeds byte limit")
                chunks.append(part)
            if not message.get("more_body", False):
                break
    raw = b"".join(chunks)
    if not raw and not allow_empty:
        raise ContractValidationError("Request body is required")
    return raw


def _single_query(request: Request) -> dict[str, str]:
    if len(request.scope.get("query_string", b"")) > 4096:
        raise ContractValidationError("Query string too long")
    query: dict[str, str] = {}
    for key, value in request.query_params.multi_items():
        if key in query:
            raise ContractValidationError("Duplicate query parameter")
        query[key] = value
    return query


def _single_headers(request: Request, *, require_idempotency: bool = False) -> dict[str, str]:
    headers: dict[str, str] = {}
    req_ids = request.headers.getlist("x-request-id")
    if len(req_ids) > 1:
        raise ContractValidationError("Duplicate X-Request-ID header")
    if req_ids:
        headers["x-request-id"] = req_ids[0]
    if require_idempotency:
        keys = request.headers.getlist("idempotency-key")
        if len(keys) != 1 or not keys[0]:
            raise ContractValidationError("Idempotency-Key header is required")
        headers["idempotency-key"] = keys[0]
    return headers


def _error(code: str, request_id: str, operation: str) -> JSONResponse:
    if code not in _ERRORS:
        code = "acoustic_service_unavailable"
    status, kind, message = _ERRORS[code]
    retryable = status == 503
    headers = {"Cache-Control": "no-store", "X-Should-Retry": str(retryable).lower()}
    if status == 503:
        headers["Retry-After"] = "2"
    body = parse(
        "ErrorResponse",
        {
            "error": {
                "code": code,
                "type": kind,
                "message": message,
                "param": None,
                "request_id": request_id,
                "retryable": retryable,
            }
        },
    )
    validate_response(operation, status, {"body": body, "headers": headers})
    return JSONResponse(status_code=status, headers=headers, content=body)


def create_acoustic_voice_router(
    get_acoustic: Callable[[], AcousticInspectionService | None],
    get_voices: Callable[[], VoiceFamilyCatalogue | None],
    get_activations: Callable[[], VoiceActivations | None],
    *,
    allowed_hosts: tuple[str, ...] = (),
    allowed_origins: tuple[str, ...] = (),
) -> APIRouter:
    router = APIRouter(tags=["voices"])
    hosts_set = frozenset(allowed_hosts)
    origins_set = frozenset(allowed_origins)

    @router.post(ACOUSTIC_PREFLIGHT_PATH, operation_id="runAssetAcousticPreflight")
    async def run_asset_acoustic_preflight(request: Request, asset_id: str) -> Response:
        request_id = str(request.state.request_id)
        operation = "runAssetAcousticPreflight"
        if rejected_authority(request.headers, hosts_set, origins_set) is not None:
            return _error("origin_rejected", request_id, operation)
        try:
            query = _single_query(request)
            if query:
                raise ContractValidationError("Unexpected query parameter")
            headers = _single_headers(request)
            raw = await _read_bounded_body(request, allow_empty=True)
            body_obj: dict[str, Any] = _parse_json_strict(raw) if raw else {}
            if not isinstance(body_obj, dict):
                raise ContractValidationError("Request body must be a JSON object")
            envelope: dict[str, Any] = {
                "path": {"asset_id": asset_id},
                "query": {},
                "headers": headers,
            }
            if raw:
                envelope["body"] = body_obj
            validate_request(operation, envelope)
        except (
            ContractValidationError,
            ValueError,
            UnicodeDecodeError,
            TimeoutError,
            ClientDisconnect,
        ):
            return _error("invalid_acoustic_request", request_id, operation)

        service = get_acoustic()
        if service is None:
            return _error("acoustic_service_unavailable", request_id, operation)
        try:
            result = await run_in_threadpool(
                lambda: service.run_preflight(
                    asset_id,
                    min_snr_db=float(body_obj.get("min_snr_db", 25.0)),
                    max_peak_dbtp=float(body_obj.get("max_peak_dbtp", -1.0)),
                    max_rt60_s=float(body_obj.get("max_rt60_s", 0.40)),
                    min_speech_ratio=float(body_obj.get("min_speech_ratio", 0.75)),
                )
            )
            validate_response(
                operation, 200, {"body": result, "headers": {"X-Request-ID": request_id}}
            )
        except AcousticServiceError as error:
            return _error(error.code, request_id, operation)
        except ContractValidationError, ValueError:
            return _error("acoustic_service_unavailable", request_id, operation)
        return JSONResponse(content=result, headers={"Cache-Control": "no-store"})

    @router.post(PAUSE_SPLIT_PREVIEW_PATH, operation_id="previewPauseSplit")
    async def preview_pause_split(request: Request) -> Response:
        request_id = str(request.state.request_id)
        operation = "previewPauseSplit"
        if rejected_authority(request.headers, hosts_set, origins_set) is not None:
            return _error("origin_rejected", request_id, operation)
        try:
            query = _single_query(request)
            if query:
                raise ContractValidationError("Unexpected query parameter")
            headers = _single_headers(request)
            raw = await _read_bounded_body(request, allow_empty=False)
            body_obj = _parse_json_strict(raw)
            if not isinstance(body_obj, dict):
                raise ContractValidationError("Request body must be a JSON object")
            validate_request(
                operation,
                {"path": {}, "query": {}, "headers": headers, "body": body_obj},
            )
        except (
            ContractValidationError,
            ValueError,
            UnicodeDecodeError,
            TimeoutError,
            ClientDisconnect,
        ):
            return _error("invalid_acoustic_request", request_id, operation)

        service = get_acoustic()
        if service is None:
            return _error("acoustic_service_unavailable", request_id, operation)
        try:
            result = await run_in_threadpool(
                lambda: service.preview_pause_split(
                    str(body_obj["asset_id"]),
                    vad_pause_threshold_ms=int(body_obj["vad_pause_threshold_ms"]),
                )
            )
            validate_response(
                operation, 200, {"body": result, "headers": {"X-Request-ID": request_id}}
            )
        except AcousticServiceError as error:
            return _error(error.code, request_id, operation)
        except ContractValidationError, ValueError:
            return _error("acoustic_service_unavailable", request_id, operation)
        return JSONResponse(content=result, headers={"Cache-Control": "no-store"})

    @router.get(VOICE_FAMILIES_V2_PATH, operation_id="listVoiceFamiliesV2")
    async def list_voice_families_v2(request: Request) -> Response:
        request_id = str(request.state.request_id)
        operation = "listVoiceFamiliesV2"
        try:
            query = _single_query(request)
            headers = _single_headers(request)
            raw = await _read_bounded_body(request, allow_empty=True)
            if raw:
                raise ContractValidationError("GET accepts no request body")
            parsed_query: dict[str, Any] = dict(query)
            if "limit" in query:
                if not query["limit"].isdigit():
                    raise ContractValidationError("limit must be an integer")
                parsed_query["limit"] = int(query["limit"])
            validate_request(
                operation,
                {"path": {}, "query": parsed_query, "headers": headers},
            )
        except ContractValidationError, ValueError, TimeoutError, ClientDisconnect:
            return _error("invalid_acoustic_request", request_id, operation)

        catalogue = get_voices()
        if catalogue is None:
            return _error("voice_catalogue_unavailable", request_id, operation)
        try:
            result = await run_in_threadpool(
                lambda: catalogue.list_voice_families_v2(
                    language=query.get("language"),
                    source_type=query.get("source_type"),
                    limit=int(parsed_query.get("limit", 20)),
                    cursor=query.get("cursor"),
                )
            )
            validate_response(
                operation, 200, {"body": result, "headers": {"X-Request-ID": request_id}}
            )
        except PublicationUnavailableError, ContractValidationError, ValueError:
            return _error("voice_catalogue_unavailable", request_id, operation)
        return JSONResponse(content=result, headers={"Cache-Control": "no-store"})

    @router.post(VOICE_ACTIVATION_PATH, operation_id="activateVoiceRevision")
    async def activate_voice_revision(request: Request, voice_id: str, revision: str) -> Response:
        request_id = str(request.state.request_id)
        operation = "activateVoiceRevision"
        if rejected_authority(request.headers, hosts_set, origins_set) is not None:
            return _error("origin_rejected", request_id, operation)
        try:
            query = _single_query(request)
            if query:
                raise ContractValidationError("Unexpected query parameter")
            headers = _single_headers(request, require_idempotency=True)
            raw = await _read_bounded_body(request, allow_empty=False)
            body_obj = _parse_json_strict(raw)
            if not isinstance(body_obj, dict):
                raise ContractValidationError("Request body must be a JSON object")
            validate_request(
                operation,
                {
                    "path": {"voice_id": voice_id, "revision": revision},
                    "query": {},
                    "headers": headers,
                    "body": body_obj,
                },
            )
            command = VoiceActivationCommand(
                voice_id=voice_id,
                revision=revision,
                expected_active_revision=body_obj["expected_active_revision"],
                reason=body_obj.get("reason"),
                request_id=request_id,
            )
        except (
            ContractValidationError,
            ValueError,
            UnicodeDecodeError,
            TimeoutError,
            ClientDisconnect,
        ):
            return _error("invalid_acoustic_request", request_id, operation)

        activations = get_activations()
        if activations is None:
            return _error("voice_activation_unavailable", request_id, operation)
        try:
            receipt = await run_in_threadpool(activations.activate, command)
            payload = {
                "object": "nexus.voice_activation",
                "voice_id": receipt.voice_id,
                "active_revision": receipt.active_revision,
                "previous_active_revision": receipt.previous_active_revision,
                "revision_id": receipt.revision_id,
                "updated_at": _iso_utc(receipt.updated_at_us),
                "replayed": receipt.replayed,
            }
            validate_response(
                operation, 200, {"body": payload, "headers": {"X-Request-ID": request_id}}
            )
        except VoiceRevisionNotFoundError:
            return _error("voice_not_found", request_id, operation)
        except VoiceActivationConflictError as error:
            return _error(error.code, request_id, operation)
        except VoiceActivationUnavailableError, ContractValidationError, ValueError:
            return _error("voice_activation_unavailable", request_id, operation)
        return JSONResponse(content=payload, headers={"Cache-Control": "no-store"})

    return router

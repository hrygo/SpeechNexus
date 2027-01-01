"""Transport-only client for the execution gateway control plane.

This module does not admit work. It does not choose a binding or workspace, derive a
lease/attempt/stage identity, allocate fencing tokens, build commands, dispatch schedules
or release budgets. A caller must already hold the exact admitted facts and pass a
complete ``SubmitExecutionRequest``; the gateway validates those facts against its own
authoritative tables.

The submit POST is never retried here. A connection failure or timeout after the request
may have reached the gateway is outcome-unknown, so the caller must query the original
submit intent instead of creating a second execution. Read-only calls (``query``,
``staging_result`` and ``audio_staging_result``) use the explicit retry policy.

Credentials and object bytes never appear in exception messages. The private result
reader accepts only a configured bucket and a version-pinned object, then verifies the
declared length and SHA-256 before returning bytes.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import ssl
import uuid
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Literal, cast
from urllib.parse import quote, urlsplit

import httpx
from minio import Minio
from minio.error import S3Error
from pydantic import SecretStr
from speechnexus_contracts.execution import parse
from speechnexus_contracts.execution_models import (
    ArtifactStorageReference,
    AsrReadinessObservation,
    ExecutionAudioStagingResultResponse,
    ExecutionRecoveryStatusResponse,
    ExecutionStagingResultResponse,
    ExecutionStatusResponse,
    RealtimeReadinessObservation,
    RealtimeReadinessPool,
    SubmitExecutionRequest,
    SubmitExecutionResponse,
    TtsConfigurationEvidence,
    TtsReadinessObservation,
)
from urllib3.response import BaseHTTPResponse

from speechnexus_backend.runtimes.settings import Settings
from speechnexus_backend.speech.domain.binding_disable_intent import DisableExecutionTarget
from speechnexus_backend.speech.domain.tts_settlement import AbortReason, TtsSettlementTarget
from speechnexus_backend.speech.infrastructure.assets_minio import _FixedOriginHTTP

_SUBMIT_PATH = "/internal/v1/executions/submit"
_REALTIME_PREPARE_PATH = "/internal/v1/executions/realtime/prepare"
_EXECUTION_PATH = "/internal/v1/executions/"
_REALTIME_EXECUTION_PATH = _EXECUTION_PATH + "realtime/"
_IDENTIFIER = re.compile(r"^[a-z0-9][a-z0-9._:-]{1,126}[a-z0-9]$")
_SHA256 = re.compile(r"sha256:[0-9a-f]{64}")
_MAX_RESULT_BYTES = 4 * 1024 * 1024
_MAX_RESULT_OBJECT_BYTES = 64 * 1024 * 1024

GatewayFailureKind = Literal["connection", "timeout", "rejected", "server", "invalid_response"]


class GatewayExecutionError(Exception):
    """Base class for a classified gateway call failure; safe to log."""

    kind: GatewayFailureKind

    def __init__(
        self,
        message: str,
        *,
        request_may_have_run: bool,
        status_code: int | None = None,
        gateway_code: str | None = None,
        recovery: str | None = None,
        retryable: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.request_may_have_run = request_may_have_run
        self.status_code = status_code
        self.gateway_code = gateway_code
        self.recovery = recovery
        self.retryable = retryable


class GatewayConnectionError(GatewayExecutionError):
    """The TCP/TLS connection failed; the gateway did not answer."""

    kind = "connection"


class GatewayTimeoutError(GatewayExecutionError):
    """The call exceeded its configured deadline."""

    kind = "timeout"


class GatewayRejectedError(GatewayExecutionError):
    """A 4xx answer: the request is invalid, unauthenticated or conflicts with authority."""

    kind = "rejected"


class GatewayServerError(GatewayExecutionError):
    """A 5xx answer: the gateway or its control store could not complete the call."""

    kind = "server"


class GatewayResponseError(GatewayExecutionError):
    """The answer was not a valid, bounded execution-control response."""

    kind = "invalid_response"


class GatewayResultObjectError(Exception):
    """A private result object was unavailable, out of scope or failed verification."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(f"execution result object: {code}")


def _nonfinite(value: str) -> Any:
    raise ValueError("Nonfinite gateway response value")


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate gateway response field")
        result[key] = value
    return result


def _json_object(raw: bytes) -> dict[str, Any]:
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_nonfinite)
    if not isinstance(value, dict):
        raise ValueError("Gateway response must be a JSON object")
    return cast(dict[str, Any], value)


def _base_url(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("Configure an explicit execution-gateway base URL")
    parsed = urlsplit(value)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Configure an explicit execution-gateway base URL")
    return f"{parsed.scheme}://{parsed.netloc}"


def _identifier(value: str) -> str:
    if not isinstance(value, str) or _IDENTIFIER.fullmatch(value) is None:
        raise ValueError("Invalid execution identifier")
    return value


class GatewayExecutionClient:
    """One authenticated HTTP client for submit, query and private result reads.

    ``timeout_seconds``, ``max_retries`` and ``backoff_seconds`` are explicit
    constructor inputs; they are not hidden defaults inside individual calls. The retry
    budget applies only to idempotent reads. Every submit attempt is single-shot.
    """

    def __init__(
        self,
        *,
        base_url: str,
        credential: SecretStr,
        timeout_seconds: float,
        max_retries: int,
        backoff_seconds: float,
        max_response_bytes: int = 1_048_576,
        ssl_context: ssl.SSLContext | None = None,
        _transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not isinstance(credential, SecretStr) or not credential.get_secret_value():
            raise ValueError("Configure a non-empty execution-gateway component credential")
        if (
            type(timeout_seconds) not in (int, float)
            or not 0 < timeout_seconds <= 600
            or type(max_retries) is not int
            or not 0 <= max_retries <= 5
            or type(backoff_seconds) not in (int, float)
            or not 0 <= backoff_seconds <= 10
            or type(max_response_bytes) is not int
            or not 1024 <= max_response_bytes <= 4_194_304
        ):
            raise ValueError("Configure bounded execution-gateway timeouts and retries")
        if ssl_context is not None and (
            not ssl_context.check_hostname or ssl_context.verify_mode != ssl.CERT_REQUIRED
        ):
            raise ValueError("Configure a TLS context that verifies the execution-gateway peer")
        self._base_url = _base_url(base_url)
        self._credential = credential
        self._timeout = float(timeout_seconds)
        self._max_retries = max_retries
        self._backoff = float(backoff_seconds)
        self._max_response_bytes = max_response_bytes
        self._client = httpx.AsyncClient(
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(self._timeout),
            transport=_transport,
            verify=True if ssl_context is None else ssl_context,
        )

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        ssl_context: ssl.SSLContext | None = None,
        _transport: httpx.AsyncBaseTransport | None = None,
    ) -> GatewayExecutionClient:
        """Build from deployment settings; credentials stay in ``SecretStr``."""
        if (
            settings.execution_gateway_base_url is None
            or settings.execution_gateway_component_credential is None
        ):
            raise ValueError("Execution gateway client is not configured")
        return cls(
            base_url=str(settings.execution_gateway_base_url),
            credential=settings.execution_gateway_component_credential,
            timeout_seconds=settings.execution_gateway_timeout_seconds,
            max_retries=settings.execution_gateway_max_retries,
            backoff_seconds=settings.execution_gateway_backoff_seconds,
            max_response_bytes=settings.execution_gateway_max_response_bytes,
            ssl_context=ssl_context,
            _transport=_transport,
        )

    async def __aenter__(self) -> GatewayExecutionClient:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def submit(self, request: SubmitExecutionRequest) -> SubmitExecutionResponse:
        """Persist one already-admitted execution; never retried by this client."""
        return await self._submit_request(_SUBMIT_PATH, request)

    async def prepare_realtime(self, request: SubmitExecutionRequest) -> SubmitExecutionResponse:
        """Persist the original stage before opening; query by the same ID if uncertain."""
        receipt = await self._submit_request(_REALTIME_PREPARE_PATH, request)
        try:
            deadline_matches = datetime.fromisoformat(receipt["deadline_at"]) == (
                datetime.fromisoformat(request["deadline_at"])
            )
        except ValueError:
            raise self._invalid_response() from None
        if not deadline_matches or any(
            receipt.get(name) != value
            for name, value in request.items()
            if name not in {"command", "deadline_at", "max_output_audio_ms"}
        ):
            raise self._invalid_response()
        return receipt

    async def _submit_request(
        self, path: str, request: SubmitExecutionRequest
    ) -> SubmitExecutionResponse:
        validated = parse("SubmitExecutionRequest", request)
        body = json.dumps(
            validated, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
        payload = await self._send("POST", path, body=body, idempotent=False)
        try:
            return parse("SubmitExecutionResponse", payload)
        except ValueError:
            raise self._invalid_response() from None

    async def submit_document(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """Send one already-built submit document without reinterpreting its schema.

        The dispatcher adapter owns the frozen request document and only needs the
        shared transport, response bound and failure classification from this client.
        """
        if not isinstance(body, Mapping):
            raise ValueError("Execution submission must be an object")
        submit_intent_id = body.get("submit_intent_id")
        if not isinstance(submit_intent_id, str):
            raise ValueError("Execution submission has no stable identity")
        _identifier(submit_intent_id)
        try:
            encoded = json.dumps(
                body, ensure_ascii=False, separators=(",", ":"), allow_nan=False
            ).encode("utf-8")
        except TypeError, ValueError:
            raise ValueError("Execution submission is not strict JSON") from None
        return await self._send("POST", _SUBMIT_PATH, body=encoded, idempotent=False)

    async def query_tts_configuration_evidence(
        self, *, pool_id: Literal["tts-batch", "tts-realtime"] | None = None
    ) -> TtsConfigurationEvidence:
        """Read the authenticated, schema-validated live gateway TTS configuration."""
        path = "/internal/v1/tts-configuration-evidence"
        if pool_id is not None:
            if pool_id not in ("tts-batch", "tts-realtime"):
                raise ValueError("Invalid TTS configuration evidence pool")
            path += "?pool_id=" + pool_id
        payload = await self._send("GET", path, body=None, idempotent=True)
        try:
            return parse("TtsConfigurationEvidence", payload)
        except ValueError:
            raise self._invalid_response() from None

    async def query_asr_readiness_observation(self) -> AsrReadinessObservation:
        """Read fresh native directory evidence for the running file ASR worker."""
        payload = await self._send(
            "GET",
            "/internal/v1/asr-readiness-observation",
            body=None,
            idempotent=True,
            require_uncached=True,
        )
        try:
            return parse("AsrReadinessObservation", payload)
        except ValueError:
            raise self._invalid_response() from None

    async def query_tts_readiness_observation(self) -> TtsReadinessObservation:
        """Read a fresh native model-directory observation from the serving gateway."""
        payload = await self._send(
            "GET", "/internal/v1/tts-readiness-observation", body=None, idempotent=True
        )
        try:
            return parse("TtsReadinessObservation", payload)
        except ValueError:
            raise self._invalid_response() from None

    async def query_realtime_readiness_observation(
        self, pool_id: RealtimeReadinessPool, *, instance_id: str | None = None
    ) -> RealtimeReadinessObservation:
        if pool_id not in ("asr-realtime", "tts-realtime"):
            raise ValueError("Invalid realtime readiness pool")
        path = f"/internal/v1/realtime-readiness-observation/{pool_id}"
        if instance_id is not None:
            path += "?instance_id=" + quote(_identifier(instance_id), safe="")
        payload = await self._send(
            "GET",
            path,
            body=None,
            idempotent=True,
            require_uncached=True,
        )
        try:
            observation = parse("RealtimeReadinessObservation", payload)
            if observation["pool_id"] != pool_id:
                raise ValueError("Realtime readiness replied for another pool")
            if instance_id is not None and observation["instance_id"] != instance_id:
                raise ValueError("Realtime readiness replied for another instance")
            return observation
        except ValueError:
            raise self._invalid_response() from None

    async def query(self, submit_intent_id: str) -> ExecutionStatusResponse:
        """Read authoritative execution state by the original submit identity."""
        path = _EXECUTION_PATH + quote(_identifier(submit_intent_id), safe="")
        payload = await self._send("GET", path, body=None, idempotent=True)
        try:
            return parse("ExecutionStatusResponse", payload)
        except ValueError:
            raise self._invalid_response() from None

    async def query_abort_recovery(
        self, submit_intent_id: str, *, realtime_only: bool = False
    ) -> ExecutionRecoveryStatusResponse:
        """Read the original abort receipt without changing the legacy representation."""
        identity = quote(_identifier(submit_intent_id), safe="")
        path = (
            f"{_REALTIME_EXECUTION_PATH}{identity}/recovery"
            if realtime_only
            else _EXECUTION_PATH + identity
        )
        payload = await self._send(
            "GET",
            path,
            body=None,
            idempotent=True,
            accept="application/vnd.speechnexus.execution-recovery.v1+json",
        )
        try:
            return parse("ExecutionRecoveryStatusResponse", payload)
        except ValueError:
            raise self._invalid_response() from None

    async def abort(self, target: DisableExecutionTarget) -> ExecutionStatusResponse:
        """Request one abort for the persisted target; a timeout remains unknown."""
        request = parse("AbortExecutionRequest", target.abort_payload())
        body = json.dumps(request, separators=(",", ":"), allow_nan=False).encode("utf-8")
        path = _EXECUTION_PATH + quote(_identifier(target.submit_intent_id), safe="") + "/abort"
        payload = await self._send("POST", path, body=body, idempotent=False)
        return self._target_status(payload, target)

    async def abort_idempotent(self, target: DisableExecutionTarget) -> ExecutionStatusResponse:
        """Use the versioned durable abort endpoint; never fall back to legacy abort."""
        request = parse("AbortExecutionRequest", target.abort_payload())
        body = json.dumps(request, separators=(",", ":"), allow_nan=False).encode("utf-8")
        path = (
            _EXECUTION_PATH
            + quote(_identifier(target.submit_intent_id), safe="")
            + "/abort-intents"
        )
        payload = await self._send("POST", path, body=body, idempotent=False)
        return self._target_status(payload, target)

    async def abort_intent(
        self,
        submit_intent_id: str,
        *,
        operation_id: str,
        attempt_id: str,
        fencing_token: int,
        reason: str,
        wait_timeout_ms: int,
        realtime_only: bool = False,
    ) -> ExecutionStatusResponse:
        """Persist and recover one abort against its original execution identity."""
        submit_intent_id = _identifier(submit_intent_id)
        try:
            request = parse(
                "AbortExecutionRequest",
                {
                    "operation_id": operation_id,
                    "attempt_id": attempt_id,
                    "fencing_token": fencing_token,
                    "reason": reason,
                    "wait_timeout_ms": wait_timeout_ms,
                },
            )
        except ValueError:
            raise ValueError("Invalid abort request") from None
        body = json.dumps(request, separators=(",", ":"), allow_nan=False).encode("utf-8")
        prefix = _REALTIME_EXECUTION_PATH if realtime_only else _EXECUTION_PATH
        path = prefix + quote(submit_intent_id, safe="") + "/abort-intents"
        payload = await self._send("POST", path, body=body, idempotent=False)
        try:
            response = parse("ExecutionStatusResponse", payload)
        except ValueError:
            raise self._invalid_response() from None
        if (
            payload.get("submit_intent_id") != submit_intent_id
            or payload.get("operation_id") != operation_id
            or payload.get("attempt_id") != attempt_id
            or payload.get("fencing_token") != fencing_token
        ):
            raise self._invalid_response()
        return response

    async def query_disable_target(self, target: DisableExecutionTarget) -> ExecutionStatusResponse:
        """Recover only the authoritative original execution, with full identity checks."""
        path = _EXECUTION_PATH + quote(_identifier(target.submit_intent_id), safe="")
        payload = await self._send("GET", path, body=None, idempotent=True)
        return self._target_status(payload, target)

    async def abort_tts(
        self, target: TtsSettlementTarget, *, reason: AbortReason, wait_timeout_ms: int
    ) -> ExecutionStatusResponse:
        """Replay the exact durable TTS abort against its original execution identity."""
        request = parse(
            "AbortExecutionRequest",
            {
                "operation_id": target.operation_id,
                "attempt_id": target.attempt_id,
                "fencing_token": target.fencing_token,
                "reason": reason,
                "wait_timeout_ms": wait_timeout_ms,
            },
        )
        body = json.dumps(request, separators=(",", ":"), allow_nan=False).encode("utf-8")
        path = (
            _EXECUTION_PATH
            + quote(_identifier(target.submit_intent_id), safe="")
            + "/abort-intents"
        )
        payload = await self._send("POST", path, body=body, idempotent=False)
        return self._target_status(payload, target)

    async def query_tts_target(self, target: TtsSettlementTarget) -> ExecutionStatusResponse:
        path = _EXECUTION_PATH + quote(_identifier(target.submit_intent_id), safe="")
        payload = await self._send("GET", path, body=None, idempotent=True)
        return self._target_status(payload, target)

    def _target_status(
        self, payload: dict[str, Any], target: DisableExecutionTarget | TtsSettlementTarget
    ) -> ExecutionStatusResponse:
        try:
            response = parse("ExecutionStatusResponse", payload)
            for name in (
                "submit_intent_id",
                "operation_id",
                "attempt_id",
                "lease_id",
                "stage_id",
                "workspace_id",
                "pool_id",
                "gateway_id",
                "host_node_id",
                "instance_id",
                "instance_generation",
                "binding_revision_id",
                "policy_revision_id",
                "voice_revision_id",
                "fencing_token",
                "command_digest",
            ):
                if payload.get(name) != getattr(target, name):
                    raise ValueError("abort response identity mismatch")
            return response
        except ValueError:
            raise self._invalid_response() from None

    async def query_document(self, submit_intent_id: str) -> dict[str, Any]:
        """Read the authoritative execution document without a schema projection."""
        path = _EXECUTION_PATH + quote(_identifier(submit_intent_id), safe="")
        return await self._send("GET", path, body=None, idempotent=True)

    async def staging_result(self, submit_intent_id: str) -> ExecutionStagingResultResponse:
        """Read the private JSON result receipt without publishing or executing."""
        path = _EXECUTION_PATH + quote(_identifier(submit_intent_id), safe="") + "/staging-result"
        payload = await self._send("GET", path, body=None, idempotent=True)
        try:
            return parse("ExecutionStagingResultResponse", payload)
        except ValueError:
            raise self._invalid_response() from None

    async def audio_staging_result(
        self, submit_intent_id: str
    ) -> ExecutionAudioStagingResultResponse:
        """Read the private audio result receipt without publishing or executing."""
        path = (
            _EXECUTION_PATH
            + quote(_identifier(submit_intent_id), safe="")
            + "/audio-staging-result"
        )
        payload = await self._send("GET", path, body=None, idempotent=True)
        try:
            return parse("ExecutionAudioStagingResultResponse", payload)
        except ValueError:
            raise self._invalid_response() from None

    async def staging_result_document(
        self, submit_intent_id: str, *, audio: bool
    ) -> dict[str, Any]:
        """Read one private staging-result document through the shared transport."""
        suffix = "/audio-staging-result" if audio else "/staging-result"
        path = _EXECUTION_PATH + quote(_identifier(submit_intent_id), safe="") + suffix
        return await self._send("GET", path, body=None, idempotent=True)

    @staticmethod
    def _invalid_response() -> GatewayResponseError:
        return GatewayResponseError(
            "the execution gateway returned a response outside the frozen schema",
            request_may_have_run=True,
        )

    async def _send(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None,
        idempotent: bool,
        accept: str = "application/json",
        require_uncached: bool = False,
    ) -> dict[str, Any]:
        attempts = self._max_retries + 1 if idempotent else 1
        for attempt in range(attempts):
            try:
                return await self._attempt(
                    method, path, body, accept=accept, require_uncached=require_uncached
                )
            except (GatewayConnectionError, GatewayTimeoutError, GatewayServerError) as error:
                if attempt + 1 >= attempts or not self._retryable(error):
                    raise
                await asyncio.sleep(self._backoff * (2**attempt))
        raise AssertionError("unreachable retry loop")

    @staticmethod
    def _retryable(error: GatewayExecutionError) -> bool:
        if isinstance(error, GatewayServerError):
            return error.retryable is not False
        return True

    async def _attempt(
        self,
        method: str,
        path: str,
        body: bytes | None,
        *,
        accept: str,
        require_uncached: bool,
    ) -> dict[str, Any]:
        headers = {
            "Authorization": "Bearer " + self._credential.get_secret_value(),
            "Accept": accept,
            "Accept-Encoding": "identity",
            "X-Request-ID": uuid.uuid4().hex,
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        if require_uncached:
            headers["Cache-Control"] = "no-store"
        sent = False
        try:
            async with asyncio.timeout(self._timeout):
                async with self._client.stream(
                    method, self._base_url + path, headers=headers, content=body
                ) as response:
                    sent = True
                    raw = await self._read_bounded(response)
                    status = response.status_code
                    if 200 <= status < 300:
                        if status != 200:
                            raise GatewayResponseError(
                                "the execution gateway returned an unexpected success status",
                                request_may_have_run=True,
                                status_code=status,
                            )
                        self._check_success_headers(response, raw, expected_media=accept)
                        if require_uncached and (
                            response.headers.get_list("Cache-Control") != ["no-store"]
                            or response.headers.get_list("X-Request-ID")
                            != [headers["X-Request-ID"]]
                        ):
                            raise self._invalid_response()
                        return _json_object(raw)
                    details = self._error_details(raw) if status >= 400 else None
                    if 400 <= status < 500:
                        code, recovery, retryable = details or (None, None, False)
                        raise GatewayRejectedError(
                            "the execution gateway rejected the request",
                            request_may_have_run=True,
                            status_code=status,
                            gateway_code=code,
                            recovery=recovery,
                            retryable=retryable,
                        )
                    if 500 <= status < 600:
                        code, recovery, retryable = details or (None, None, True)
                        raise GatewayServerError(
                            "the execution gateway could not complete the request",
                            request_may_have_run=True,
                            status_code=status,
                            gateway_code=code,
                            recovery=recovery,
                            retryable=retryable,
                        )
                    raise GatewayResponseError(
                        "the execution gateway returned an unexpected status",
                        request_may_have_run=True,
                        status_code=status,
                    )
        except GatewayExecutionError:
            raise
        except TimeoutError:
            raise GatewayTimeoutError(
                "the execution gateway did not answer before the deadline",
                request_may_have_run=sent or method == "POST",
            ) from None
        except httpx.ConnectTimeout:
            raise GatewayTimeoutError(
                "the execution gateway connection timed out", request_may_have_run=False
            ) from None
        except httpx.ConnectError:
            raise GatewayConnectionError(
                "the execution gateway is unreachable", request_may_have_run=False
            ) from None
        except httpx.TimeoutException:
            raise GatewayTimeoutError(
                "the execution gateway did not answer before the deadline",
                request_may_have_run=True,
            ) from None
        except httpx.HTTPError:
            raise GatewayConnectionError(
                "the execution gateway connection failed", request_may_have_run=True
            ) from None
        except ValueError, UnicodeError, RecursionError:
            raise GatewayResponseError(
                "the execution gateway returned an invalid response",
                request_may_have_run=sent,
            ) from None

    async def _read_bounded(self, response: httpx.Response) -> bytes:
        if response.is_stream_consumed:
            # ``MockTransport`` (and an already-buffered response) delivers bytes that
            # were read before this client saw the response. Real transport streams.
            preloaded = response.content
            if len(preloaded) > self._max_response_bytes:
                raise GatewayResponseError(
                    "the execution gateway response exceeded its bound",
                    request_may_have_run=True,
                    status_code=response.status_code,
                )
            return preloaded
        buffer = bytearray()
        async for chunk in response.aiter_raw():
            if len(buffer) + len(chunk) > self._max_response_bytes:
                raise GatewayResponseError(
                    "the execution gateway response exceeded its bound",
                    request_may_have_run=True,
                    status_code=response.status_code,
                )
            buffer.extend(chunk)
        return bytes(buffer)

    def _check_success_headers(
        self, response: httpx.Response, raw: bytes, *, expected_media: str = "application/json"
    ) -> None:
        encodings = response.headers.get_list("content-encoding")
        if encodings not in ([], ["identity"]):
            raise GatewayResponseError(
                "the execution gateway response used an unexpected encoding",
                request_may_have_run=True,
                status_code=response.status_code,
            )
        content_types = response.headers.get_list("content-type")
        if len(content_types) != 1:
            raise GatewayResponseError(
                "the execution gateway response had no single content type",
                request_may_have_run=True,
                status_code=response.status_code,
            )
        media = [part.strip().lower() for part in content_types[0].split(";")]
        if media[0] != expected_media or any(
            part not in ("charset=utf-8", 'charset="utf-8"') for part in media[1:]
        ):
            raise GatewayResponseError(
                "the execution gateway response was not JSON",
                request_may_have_run=True,
                status_code=response.status_code,
            )
        lengths = response.headers.get_list("content-length")
        if lengths and (
            len(lengths) != 1
            or re.fullmatch(r"[0-9]{1,8}", lengths[0]) is None
            or int(lengths[0]) != len(raw)
        ):
            raise GatewayResponseError(
                "the execution gateway response length did not match its body",
                request_may_have_run=True,
                status_code=response.status_code,
            )

    @staticmethod
    def _error_details(raw: bytes) -> tuple[str | None, str | None, bool | None] | None:
        try:
            payload = _json_object(raw)
            parsed = parse("ExecutionControlErrorResponse", payload)
        except ValueError, UnicodeError, RecursionError:
            return None
        error = parsed["error"]
        return error["code"], error.get("recovery"), error["retryable"]


class MinioExecutionResultObjects:
    """Read one version-pinned private execution result from the configured bucket.

    The gateway receipt is authoritative for the object reference. This reader still
    refuses a reference outside the configured bucket, enforces the declared byte bound,
    requires the exact storage version and verifies the declared SHA-256. It returns no
    partial bytes on any failure.
    """

    def __init__(
        self,
        *,
        endpoint: str,
        bucket: str,
        access_key: str,
        secret_key: str,
        max_bytes: int = _MAX_RESULT_BYTES,
        _client: Any | None = None,
    ) -> None:
        parsed = urlsplit(endpoint)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
            or not bucket
            or not access_key
            or not secret_key
            or type(max_bytes) is not int
            or not 1 <= max_bytes <= _MAX_RESULT_OBJECT_BYTES
        ):
            raise ValueError("Configure an explicit result endpoint, bucket and credentials")
        self._bucket = bucket
        self._max_bytes = max_bytes
        self._http: _FixedOriginHTTP | None = None
        if _client is not None:
            self._client = _client
        else:
            try:
                self._http = _FixedOriginHTTP(endpoint)
            except Exception:
                raise ValueError("Invalid execution result object endpoint") from None
            self._client = Minio(
                parsed.netloc,
                access_key=access_key,
                secret_key=secret_key,
                secure=parsed.scheme == "https",
                region="us-east-1",
                http_client=self._http,
            )

    def close(self) -> None:
        if self._http is not None:
            self._http.clear()

    def read(self, reference: ArtifactStorageReference, storage_version: str) -> bytes:
        """Return verified bytes for the exact reference and storage version."""
        if reference["storage_bucket"] != self._bucket:
            raise GatewayResultObjectError("result_object_scope_rejected")
        length = reference["byte_length"]
        if type(length) is not int or not 1 <= length <= self._max_bytes:
            raise GatewayResultObjectError("result_object_limit_rejected")
        expected_digest = reference["content_sha256"]
        if _SHA256.fullmatch(expected_digest) is None:
            raise GatewayResultObjectError("result_object_digest_rejected")
        if not isinstance(storage_version, str) or not storage_version or storage_version == "null":
            raise GatewayResultObjectError("result_object_version_rejected")
        try:
            response = cast(
                BaseHTTPResponse,
                self._client.get_object(
                    self._bucket,
                    reference["object_key"],
                    offset=0,
                    length=length,
                    version_id=storage_version,
                ),
            )
        except S3Error as error:
            if error.code in ("NoSuchKey", "NoSuchObject", "NoSuchVersion"):
                raise GatewayResultObjectError("result_object_unavailable") from None
            raise GatewayResultObjectError("result_object_storage_unavailable") from None
        except Exception:
            raise GatewayResultObjectError("result_object_storage_unavailable") from None
        try:
            if (
                response.status != 206
                or response.headers.get("x-amz-version-id") != storage_version
                or response.headers.get("content-range") != f"bytes 0-{length - 1}/{length}"
                or response.headers.get("content-length") != str(length)
            ):
                raise GatewayResultObjectError("result_object_mismatch")
            body = response.read(length + 1)
        except GatewayResultObjectError:
            raise
        except Exception:
            raise GatewayResultObjectError("result_object_storage_unavailable") from None
        finally:
            response.close()
            response.release_conn()
        if (
            not isinstance(body, bytes)
            or len(body) != length
            or hashlib.sha256(body).hexdigest() != expected_digest.removeprefix("sha256:")
        ):
            raise GatewayResultObjectError("result_object_mismatch")
        return body

    def read_json(
        self, reference: ArtifactStorageReference, storage_version: str
    ) -> dict[str, Any]:
        """Return one verified JSON object; the caller owns its business interpretation."""
        body = self.read(reference, storage_version)
        try:
            return _json_object(body)
        except ValueError, UnicodeError, RecursionError:
            raise GatewayResultObjectError("result_object_invalid_json") from None


__all__ = [
    "GatewayConnectionError",
    "GatewayExecutionClient",
    "GatewayExecutionError",
    "GatewayRejectedError",
    "GatewayResponseError",
    "GatewayResultObjectError",
    "GatewayServerError",
    "GatewayTimeoutError",
    "MinioExecutionResultObjects",
]

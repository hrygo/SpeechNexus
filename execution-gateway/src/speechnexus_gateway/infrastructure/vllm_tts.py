"""Fixed private speech synthesis with bounded, structurally verified audio responses."""

from __future__ import annotations

import asyncio
import base64
import importlib
import json
import re
from collections.abc import Awaitable, Callable, Iterator
from contextlib import AbstractAsyncContextManager, AsyncExitStack, nullcontext
from dataclasses import dataclass, fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from speechnexus_gateway.application.realtime_tts_units import realtime_tts_probe_request_id
from speechnexus_gateway.domain.languages import engine_language
from speechnexus_gateway.domain.tts import (
    RealtimeTtsExecutionTarget,
    SharedFileTtsExecutionTarget,
    TtsAudio,
    TtsCallError,
    TtsEngineFormat,
    TtsExecutionTarget,
    TtsFailure,
    TtsPolicy,
    TtsRequest,
)
from speechnexus_gateway.infrastructure.private_engine_endpoint import (
    PrivateEngineEndpoint,
    load_controlled_endpoint_descriptor,
)
from speechnexus_gateway.infrastructure.vllm_audio import wav_pcm
from speechnexus_gateway.private_deployment import explicit_fields, nonfinite, unique_pairs

_MEDIA_TYPES = {TtsEngineFormat.WAV: "audio/wav", TtsEngineFormat.PCM: "audio/pcm"}
_MAX_ENVELOPE_BYTES = 65536
_MAX_STREAM_PCM_CHUNK_BYTES = 256 * 1024
_REALTIME_TTS_HEADER_TIMEOUT_SECONDS = 3
_SSE = "text/event-stream"
_RETIREMENT_OPERATION = "observeRealtimeTtsRetirement"
_RETIREMENT_TIMEOUT_SECONDS = 2.0
_MAX_RETIREMENT_BYTES = 512


@dataclass(frozen=True, slots=True)
class VllmTtsEndpoint[Target: TtsExecutionTarget = TtsExecutionTarget](PrivateEngineEndpoint):
    """A configured private IP literal for the fixed vLLM-Omni speech endpoint."""

    execution_target: Target | None = None

    def __post_init__(self) -> None:
        PrivateEngineEndpoint.__post_init__(self)
        if self.auth_protocol == "vllm_api_key_v2" and self.execution_target is None:
            raise ValueError("vllm_api_key_v2 TTS endpoint requires a controlled target")
        if self.execution_target is not None:
            if self.execution_target.binding_revision_id != self.binding_revision_id:
                raise ValueError(
                    "a controlled TTS target requires its native generation credential"
                )
            if self.auth_protocol == "vllm_api_key_v1" and (
                self.bearer_token is None
                or re.fullmatch(r"[0-9a-f]{64}", self.bearer_token) is None
            ):
                raise ValueError(
                    "a controlled TTS target requires its native generation credential"
                )


def load_controlled_tts_endpoint(
    path: Path, *, shared_realtime_slot: bool = False
) -> VllmTtsEndpoint:
    """Read one private, bounded deployment descriptor; caller input cannot select it."""
    target = SharedFileTtsExecutionTarget if shared_realtime_slot else TtsExecutionTarget
    return _load_controlled_endpoint(path, target)


def load_controlled_realtime_tts_endpoint(
    path: Path,
) -> VllmTtsEndpoint[RealtimeTtsExecutionTarget]:
    """Read the private descriptor for the admitted realtime target."""
    return _load_controlled_endpoint(path, RealtimeTtsExecutionTarget)


def _load_controlled_endpoint[Target: TtsExecutionTarget](
    path: Path, target_type: type[Target]
) -> VllmTtsEndpoint[Target]:
    try:
        descriptor = load_controlled_endpoint_descriptor(path)
        target = explicit_fields(descriptor.target, {item.name for item in fields(target_type)})
        return VllmTtsEndpoint(
            address=descriptor.address,
            port=descriptor.port,
            served_model=descriptor.served_model,
            binding_revision_id=target["binding_revision_id"],
            bearer_token=descriptor.bearer_token,
            auth_protocol=descriptor.protocol,
            execution_target=target_type(**target),
        )
    except OSError, ValueError, TypeError, KeyError, UnicodeError, RecursionError:
        raise ValueError("invalid private controlled TTS deployment descriptor") from None


def _invalid(*, audio_bytes: int | None = None) -> TtsCallError:
    return TtsCallError(
        TtsFailure.RESPONSE_INVALID, request_may_have_run=True, audio_bytes=audio_bytes
    )


def _limit(*, audio_bytes: int | None = None) -> TtsCallError:
    return TtsCallError(
        TtsFailure.OUTPUT_LIMIT_EXCEEDED, request_may_have_run=True, audio_bytes=audio_bytes
    )


def _truncated() -> TtsCallError:
    return TtsCallError(TtsFailure.OUTPUT_TRUNCATED, request_may_have_run=True)


def _wav_pcm(payload: bytes, *, sample_rate_hz: int, max_pcm_bytes: int) -> bytes:
    """Extract mono PCM16LE from a plain RIFF/WAVE body, rejecting anything else."""

    return wav_pcm(
        payload,
        sample_rate_hz=sample_rate_hz,
        max_pcm_bytes=max_pcm_bytes,
        on_invalid=lambda _: _invalid(audio_bytes=len(payload)),
        on_limit=lambda _: _limit(audio_bytes=len(payload)),
    )


def _request_body(
    request: TtsRequest,
    policy: TtsPolicy,
    endpoint: VllmTtsEndpoint | VllmTtsEndpoint[RealtimeTtsExecutionTarget],
    *,
    stream_format: str | None,
) -> bytes:
    document: dict[str, Any] = {
        "model": endpoint.served_model,
        "input": request.text,
        "voice": policy.voice,
        "task_type": policy.task.value,
        "response_format": policy.engine_format.value,
        "sample_rate": policy.sample_rate_hz,
        "speed": policy.speed,
    }
    if policy.instructions:
        document["instructions"] = policy.instructions
    if policy.language is not None:
        document["language"] = engine_language(policy.language)
    if policy.seed is not None:
        document["seed"] = policy.seed
    if stream_format is not None:
        document["stream_format"] = stream_format
    return json.dumps(document, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode(
        "utf-8"
    )


@dataclass(frozen=True, slots=True)
class TtsStreamTerminal:
    """Validated native success on the original HTTP response; the ID is Gateway correlation."""

    request_id: str
    sample_count: int
    sample_rate_hz: int
    policy_digest: str
    observed_at: datetime


class _SpeechPcmStream:
    """Decode one bounded vLLM-Omni PCM event at a time in wire order."""

    def __init__(self, policy: TtsPolicy) -> None:
        self._sample_rate = policy.sample_rate_hz
        duration_samples = policy.max_audio_ms * self._sample_rate // 1000
        self._pcm_limit = min(policy.max_pcm_bytes, 2 * duration_samples)
        self._line_limit = 4 * ((min(self._pcm_limit, _MAX_STREAM_PCM_CHUNK_BYTES) + 2) // 3)
        self._line_limit += _MAX_ENVELOPE_BYTES
        self._buffer = bytearray()
        self._event: bytes | None = None
        self._data: bytes | None = None
        self.pcm_bytes = 0
        self.observed_at: datetime | None = None

    def push(self, chunk: bytes) -> Iterator[bytes]:
        self._buffer.extend(chunk)
        while (end := self._buffer.find(b"\n")) >= 0:
            if end > self._line_limit:
                raise _limit()
            line = bytes(self._buffer[:end]).removesuffix(b"\r")
            del self._buffer[: end + 1]
            if self.observed_at is not None:
                raise _invalid()
            if self._event is None and line.startswith(b"event: "):
                self._event = line[7:]
            elif self._event is not None and self._data is None and line.startswith(b"data: "):
                self._data = line[6:]
            elif not line and self._event is not None and self._data is not None:
                pcm = self._parse_event(self._event, self._data)
                self._event = self._data = None
                if pcm is not None:
                    yield pcm
            else:
                raise _invalid()
        if len(self._buffer) > self._line_limit:
            raise _limit()

    def result(self, request: TtsRequest, policy: TtsPolicy) -> TtsStreamTerminal:
        if (
            self.observed_at is None
            or self._buffer
            or self._event is not None
            or self._data is not None
            or self.pcm_bytes < self._sample_rate * 2 // 1000
        ):
            raise _invalid()
        return TtsStreamTerminal(
            request.request_id,
            self.pcm_bytes // 2,
            self._sample_rate,
            policy.digest,
            self.observed_at,
        )

    def _parse_event(self, kind: bytes, data: bytes) -> bytes | None:
        # A native error may follow partial audio; it cannot become a success.
        if kind not in (b"speech.audio.done", b"speech.audio.delta"):
            raise _invalid()
        try:
            document = json.loads(
                data.decode("utf-8"), object_pairs_hook=unique_pairs, parse_constant=nonfinite
            )
        except ValueError, RecursionError:
            raise _invalid() from None
        if not isinstance(document, dict) or document.get("type") != kind.decode("ascii"):
            raise _invalid()
        if kind == b"speech.audio.done":
            self._record_done(document)
            return None
        if (
            set(document) != {"type", "audio", "response_format", "sample_rate", "channels"}
            or document["response_format"] != "pcm"
            or type(document["sample_rate"]) is not int
            or document["sample_rate"] != self._sample_rate
            or type(document["channels"]) is not int
            or document["channels"] != 1
            or not isinstance(document["audio"], str)
        ):
            raise _invalid()
        try:
            pcm = base64.b64decode(document["audio"], validate=True)
        except ValueError:
            raise _invalid() from None
        if not pcm or len(pcm) % 2:
            raise _invalid()
        self.pcm_bytes += len(pcm)
        if len(pcm) > _MAX_STREAM_PCM_CHUNK_BYTES or self.pcm_bytes > self._pcm_limit:
            raise _limit(audio_bytes=self.pcm_bytes)
        return pcm

    def _record_done(self, document: dict[str, Any]) -> None:
        truncated = document.get("truncated", False)
        if truncated is True:
            raise _truncated()
        if set(document) - {"type", "usage", "truncated"} or truncated is not False:
            raise _invalid()
        usage = document.get("usage")
        if not isinstance(usage, dict):
            raise _invalid()
        details = usage.get("input_token_details")
        if not isinstance(details, dict):
            raise _invalid()
        counts = (
            details.get("text_tokens"),
            details.get("audio_tokens"),
            usage.get("input_tokens"),
            usage.get("output_tokens"),
            usage.get("total_tokens"),
        )
        if any(type(count) is not int or count < 0 for count in counts):
            raise _invalid()
        text, audio, input_tokens, output_tokens, total = cast(
            tuple[int, int, int, int, int], counts
        )
        if input_tokens != text + audio or total != input_tokens + output_tokens:
            raise _invalid()
        self.observed_at = datetime.now(UTC)


class VllmTtsSynthesizer:
    """One call per admitted text input, with no retry or redirect.

    A transport close never attests engine stop, and the engine may internally
    retry its own generation before answering; this adapter only guarantees that
    the gateway issues one HTTP request.
    """

    def __init__(
        self,
        endpoint: VllmTtsEndpoint | VllmTtsEndpoint[RealtimeTtsExecutionTarget],
        *,
        transport: Any = None,
    ) -> None:
        try:
            self._httpx: Any = importlib.import_module("httpx")
        except ImportError:
            raise ValueError("the isolated TTS HTTP runtime is unavailable") from None
        self._endpoint = endpoint
        self._transport = transport

    @property
    def binding_revision_id(self) -> str:
        return self._endpoint.effective_binding_revision_id()

    def validate_execution_target(self, target: TtsExecutionTarget) -> None:
        if isinstance(self._endpoint.execution_target, RealtimeTtsExecutionTarget):
            raise ValueError("configured native TTS generation does not match the admitted target")
        self._endpoint.validate_projected_target(self._endpoint.execution_target, target)

    def validate_realtime_execution_target(self, target: RealtimeTtsExecutionTarget) -> None:
        if not isinstance(self._endpoint.execution_target, RealtimeTtsExecutionTarget):
            raise ValueError("configured realtime TTS generation differs from the admitted target")
        self._endpoint.validate_projected_target(self._endpoint.execution_target, target)

    async def observe_realtime_retirement(
        self, request_id: str, *, target: RealtimeTtsExecutionTarget
    ) -> bool | None:
        """Read one original unit from its configured instance generation."""
        observation = await self._read_realtime_retirement(request_id, target=target)
        if observation is None:
            return None
        return cast(bool | None, observation["retired"])

    async def probe_realtime_retirement(self) -> bool:
        """Require a protected observation of an unknown unit before granting readiness."""
        target = self._endpoint.execution_target
        if not isinstance(target, RealtimeTtsExecutionTarget):
            return False
        if self._endpoint.auth_protocol == "vllm_api_key_v2":
            projected = self._endpoint.current_projected_target_pair()
            if projected is None:
                return False
            gen, binding_rev = projected
            target = RealtimeTtsExecutionTarget(
                target.host_node_id,
                target.gateway_id,
                target.pool_id,
                target.instance_id,
                gen,
                binding_rev,
            )
        observation = await self._read_realtime_retirement(
            realtime_tts_probe_request_id(), target=target, require_private=True
        )
        return observation is not None and observation["retired"] is None

    async def _read_realtime_retirement(
        self,
        request_id: str,
        *,
        target: RealtimeTtsExecutionTarget,
        require_private: bool = False,
    ) -> dict[str, object] | None:
        timeout = _RETIREMENT_TIMEOUT_SECONDS
        try:
            from speechnexus_contracts import realtime_tts_engine_http

            self.validate_realtime_execution_target(target)
            token, fallback_token, projected_gen = self._endpoint.resolve_outbound_auth()
            if token is None:
                return None
            realtime_tts_engine_http.validate_request(
                _RETIREMENT_OPERATION, {"path": {"request_id": request_id}}
            )
            (retirement_path,) = realtime_tts_engine_http.contract()["paths"]
            path = retirement_path.format(request_id=request_id)
            headers = {
                "Accept": "application/json",
                "Accept-Encoding": "identity",
                "Cache-Control": "no-cache, no-store",
            }
            async with (
                asyncio.timeout(timeout),
                self._httpx.AsyncClient(
                    base_url=self._endpoint.base_url,
                    timeout=timeout,
                    trust_env=False,
                    follow_redirects=False,
                    transport=self._transport,
                ) as client,
            ):
                if require_private:
                    async with client.stream("GET", path, headers=headers) as anonymous:
                        if anonymous.status_code != 401:
                            return None
                    client.cookies.clear()
                candidates = (
                    ((token, False), (fallback_token, True))
                    if fallback_token is not None
                    else ((token, False),)
                )
                for candidate, used_fallback in candidates:
                    headers["Authorization"] = f"Bearer {candidate}"
                    async with client.stream("GET", path, headers=headers) as response:
                        if (
                            response.status_code in (401, 403)
                            and not used_fallback
                            and fallback_token is not None
                        ):
                            continue
                        if (
                            response.status_code != 200
                            or response.headers.get("content-type", "").split(";", 1)[0]
                            != "application/json"
                            or response.headers.get("content-encoding", "identity") != "identity"
                        ):
                            return None
                        body = bytearray()
                        async for chunk in response.aiter_bytes(_MAX_RETIREMENT_BYTES):
                            body.extend(chunk)
                            if len(body) > _MAX_RETIREMENT_BYTES:
                                return None
                        result = json.loads(
                            body.decode("utf-8"),
                            object_pairs_hook=unique_pairs,
                            parse_constant=nonfinite,
                        )
                        realtime_tts_engine_http.validate_response(
                            _RETIREMENT_OPERATION,
                            200,
                            {
                                "headers": {"cache-control": response.headers.get("cache-control")},
                                "body": result,
                            },
                        )
                        if result["request_id"] != request_id:
                            return None
                        if used_fallback:
                            self._endpoint.remember_previous_slot(projected_gen)
                        return cast(dict[str, object], result)
                return None
        except self._httpx.HTTPError, TimeoutError, ValueError, RecursionError:
            return None

    async def synthesize(
        self,
        request: TtsRequest,
        policy: TtsPolicy,
        *,
        cancelled: Callable[[], bool],
    ) -> TtsAudio:
        if isinstance(self._endpoint.execution_target, RealtimeTtsExecutionTarget):
            raise ValueError("realtime TTS generation requires the PCM stream")
        media_type = _MEDIA_TYPES[policy.engine_format]
        max_response_bytes = policy.max_pcm_bytes + _MAX_ENVELOPE_BYTES

        async def collect(response: Any, _: Callable[[], None]) -> TtsAudio:
            if (
                response.headers.get("x-audio-sample-rate") != str(policy.sample_rate_hz)
                or response.headers.get("x-audio-channels") != "1"
            ):
                raise _invalid()
            if response.headers.get("x-audio-truncated") == "true":
                raise _truncated()
            payload = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=65536):
                if len(payload) + len(chunk) > max_response_bytes:
                    raise _limit(audio_bytes=len(payload) + len(chunk))
                payload.extend(chunk)
            if policy.engine_format is TtsEngineFormat.WAV:
                pcm = _wav_pcm(
                    bytes(payload),
                    sample_rate_hz=policy.sample_rate_hz,
                    max_pcm_bytes=policy.max_pcm_bytes,
                )
            else:
                if not payload or len(payload) % 2:
                    raise _invalid(audio_bytes=len(payload))
                if len(payload) > policy.max_pcm_bytes:
                    raise _limit(audio_bytes=len(payload))
                pcm = bytes(payload)
            duration_ms = len(pcm) // 2 * 1000 // policy.sample_rate_hz
            if duration_ms < 1 or duration_ms > policy.max_audio_ms:
                raise _limit(audio_bytes=len(pcm))
            return TtsAudio(
                request.request_id, media_type, pcm, policy.sample_rate_hz, 1, policy.digest
            )

        return await self._post(
            request, policy, media_type=media_type, cancelled=cancelled, receive=collect
        )

    async def stream_pcm(
        self,
        request: TtsRequest,
        policy: TtsPolicy,
        *,
        target: RealtimeTtsExecutionTarget,
        on_pcm: Callable[[bytes], Awaitable[None]],
        cancelled: Callable[[], bool],
        send_guard: Callable[[], AbstractAsyncContextManager[None]],
    ) -> TtsStreamTerminal:
        """Synthesize a frozen text unit, awaiting delivery of each verified PCM delta."""
        self.validate_realtime_execution_target(target)
        if policy.engine_format is not TtsEngineFormat.PCM or policy.speed != 1.0:
            raise ValueError("realtime native TTS requires a fixed PCM policy at default speed")

        async def receive(response: Any, ensure_active: Callable[[], None]) -> TtsStreamTerminal:
            # The pinned engine allocates its own internal ID without returning it.
            # If the transport echoes our correlation header, it must match this call.
            echo = response.headers.get("x-request-id")
            if echo is not None and echo != request.request_id:
                raise _invalid()
            if response.headers.get("x-audio-truncated") == "true":
                raise _truncated()
            parser = _SpeechPcmStream(policy)
            async for chunk in response.aiter_bytes():
                for pcm in parser.push(chunk):
                    ensure_active()
                    await on_pcm(pcm)
                    ensure_active()
            return parser.result(request, policy)

        return await self._post(
            request,
            policy,
            media_type=_SSE,
            stream_format="sse",
            cancelled=cancelled,
            receive=receive,
            send_guard=send_guard,
        )

    async def _post[T](
        self,
        request: TtsRequest,
        policy: TtsPolicy,
        *,
        media_type: str,
        cancelled: Callable[[], bool],
        receive: Callable[[Any, Callable[[], None]], Awaitable[T]],
        stream_format: str | None = None,
        send_guard: Callable[[], AbstractAsyncContextManager[None]] | None = None,
    ) -> T:
        started = False

        def ensure_active() -> None:
            if cancelled():
                raise TtsCallError(TtsFailure.CANCELLED, request_may_have_run=started)

        ensure_active()
        headers = {
            "Content-Type": "application/json",
            "Accept": media_type,
            "Accept-Encoding": "identity",
            "X-Request-ID": request.request_id,
        }
        token, _, _ = self._endpoint.resolve_outbound_auth()
        if self._endpoint.auth_protocol == "vllm_api_key_v2" and token is None:
            raise _invalid()
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        body = _request_body(request, policy, self._endpoint, stream_format=stream_format)

        async def call() -> T:
            nonlocal started
            async with (
                self._httpx.AsyncClient(
                    base_url=self._endpoint.base_url,
                    timeout=self._httpx.Timeout(policy.timeout_seconds, connect=5),
                    trust_env=False,
                    follow_redirects=False,
                    transport=self._transport,
                ) as client,
                AsyncExitStack() as response_scope,
            ):
                guard = send_guard() if send_guard is not None else nullcontext()
                header_timeout = _REALTIME_TTS_HEADER_TIMEOUT_SECONDS if send_guard else None
                async with guard, asyncio.timeout(header_timeout):
                    ensure_active()
                    started = True
                    response = await response_scope.enter_async_context(
                        client.stream("POST", "/v1/audio/speech", headers=headers, content=body)
                    )
                if (
                    response.status_code != 200
                    or response.headers.get("content-type", "").split(";")[0] != media_type
                    or response.headers.get("content-encoding", "identity") != "identity"
                ):
                    raise _invalid()
                return await receive(response, ensure_active)

        async def cancellation() -> None:
            while not cancelled():  # noqa: ASYNC110
                await asyncio.sleep(0.025)

        work = asyncio.create_task(call())
        cancel = asyncio.create_task(cancellation())
        try:
            async with asyncio.timeout(policy.timeout_seconds):
                done, _ = await asyncio.wait((work, cancel), return_when=asyncio.FIRST_COMPLETED)
                if cancel in done:
                    await cancel
                    raise TtsCallError(TtsFailure.CANCELLED, request_may_have_run=started)
                result = await work
                ensure_active()
                return result
        except TimeoutError:
            raise TtsCallError(TtsFailure.DEADLINE_EXCEEDED, request_may_have_run=started) from None
        except self._httpx.HTTPError:
            raise TtsCallError(TtsFailure.TRANSPORT_UNKNOWN, request_may_have_run=started) from None
        finally:
            work.cancel()
            cancel.cancel()
            await asyncio.gather(work, cancel, return_exceptions=True)

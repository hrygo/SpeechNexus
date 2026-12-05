"""Send one frozen realtime TTS unit under its original PostgreSQL dispatch authority."""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import ExitStack, asynccontextmanager
from dataclasses import replace

from speechnexus_contracts.execution import parse

from speechnexus_gateway.application.ingress import GatewayIngress
from speechnexus_gateway.application.realtime_tts_text import (
    RealtimeTtsTextCommand,
    RealtimeTtsTextReceipt,
)
from speechnexus_gateway.application.realtime_tts_units import (
    RealtimeTtsUnitDispatch,
    RealtimeTtsUnitIntent,
    RealtimeTtsUnitTerminal,
    bind_realtime_tts_parameters,
    realtime_tts_unit_request_id,
)
from speechnexus_gateway.domain.realtime_stream import (
    RealtimeStreamIdentity,
    RealtimeStreamNotFoundError,
    RealtimeTtsClaim,
)
from speechnexus_gateway.domain.submission import (
    InvalidExecutionRequestError,
    SubmissionStoreError,
    SubmitRequest,
)
from speechnexus_gateway.domain.tts import (
    BuiltinVoiceBinding,
    RealtimeTtsExecutionTarget,
    TtsEngineFormat,
    TtsPolicy,
    TtsRequest,
)
from speechnexus_gateway.infrastructure.submit_postgres import PostgresSubmissionLedger
from speechnexus_gateway.infrastructure.thread_lifecycle import join_thread_call
from speechnexus_gateway.infrastructure.vllm_tts import VllmTtsEndpoint, VllmTtsSynthesizer


class RealtimeTtsProcessor:
    """Keep durable production, downstream delivery and proven terminal facts separate."""

    def __init__(
        self,
        ingress: GatewayIngress,
        ledger: PostgresSubmissionLedger,
        endpoint: VllmTtsEndpoint[RealtimeTtsExecutionTarget],
        policy: TtsPolicy,
        voice_binding: BuiltinVoiceBinding,
    ) -> None:
        if (
            endpoint.execution_target is None
            or endpoint.execution_target.host_node_id != ingress.node_id
            or endpoint.execution_target.gateway_id != ingress.gateway_id
            or policy.voice != voice_binding.native_speaker_id
            or policy.engine_format is not TtsEngineFormat.PCM
            or policy.sample_rate_hz != 24_000
            or policy.speed != 1.0
        ):
            raise ValueError("invalid realtime TTS target or fixed PCM policy")
        self._ingress = ingress
        self._ledger = ledger
        self._synthesizer = VllmTtsSynthesizer(endpoint)
        self._served_model = endpoint.served_model
        self._policy = policy
        self._voice = voice_binding

    def _resolve(self, request: SubmitRequest) -> tuple[TtsPolicy, int, RealtimeTtsExecutionTarget]:
        """Use the admitted command and the configured target together before opening or sending."""
        identity = request.identity
        voice_binding = self._voice
        base = self._policy
        try:
            document = json.loads(request.request_document)
            command = parse("SubmitExecutionRequest", document["execution_request"])["command"]
            if (
                command["kind"] != "tts"
                or command["task_kind"] != "tts_realtime"
                or command["stage_role"] != "tts_talker"
                or command["text"] is not None
                or command["text_stream"] is None
                or request.output_stream_id is None
                or identity.sample_rate_hz != base.sample_rate_hz
                or identity.max_output_audio_ms is None
                or identity.max_output_audio_ms > base.max_audio_ms
                or identity.policy_revision_id != base.config_revision
            ):
                raise ValueError
            resources = command["resources"]
            voice = resources["voice"]
            if (
                voice is None
                or resources["voice_kind"] != "builtin"
                or resources["voice_material"] is not None
                or resources["vocabulary"]
                or resources["pronunciation"]
                or resources["vocabulary_source"] is not None
                or resources["pronunciation_source"] is not None
                or identity.voice_revision_id != voice_binding.voice_revision_id
                or voice["id"] != voice_binding.voice_id
                or voice["revision"] != voice_binding.voice_revision
            ):
                raise ValueError
            parameters = command["parameters"]
            planner = parameters["planner"]
            if (
                parameters["response_format"] != "pcm"
                or parameters["speed"] != 1.0
                or parameters["text_commit_mode"] != "explicit"
                or parameters["audio_delivery"] != "chunked"
                or parameters["pronunciation_revision"] is not None
                or parameters.get("reference_text") is not None
                or planner is None
            ):
                raise ValueError
            target = RealtimeTtsExecutionTarget.from_admission(identity)
            self._synthesizer.validate_realtime_execution_target(target)
            effective = bind_realtime_tts_parameters(
                replace(base, max_audio_ms=identity.max_output_audio_ms), parameters
            )
            return effective, planner["max_chars"], target
        except ValueError, KeyError, TypeError, RecursionError, OverflowError:
            raise InvalidExecutionRequestError("invalid admitted realtime TTS command") from None

    def _validate_request(self, request: SubmitRequest) -> None:
        self._resolve(request)

    def claim(
        self,
        opening: RealtimeStreamIdentity,
        *,
        pcm_sample_rate_hz: int,
        input_credit_codepoints: int,
        max_message_bytes: int,
    ) -> RealtimeTtsClaim:
        original = self._ledger.get(opening.submit_intent_id)
        if original is None:
            raise RealtimeStreamNotFoundError("the prepared realtime TTS submit is unavailable")
        with self._ingress.dispatch(original.identity):
            return self._ledger.claim_realtime_tts_stream(
                opening,
                gateway_id=self._ingress.gateway_id,
                host_node_id=self._ingress.node_id,
                pcm_sample_rate_hz=pcm_sample_rate_hz,
                input_credit_codepoints=input_credit_codepoints,
                max_message_bytes=max_message_bytes,
                gateway_policy_digest=self._policy.digest,
                validate_request=self._validate_request,
            )

    def accept_text(
        self, claim: RealtimeTtsClaim, command: RealtimeTtsTextCommand
    ) -> RealtimeTtsTextReceipt:
        with self._ingress.dispatch(claim.request.identity):
            return self._ledger.accept_realtime_tts_text(
                claim,
                command,
                gateway_id=self._ingress.gateway_id,
                host_node_id=self._ingress.node_id,
            )

    def ensure_active(self, claim: RealtimeTtsClaim) -> None:
        with self._ingress.dispatch(claim.request.identity):
            self._ledger.check_realtime_tts_delivery(claim)

    def complete_delivery(self, claim: RealtimeTtsClaim, *, text_seq: int, end_sample: int) -> None:
        with self._ingress.dispatch(claim.request.identity):
            self._ledger.complete_realtime_tts_delivery(
                claim,
                text_seq=text_seq,
                end_sample=end_sample,
                gateway_id=self._ingress.gateway_id,
                host_node_id=self._ingress.node_id,
            )

    async def synthesize(
        self,
        claim: RealtimeTtsClaim,
        *,
        text_seq: int,
        text: str,
        on_pcm: Callable[[int, bytes], Awaitable[None]],
    ) -> RealtimeTtsUnitTerminal:
        """Persist a one-use unit before sending. Hand off only durably measured PCM."""
        if claim.profile.gateway_policy_digest != self._policy.digest:
            raise InvalidExecutionRequestError("configured TTS policy differs from admission")
        policy, max_chars, target = self._resolve(claim.request)
        if not 1 <= len(text) <= max_chars or not text.strip():
            raise InvalidExecutionRequestError("frozen TTS text exceeds the admitted planner")
        unit = RealtimeTtsUnitIntent(text_seq, text, self._served_model, policy)
        request = TtsRequest(realtime_tts_unit_request_id(claim.opening, unit.text_seq), text)
        identity = claim.request.identity
        gateway_id, host_node_id = self._ingress.gateway_id, self._ingress.node_id
        dispatch: RealtimeTtsUnitDispatch | None = None
        sample_start = 0
        loop = asyncio.get_running_loop()

        async with asyncio.timeout(policy.timeout_seconds) as deadline:

            @asynccontextmanager
            async def send_guard() -> AsyncIterator[None]:
                nonlocal dispatch, sample_start
                with ExitStack() as guard:

                    def begin() -> RealtimeTtsUnitDispatch:
                        guard.enter_context(self._ingress.dispatch(identity))
                        return self._ledger.begin_realtime_tts_unit(
                            claim.opening,
                            claim,
                            unit,
                            gateway_id=gateway_id,
                            host_node_id=host_node_id,
                        )

                    started_at = loop.time()
                    acquired, interrupted = await join_thread_call(begin)
                    if interrupted:
                        raise asyncio.CancelledError
                    if acquired.request != request:
                        raise SubmissionStoreError("realtime TTS dispatch identity diverged")
                    end = started_at + (identity.deadline_at - acquired.recorded_at).total_seconds()
                    current_end = deadline.when()
                    if current_end is None or end < current_end:
                        deadline.reschedule(end)
                    if end <= loop.time():
                        raise TimeoutError
                    dispatch = acquired
                    sample_start = acquired.sample_start
                    yield

            async def emit(pcm: bytes) -> None:
                nonlocal sample_start
                original = dispatch
                if original is None:
                    raise SubmissionStoreError("realtime TTS PCM has no original dispatch")
                start = sample_start
                count = len(pcm) // 2

                def record() -> None:
                    with self._ingress.dispatch(identity):
                        write = self._ledger.append_realtime_tts_pcm(
                            original,
                            claim,
                            start,
                            count,
                            gateway_id=gateway_id,
                            host_node_id=host_node_id,
                        )
                        if write.replayed:
                            raise SubmissionStoreError("a measured TTS interval cannot be resent")

                _, interrupted = await join_thread_call(record)
                if interrupted:
                    raise asyncio.CancelledError
                await on_pcm(start, pcm)
                sample_start += count

            stream_terminal = await self._synthesizer.stream_pcm(
                request,
                policy,
                target=target,
                on_pcm=emit,
                cancelled=deadline.expired,
                send_guard=send_guard,
            )
            if dispatch is None:
                raise SubmissionStoreError("realtime TTS lacks an attributable native response")
            completed = dispatch
            terminal = RealtimeTtsUnitTerminal(
                stream_terminal.request_id,
                stream_terminal.sample_count,
                stream_terminal.sample_rate_hz,
                stream_terminal.policy_digest,
                stream_terminal.observed_at,
            )
            _, interrupted = await join_thread_call(
                lambda: self._ledger.record_realtime_tts_unit_terminal(
                    completed, terminal, gateway_id=gateway_id, host_node_id=host_node_id
                )
            )
            if interrupted:
                raise asyncio.CancelledError
            return terminal

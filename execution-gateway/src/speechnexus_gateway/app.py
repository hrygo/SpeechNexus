"""ASGI composition root for the execution gateway."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict
from functools import partial
from typing import cast

from fastapi import FastAPI
from speechnexus_contracts.execution_models import RealtimeReadinessPool
from starlette.concurrency import run_in_threadpool

from speechnexus_gateway import __version__
from speechnexus_gateway.application.abort_execution import ExecutionAbortService
from speechnexus_gateway.application.barrier_control import GatewayBarrierService
from speechnexus_gateway.application.command_dispatch import OriginalCommandDispatch
from speechnexus_gateway.application.engine_reachability import EngineReachabilityMonitor
from speechnexus_gateway.application.generation_projector import LedgerGenerationProjector
from speechnexus_gateway.application.ingress import GatewayIngress
from speechnexus_gateway.application.instance_drain import InstanceDrainService
from speechnexus_gateway.application.native_readiness_observation import NativeReadinessProbe
from speechnexus_gateway.application.query_execution import ExecutionQueryService
from speechnexus_gateway.application.readiness import (
    ReadinessProbe,
    ReadinessService,
)
from speechnexus_gateway.application.realtime_asr_closure import RealtimeAsrClosureService
from speechnexus_gateway.application.realtime_asr_processing import RealtimeAsrProcessorFactory
from speechnexus_gateway.application.realtime_stream_opening import RealtimeStreamOpening
from speechnexus_gateway.application.realtime_stream_preparation import RealtimeStreamPreparation
from speechnexus_gateway.application.realtime_tts_closure import (
    RealtimeTtsClosureService,
    RealtimeTtsRetirementService,
)
from speechnexus_gateway.application.recover_aborts import AbortRecoveryService
from speechnexus_gateway.application.recover_executions import ExecutionRecoveryService
from speechnexus_gateway.application.submit_execution import SubmitExecutionService
from speechnexus_gateway.application.tts_configuration_evidence import TtsConfigurationEvidence
from speechnexus_gateway.domain.file_execution import FileExecutionLedger, FileExecutionRuntime
from speechnexus_gateway.domain.realtime_stream import RealtimeAsrStageRole
from speechnexus_gateway.domain.submission import InvalidExecutionRequestError, SubmitRequest
from speechnexus_gateway.domain.target_credentials import (
    PinnedGenerationEntry,
    TargetKeyRing,
    load_target_key_slots_file,
    parse_pinned_generation_overrides,
)
from speechnexus_gateway.domain.tts import RealtimeTtsExecutionTarget, SharedFileTtsExecutionTarget
from speechnexus_gateway.file_speech_runtime import (
    FileSpeechConfiguration,
    load_file_speech_configuration,
)
from speechnexus_gateway.infrastructure.abort_authority import verify_abort_authority
from speechnexus_gateway.infrastructure.execution_reader import (
    PostgresExecutionReader,
    verify_execution_reader_authority,
)
from speechnexus_gateway.infrastructure.generation_head_reader import PostgresGenerationHeadReader
from speechnexus_gateway.infrastructure.postgres_pool import GatewayPool, gateway_pool
from speechnexus_gateway.infrastructure.private_engine_endpoint import (
    PrivateEngineEndpoint,
    bind_endpoint_projector,
    unbind_endpoint_projector,
)
from speechnexus_gateway.infrastructure.process_ownership import ProcessIngressOwnership
from speechnexus_gateway.infrastructure.reader_authority import verify_execution_reader_target
from speechnexus_gateway.infrastructure.readiness import PostgresReadinessProbe
from speechnexus_gateway.infrastructure.realtime_asr_native import RealtimeAsrNative
from speechnexus_gateway.infrastructure.realtime_asr_processor import RealtimeAsrRuntime
from speechnexus_gateway.infrastructure.recovery_configuration import load_recovery_configuration
from speechnexus_gateway.infrastructure.recovery_worker import RecoveryWorker
from speechnexus_gateway.infrastructure.submit_postgres import PostgresSubmissionLedger
from speechnexus_gateway.infrastructure.thread_lifecycle import join_thread_call
from speechnexus_gateway.infrastructure.vllm_asr import VllmAsrEndpoint, VllmAsrRecognizer
from speechnexus_gateway.infrastructure.vllm_readiness import (
    probe_model_directory,
    probe_realtime_tts_readiness,
)
from speechnexus_gateway.infrastructure.vllm_tts import VllmTtsEndpoint, VllmTtsSynthesizer
from speechnexus_gateway.interfaces.http.barrier_control import create_barrier_router
from speechnexus_gateway.interfaces.http.control_errors import install_control_error_handlers
from speechnexus_gateway.interfaces.http.control_security import ComponentCredential
from speechnexus_gateway.interfaces.http.engine_reachability import (
    create_engine_reachability_router,
)
from speechnexus_gateway.interfaces.http.engine_readiness import create_engine_readiness_router
from speechnexus_gateway.interfaces.http.execution_query import create_execution_query_router
from speechnexus_gateway.interfaces.http.execution_submit import (
    create_execution_submit_router,
)
from speechnexus_gateway.interfaces.http.health import create_health_router
from speechnexus_gateway.interfaces.http.instance_drain import create_instance_drain_router
from speechnexus_gateway.interfaces.http.middleware import RequestIdMiddleware
from speechnexus_gateway.interfaces.http.realtime_asr_stream import create_realtime_asr_router
from speechnexus_gateway.interfaces.http.tts_configuration import create_tts_configuration_router
from speechnexus_gateway.realtime_asr_runtime import load_realtime_asr_configuration
from speechnexus_gateway.realtime_tts_runtime import load_realtime_tts_configuration
from speechnexus_gateway.settings import Settings

_WARMUP_STATES = ("voice_design_warmup", "voice_clone_warmup")
_REALTIME_RECOVERY_INTERVAL_SECONDS = 1.0
_REALTIME_RECOVERY_BATCH_SIZE = 50
_REALTIME_RECOVERY_PASS_BUDGET_SECONDS = 3.0


def _native_readiness_probe(
    endpoint: VllmAsrEndpoint | VllmTtsEndpoint | None,
) -> NativeReadinessProbe | None:
    if endpoint is None or endpoint.execution_target is None:
        return None
    if isinstance(endpoint, VllmTtsEndpoint) and isinstance(
        endpoint.execution_target, RealtimeTtsExecutionTarget
    ):
        probe = partial(probe_realtime_tts_readiness, endpoint)
    else:
        probe = partial(probe_model_directory, endpoint)
    resolver = (
        endpoint.current_projected_target_pair
        if endpoint.auth_protocol == "vllm_api_key_v2"
        else None
    )
    return NativeReadinessProbe(
        endpoint.execution_target,
        endpoint.served_model,
        probe,
        resolve_target=resolver,
    )


def _endpoint_generation_resolver(
    endpoint: PrivateEngineEndpoint,
) -> Callable[[], int | None] | None:
    if endpoint.auth_protocol != "vllm_api_key_v2":
        return None

    def resolve() -> int | None:
        pair = endpoint.current_projected_target_pair()
        return None if pair is None else pair[0]

    return resolve


class _ControlReadinessProbe:
    name = "gateway_ingress"

    def __init__(self, app: FastAPI) -> None:
        self._app = app

    async def check(self) -> None:
        service = self._app.state.barrier_control
        if not isinstance(service, GatewayBarrierService) or not isinstance(
            self._app.state.execution_query, ExecutionQueryService
        ):
            raise RuntimeError("gateway control is not running")
        settings = self._app.state.settings
        if (
            settings.recovery_config_file is not None
            or settings.realtime_asr_enabled
            or settings.realtime_tts_config_file is not None
        ):
            worker = self._app.state.recovery_worker
            if not isinstance(worker, RecoveryWorker) or not worker.running:
                raise RuntimeError("gateway recovery is not running")
        if self._app.state.file_execution_required:
            runtime = self._app.state.file_execution_runtime
            if runtime is None or not runtime.running:
                raise RuntimeError("file execution is not running")
        await run_in_threadpool(service.check_ownership)


def _build_readiness(
    settings: Settings,
    app: FastAPI,
    speech_configuration: FileSpeechConfiguration | None = None,
) -> ReadinessService:
    probes: list[ReadinessProbe] = [
        PostgresReadinessProbe(
            settings.control_database_url.get_secret_value(),
            timeout_seconds=settings.readiness_timeout_seconds,
        )
    ]
    if settings.execution_control_enabled:
        if settings.control_query_database_url is not None:
            probes.append(
                PostgresReadinessProbe(
                    settings.control_query_database_url.get_secret_value(),
                    timeout_seconds=settings.readiness_timeout_seconds,
                    name="control_query_postgresql",
                )
            )
        probes.append(_ControlReadinessProbe(app))
    if speech_configuration is not None and speech_configuration.asr is not None:
        asr = speech_configuration.asr
        target = asr.endpoint.execution_target
        monitor = EngineReachabilityMonitor(
            asr.endpoint,
            instance_id=None if target is None else target.instance_id,
            instance_generation=None if target is None else target.instance_generation,
            generation_resolver=_endpoint_generation_resolver(asr.endpoint),
            gateway_id=None if target is None else target.gateway_id,
            host_node_id=None if target is None else target.host_node_id,
        )
        app.state.engine_reachability = monitor
    if speech_configuration is not None and speech_configuration.voice_design is not None:
        probe = speech_configuration.voice_design.warmup_probe()
        app.state.voice_design_warmup = probe
        probes.append(probe)
    if speech_configuration is not None and speech_configuration.voice_clone is not None:
        clone_probe = speech_configuration.voice_clone.warmup_probe()
        app.state.voice_clone_warmup = clone_probe
        probes.append(clone_probe)
    return ReadinessService(probes, timeout_seconds=settings.readiness_timeout_seconds)


class _ControlPools:
    """Close the two owned pools after all workers have joined."""

    def __init__(
        self,
        writer: GatewayPool,
        reader: GatewayPool,
        projector: LedgerGenerationProjector | None = None,
    ) -> None:
        self._writer, self._reader = writer, reader
        self.projector = projector

    def close(self) -> None:
        try:
            self._reader.close()
        finally:
            self._writer.close()


def _build_target_credentials(
    settings: Settings,
) -> tuple[TargetKeyRing, dict[str, PinnedGenerationEntry]]:
    slots = (
        {}
        if settings.instance_target_keys_file is None
        else load_target_key_slots_file(settings.instance_target_keys_file)
    )
    single_key = (
        None
        if settings.instance_target_key is None
        else settings.instance_target_key.get_secret_value()
    )
    key_ring = TargetKeyRing(slots, default_single_key=single_key)
    pinned = parse_pinned_generation_overrides(
        None
        if settings.pinned_generation_override is None
        else settings.pinned_generation_override.get_secret_value()
    )
    return key_ring, pinned


def _build_control(
    settings: Settings,
) -> tuple[
    GatewayBarrierService,
    ExecutionQueryService,
    InstanceDrainService,
    ProcessIngressOwnership,
    _ControlPools,
    RecoveryWorker | None,
    GatewayIngress,
    PostgresSubmissionLedger,
]:
    configuration = load_recovery_configuration(settings)
    key_ring, pinned_overrides = _build_target_credentials(settings)
    directory = settings.ingress_lock_directory
    if directory is None:
        raise ValueError("execution control requires a host lock directory")
    query_url = settings.control_query_database_url
    if query_url is None:
        raise ValueError("execution control requires an independent query database credential")
    ownership = ProcessIngressOwnership(
        directory, node_id=settings.node_id, gateway_id=settings.gateway_id
    )
    pool = None
    query_pool = None
    try:
        pool = gateway_pool(
            settings.control_database_url.get_secret_value(), schema=settings.control_schema
        )
        pool.open()
        ingress = GatewayIngress(ownership, timeout_seconds=settings.control_timeout_seconds)
        ledger = PostgresSubmissionLedger(
            pool, timeout_seconds=settings.control_timeout_seconds, enforce_binding_barrier=True
        )
        ledger.durable_abort_enabled = verify_abort_authority(pool, settings.control_schema)
        query_pool = gateway_pool(query_url.get_secret_value(), schema=settings.control_schema)
        query_pool.open()
        if not verify_execution_reader_authority(query_pool, settings.control_schema):
            raise ValueError("invalid execution query reader authority")
        query_target = verify_execution_reader_target(pool, query_pool, settings.control_schema)
        if query_target is None:
            raise ValueError("invalid execution query reader target")
        projector = LedgerGenerationProjector(
            reader=PostgresGenerationHeadReader(
                query_pool,
                timeout_seconds=settings.control_timeout_seconds,
                expected_target=query_target,
            ),
            key_ring=key_ring,
            pinned_overrides=pinned_overrides,
        )
        queries = ExecutionQueryService(
            ingress=ingress,
            ledger=PostgresExecutionReader(
                query_pool,
                timeout_seconds=settings.control_timeout_seconds,
                expected_target=query_target,
            ),
            is_realtime_tts=ledger.is_realtime_tts_submit,
        )
        execution_recovery = (
            None
            if configuration is None
            else ExecutionRecoveryService(
                ingress=ingress,
                ledger=ledger,
                submissions=queries,
                terminations=configuration.source,
            )
        )
        realtime_asr_recovery = (
            None
            if not settings.realtime_asr_enabled
            else RealtimeAsrClosureService(
                ingress=ingress, ledger=ledger, termination_recovery=execution_recovery
            )
        )
        realtime_tts_recovery = (
            None
            if settings.realtime_tts_config_file is None
            else RealtimeTtsClosureService(
                ingress=ingress, ledger=ledger, termination_recovery=execution_recovery
            )
        )
        worker = None
        if any(
            service is not None
            for service in (execution_recovery, realtime_asr_recovery, realtime_tts_recovery)
        ):
            worker = RecoveryWorker(
                execution_recovery,
                realtime_asr=realtime_asr_recovery,
                realtime_tts=realtime_tts_recovery,
                interval_seconds=(
                    _REALTIME_RECOVERY_INTERVAL_SECONDS
                    if configuration is None
                    else configuration.interval_seconds
                ),
                batch_size=(
                    _REALTIME_RECOVERY_BATCH_SIZE
                    if configuration is None
                    else configuration.batch_size
                ),
                pass_budget_seconds=(
                    _REALTIME_RECOVERY_PASS_BUDGET_SECONDS
                    if configuration is None
                    else configuration.pass_budget_seconds
                ),
            )
        return (
            GatewayBarrierService(ingress=ingress, ledger=ledger),
            queries,
            InstanceDrainService(ingress=ingress, ledger=ledger),
            ownership,
            _ControlPools(pool, query_pool, projector=projector),
            worker,
            ingress,
            ledger,
        )
    except BaseException:
        try:
            try:
                if query_pool is not None:
                    query_pool.close()
            finally:
                if pool is not None:
                    pool.close()
        finally:
            ownership.close()
        raise


def _close_control(
    worker: RecoveryWorker | None,
    pool: GatewayPool | _ControlPools,
    ownership: ProcessIngressOwnership,
    file_execution: FileExecutionRuntime | None = None,
) -> None:
    if file_execution is not None:
        file_execution.close()
    if worker is not None:
        worker.close()
    try:
        pool.close()
    finally:
        ownership.close()


async def _finish_control(
    worker: RecoveryWorker | None,
    pool: GatewayPool | _ControlPools,
    ownership: ProcessIngressOwnership,
    file_execution: FileExecutionRuntime | None = None,
) -> None:
    if worker is not None:
        worker.request_stop()
    _, cancelled = await join_thread_call(
        lambda: _close_control(worker, pool, ownership, file_execution)
    )
    if cancelled:
        raise asyncio.CancelledError


def create_app(
    *,
    settings: Settings | None = None,
    readiness: ReadinessService | None = None,
    barrier_control: GatewayBarrierService | None = None,
    execution_query: ExecutionQueryService | None = None,
    instance_drain: InstanceDrainService | None = None,
    submit_execution: SubmitExecutionService | None = None,
    abort_execution: ExecutionAbortService | None = None,
    file_execution_factory: Callable[[GatewayIngress, FileExecutionLedger], FileExecutionRuntime]
    | None = None,
    realtime_asr_processor_factory: RealtimeAsrProcessorFactory | None = None,
) -> FastAPI:
    resolved_settings = settings or Settings()
    if barrier_control is not None and not resolved_settings.execution_control_enabled:
        raise ValueError("injected execution control still requires explicit control configuration")
    if (barrier_control is None) != (execution_query is None):
        raise ValueError("inject both barrier and query services, or let the lifespan build both")
    if (submit_execution is None) != (abort_execution is None):
        raise ValueError("inject both engine submit and abort services, or neither")
    if submit_execution is not None and not resolved_settings.execution_control_enabled:
        raise ValueError("injected execution control still requires explicit control configuration")
    if instance_drain is not None and not resolved_settings.execution_control_enabled:
        raise ValueError("injected execution control still requires explicit control configuration")
    if barrier_control is not None and resolved_settings.recovery_config_file is not None:
        raise ValueError("configured recovery requires the default control lifespan")
    key_ring, pinned_overrides = _build_target_credentials(resolved_settings)
    asr_endpoints: dict[RealtimeAsrStageRole, VllmAsrEndpoint | None] = {
        "asr_review": load_realtime_asr_configuration(resolved_settings),
        "asr_preview": load_realtime_asr_configuration(resolved_settings, stage_role="asr_preview"),
    }
    asr_natives = {
        role: RealtimeAsrNative(VllmAsrRecognizer(endpoint), stage_role=role)
        for role, endpoint in asr_endpoints.items()
        if endpoint is not None
    }
    injected_asr_factories: dict[RealtimeAsrStageRole, RealtimeAsrProcessorFactory] = {}
    if realtime_asr_processor_factory is not None:
        injected_asr_factories["asr_review"] = realtime_asr_processor_factory

    def validate_asr_request(request: SubmitRequest) -> None:
        command = request.command
        role = command.get("stage_role") if isinstance(command, dict) else None
        if role not in ("asr_review", "asr_preview"):
            raise InvalidExecutionRequestError("the realtime ASR stage is unavailable")
        native = asr_natives.get(cast(RealtimeAsrStageRole, role))
        if native is None:
            raise InvalidExecutionRequestError("the realtime ASR stage is unavailable")
        native.validate_request(request)

    realtime_tts_configuration = load_realtime_tts_configuration(resolved_settings)
    if realtime_tts_configuration is not None and (
        not resolved_settings.execution_control_enabled or barrier_control is not None
    ):
        raise ValueError("realtime TTS requires the default owned control lifespan")
    if injected_asr_factories and asr_natives:
        raise ValueError("configured realtime ASR cannot be mixed with an injected processor")
    if (injected_asr_factories or asr_natives) and (
        not resolved_settings.execution_control_enabled or barrier_control is not None
    ):
        raise ValueError("realtime ASR requires the default owned control lifespan")
    speech_configuration = load_file_speech_configuration(resolved_settings)
    file_tts = None if speech_configuration is None else speech_configuration.tts
    shared_tts = file_tts is not None and isinstance(
        file_tts.endpoint.execution_target, SharedFileTtsExecutionTarget
    )
    if (
        shared_tts
        and file_tts is not None
        and (
            realtime_tts_configuration is None
            or asdict(file_tts.endpoint) != asdict(realtime_tts_configuration.endpoint)
            or file_tts.builtin_voice_binding.native_speaker_id
            != realtime_tts_configuration.builtin_voice_binding.native_speaker_id
        )
    ):
        raise ValueError("shared file TTS requires the same native target and builtin voice as PCM")
    if file_execution_factory is not None and speech_configuration is not None:
        raise ValueError("configured file speech cannot be mixed with an injected factory")
    if (file_execution_factory is not None or speech_configuration is not None) and (
        not resolved_settings.execution_control_enabled
        or any(
            service is not None
            for service in (
                barrier_control,
                execution_query,
                instance_drain,
                submit_execution,
                abort_execution,
            )
        )
    ):
        raise ValueError("file execution requires the default owned control lifespan")

    configured_endpoints: list[PrivateEngineEndpoint] = [
        endpoint for endpoint in asr_endpoints.values() if endpoint is not None
    ]
    if realtime_tts_configuration is not None:
        configured_endpoints.append(realtime_tts_configuration.endpoint)
    if speech_configuration is not None:
        for lane in (
            speech_configuration.asr,
            speech_configuration.tts,
            speech_configuration.voice_design,
            speech_configuration.voice_clone,
        ):
            if lane is not None:
                configured_endpoints.append(lane.endpoint)

    v2_endpoints = tuple(
        endpoint for endpoint in configured_endpoints if endpoint.auth_protocol == "vllm_api_key_v2"
    )
    v2_instance_ids: set[str] = set()
    for endpoint in v2_endpoints:
        target_obj = getattr(endpoint, "execution_target", None)
        instance_id = getattr(target_obj, "instance_id", None)
        if not isinstance(instance_id, str):
            raise ValueError("vllm_api_key_v2 endpoint requires a controlled target instance_id")
        if resolved_settings.control_query_database_url is None:
            raise ValueError(
                "vllm_api_key_v2 endpoints require SPEECHNEXUS_GATEWAY_CONTROL_QUERY_DATABASE_URL"
            )
        pin = pinned_overrides.get(instance_id)
        has_pin_token = pin is not None and pin.bearer_token is not None
        if not (has_pin_token or key_ring.has_key_for(instance_id)):
            raise ValueError(
                f"vllm_api_key_v2 endpoint for {instance_id!r} requires a configured target subkey"
            )
        v2_instance_ids.add(instance_id)
    projected_instances = frozenset({*v2_instance_ids, *pinned_overrides.keys()})

    if speech_configuration is not None:
        file_execution_factory = speech_configuration.build

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if not resolved_settings.execution_control_enabled or barrier_control is not None:
            yield
            return
        control, cancelled = await join_thread_call(lambda: _build_control(resolved_settings))
        service, queries, drain, ownership, pool, worker, ingress, ledger = control
        projector: LedgerGenerationProjector | None = getattr(pool, "projector", None)
        app.state.barrier_control = service
        app.state.execution_query = queries
        app.state.instance_drain = drain
        app.state.recovery_worker = worker
        app.state.generation_projector = projector
        if projector is not None:
            for endpoint in v2_endpoints:
                bind_endpoint_projector(endpoint, projector)
        file_execution: FileExecutionRuntime | None = None
        try:
            if cancelled:
                raise asyncio.CancelledError
            app.state.realtime_stream_preparation = RealtimeStreamPreparation(
                ingress,
                ledger,
                generation_projector=projector,
                projected_instances=projected_instances,
            )
            if asr_natives:
                app.state.realtime_asr_processor_factories = {
                    role: RealtimeAsrRuntime(ingress, ledger, native).open
                    for role, native in asr_natives.items()
                }
            app.state.realtime_stream_opening = RealtimeStreamOpening(
                ingress,
                ledger,
                validate_request=validate_asr_request if asr_natives else None,
            )
            if realtime_tts_configuration is not None:
                app.state.realtime_tts_processor = realtime_tts_configuration.build(ingress, ledger)
                realtime_target = realtime_tts_configuration.endpoint.execution_target
                if realtime_target is None:
                    raise ValueError("configured realtime TTS target is unavailable")
                if worker is not None:
                    worker.configure_tts_retirement(
                        RealtimeTtsRetirementService(
                            ingress=ingress,
                            ledger=ledger,
                            target=realtime_target,
                            observe=VllmTtsSynthesizer(
                                realtime_tts_configuration.endpoint
                            ).observe_realtime_retirement,
                        )
                    )
                rt_resolver = (
                    realtime_tts_configuration.endpoint.current_projected_target_pair
                    if realtime_tts_configuration.endpoint.auth_protocol == "vllm_api_key_v2"
                    else None
                )
                app.state.realtime_tts_configuration_evidence = TtsConfigurationEvidence(
                    realtime_tts_configuration.policy,
                    realtime_tts_configuration.builtin_voice_binding,
                    realtime_target,
                    resolve_target=rt_resolver,
                )
            if file_execution_factory is not None:
                runtime, cancelled = await join_thread_call(
                    lambda: file_execution_factory(ingress, ledger)
                )
                file_execution = runtime
                app.state.file_execution_runtime = runtime
                if cancelled:
                    raise asyncio.CancelledError
                _, cancelled = await join_thread_call(runtime.open)
                if cancelled:
                    raise asyncio.CancelledError
                app.state.submit_execution = SubmitExecutionService(
                    ledger=ledger,
                    ingress=ingress,
                    dispatch=OriginalCommandDispatch(
                        commands=ledger,
                        engine=runtime,
                        max_document_bytes=runtime.max_command_bytes,
                    ),
                    observation=runtime,
                    committed_execution=runtime,
                    reachability=(
                        app.state.engine_reachability.snapshot
                        if app.state.engine_reachability is not None
                        else None
                    ),
                    generation_projector=projector,
                    projected_instances=projected_instances,
                )
                if speech_configuration is not None and speech_configuration.tts is not None:
                    tts = speech_configuration.tts
                    target = tts.endpoint.execution_target
                    if target is None:
                        raise ValueError("configured TTS target is unavailable")
                    tts_resolver = (
                        tts.endpoint.current_projected_target_pair
                        if tts.endpoint.auth_protocol == "vllm_api_key_v2"
                        else None
                    )
                    app.state.tts_configuration_evidence = TtsConfigurationEvidence(
                        tts.policy,
                        tts.builtin_voice_binding,
                        target,
                        resolve_target=tts_resolver,
                    )
            if file_execution is not None or asr_natives or realtime_tts_configuration is not None:
                abort_service = ExecutionAbortService(
                    ingress=ingress,
                    ledger=ledger,
                    abort=file_execution,
                    finalize_realtime_asr=(
                        None
                        if not asr_natives
                        else partial(
                            ledger.finalize_realtime_asr,
                            gateway_id=ingress.gateway_id,
                            host_node_id=ingress.node_id,
                        )
                    ),
                    finalize_realtime_tts=(
                        None
                        if realtime_tts_configuration is None
                        else partial(
                            ledger.finalize_realtime_tts,
                            gateway_id=ingress.gateway_id,
                            host_node_id=ingress.node_id,
                        )
                    ),
                    is_realtime_tts=ledger.is_realtime_tts_submit,
                    durable_abort_enabled=ledger.durable_abort_enabled,
                )
                app.state.abort_execution = abort_service
                if (
                    worker is not None
                    and file_execution is not None
                    and ledger.durable_abort_enabled
                ):
                    worker.configure_abort(
                        AbortRecoveryService(ingress=ingress, ledger=ledger, abort=abort_service)
                    )
            if worker is not None:
                worker.start()
            for name in _WARMUP_STATES:
                warmup_probe = getattr(app.state, name)
                if warmup_probe is not None:
                    warmup_probe.warm()
            if app.state.engine_reachability is not None:
                app.state.engine_reachability.start()
            yield
        finally:
            for name in _WARMUP_STATES:
                warmup_probe = getattr(app.state, name)
                if warmup_probe is not None:
                    await warmup_probe.aclose()
            if app.state.engine_reachability is not None:
                await app.state.engine_reachability.aclose()
                app.state.engine_reachability = None
            app.state.tts_configuration_evidence = None
            try:
                await _finish_control(worker, pool, ownership, file_execution)
            finally:
                for endpoint in v2_endpoints:
                    unbind_endpoint_projector(endpoint)
                app.state.generation_projector = None
                app.state.barrier_control = None
                app.state.execution_query = None
                app.state.instance_drain = None
                app.state.recovery_worker = None
                app.state.tts_configuration_evidence = None
                app.state.file_execution_runtime = None
                app.state.submit_execution = None
                app.state.abort_execution = None
                app.state.realtime_stream_preparation = None
                app.state.realtime_stream_opening = None
                app.state.realtime_asr_processor_factories = injected_asr_factories
                app.state.realtime_tts_processor = None
                app.state.realtime_tts_configuration_evidence = None

    app = FastAPI(
        title="SpeechNexus execution gateway API",
        version=__version__,
        description=(
            "Operational endpoints, opt-in authenticated ingress barriers and recorded status. "
            "Engine submission and abort need a configured engine adapter: without one they "
            "answer with a retryable unavailability error and record nothing. An instance "
            "drain always reports the recorded in-flight work and only claims a safe stop "
            "from an empty inventory."
        ),
        lifespan=lifespan,
    )
    app.state.barrier_control = barrier_control
    app.state.execution_query = execution_query
    app.state.instance_drain = instance_drain
    app.state.submit_execution = submit_execution
    app.state.abort_execution = abort_execution
    app.state.generation_projector = None
    app.state.realtime_stream_preparation = None
    app.state.realtime_stream_opening = None
    app.state.realtime_asr_processor_factories = injected_asr_factories
    app.state.realtime_tts_processor = None
    app.state.realtime_tts_configuration_evidence = None
    app.state.recovery_worker = None
    app.state.file_execution_required = file_execution_factory is not None
    app.state.file_execution_runtime = None
    app.state.tts_configuration_evidence = None
    app.state.voice_design_warmup = None
    app.state.voice_clone_warmup = None
    app.state.engine_reachability = None
    resolved_readiness = readiness or _build_readiness(resolved_settings, app, speech_configuration)
    app.add_middleware(RequestIdMiddleware)
    app.include_router(
        create_health_router(
            service_name=resolved_settings.service_name,
            version=__version__,
            readiness=resolved_readiness,
        )
    )
    if speech_configuration is not None and speech_configuration.asr is not None:
        app.include_router(
            create_engine_reachability_router(monitor=lambda: app.state.engine_reachability)
        )
    if resolved_settings.component_token is not None:
        credential = ComponentCredential(resolved_settings.component_token)
        install_control_error_handlers(app)
        app.include_router(create_barrier_router(credential=credential))
        app.include_router(create_execution_query_router(credential=credential))
        app.include_router(create_execution_submit_router(credential=credential))
        app.include_router(create_instance_drain_router(credential=credential))
        app.include_router(
            create_realtime_asr_router(
                credential=credential, trusted_proxy_ip=resolved_settings.realtime_trusted_proxy_ip
            )
        )
        app.include_router(create_tts_configuration_router(credential=credential))
        asr_probes = tuple(
            probe
            for endpoint in dict.fromkeys(asr_endpoints.values())
            if (probe := _native_readiness_probe(endpoint)) is not None
        )
        tts_probe = _native_readiness_probe(
            None if realtime_tts_configuration is None else realtime_tts_configuration.endpoint
        )
        realtime_probes: dict[RealtimeReadinessPool, tuple[NativeReadinessProbe, ...]] = {
            "asr-realtime": asr_probes,
            "tts-realtime": (tts_probe,) if tts_probe is not None else (),
        }
        app.include_router(
            create_engine_readiness_router(
                credential=credential,
                file_asr=_native_readiness_probe(
                    None
                    if speech_configuration is None or speech_configuration.asr is None
                    else speech_configuration.asr.endpoint
                ),
                file_tts=_native_readiness_probe(
                    None if file_tts is None or shared_tts else file_tts.endpoint
                ),
                realtime=realtime_probes,
            )
        )
    app.state.settings = resolved_settings
    return app

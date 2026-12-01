"""ASGI composition root for the execution gateway."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI
from starlette.concurrency import run_in_threadpool

from speechnexus_gateway import __version__
from speechnexus_gateway.application.abort_execution import ExecutionAbortService
from speechnexus_gateway.application.barrier_control import GatewayBarrierService
from speechnexus_gateway.application.command_dispatch import OriginalCommandDispatch
from speechnexus_gateway.application.engine_reachability import EngineReachabilityMonitor
from speechnexus_gateway.application.ingress import GatewayIngress
from speechnexus_gateway.application.instance_drain import InstanceDrainService
from speechnexus_gateway.application.query_execution import ExecutionQueryService
from speechnexus_gateway.application.readiness import (
    ReadinessProbe,
    ReadinessService,
)
from speechnexus_gateway.application.recover_aborts import AbortRecoveryService
from speechnexus_gateway.application.recover_executions import ExecutionRecoveryService
from speechnexus_gateway.application.submit_execution import SubmitExecutionService
from speechnexus_gateway.application.tts_configuration_evidence import TtsConfigurationEvidence
from speechnexus_gateway.domain.file_execution import FileExecutionLedger, FileExecutionRuntime
from speechnexus_gateway.file_speech_runtime import (
    FileSpeechConfiguration,
    load_file_speech_configuration,
)
from speechnexus_gateway.infrastructure.abort_authority import verify_abort_authority
from speechnexus_gateway.infrastructure.execution_reader import (
    PostgresExecutionReader,
    verify_execution_reader_authority,
)
from speechnexus_gateway.infrastructure.postgres_pool import GatewayPool, gateway_pool
from speechnexus_gateway.infrastructure.process_ownership import ProcessIngressOwnership
from speechnexus_gateway.infrastructure.reader_authority import verify_execution_reader_target
from speechnexus_gateway.infrastructure.readiness import PostgresReadinessProbe
from speechnexus_gateway.infrastructure.recovery_configuration import load_recovery_configuration
from speechnexus_gateway.infrastructure.recovery_worker import RecoveryWorker
from speechnexus_gateway.infrastructure.submit_postgres import PostgresSubmissionLedger
from speechnexus_gateway.interfaces.http.barrier_control import create_barrier_router
from speechnexus_gateway.interfaces.http.control_errors import install_control_error_handlers
from speechnexus_gateway.interfaces.http.control_security import ComponentCredential
from speechnexus_gateway.interfaces.http.engine_reachability import (
    create_engine_reachability_router,
)
from speechnexus_gateway.interfaces.http.execution_query import create_execution_query_router
from speechnexus_gateway.interfaces.http.execution_submit import (
    create_execution_submit_router,
)
from speechnexus_gateway.interfaces.http.health import create_health_router
from speechnexus_gateway.interfaces.http.instance_drain import create_instance_drain_router
from speechnexus_gateway.interfaces.http.middleware import RequestIdMiddleware
from speechnexus_gateway.interfaces.http.tts_configuration import create_tts_configuration_router
from speechnexus_gateway.settings import Settings

_WARMUP_STATES = ("voice_design_warmup", "voice_clone_warmup")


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
        if self._app.state.settings.recovery_config_file is not None:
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
        # The file-ASR lane dials exactly one configured endpoint. Whether that
        # endpoint answers is a fact the gateway observes on its own, not something a
        # failed job has to teach it: the probe owns the schedule and
        # /engine-reachability reports the settled verdict.
        #
        # Deliberately not a /readyz probe: readiness states "this gateway can serve
        # its control plane" (abort, recovery, recorded status), and an engine that is
        # restarting must not make those paths look dead. The engine hop owns its own
        # red sentinel -- the checker's ``engine_reachability`` fact.
        asr = speech_configuration.asr
        target = asr.endpoint.execution_target
        monitor = EngineReachabilityMonitor(
            asr.endpoint,
            instance_id=None if target is None else target.instance_id,
            instance_generation=None if target is None else target.instance_generation,
            gateway_id=None if target is None else target.gateway_id,
            host_node_id=None if target is None else target.host_node_id,
        )
        app.state.engine_reachability = monitor
    if speech_configuration is not None and speech_configuration.voice_design is not None:
        # An HTTP health answer is not readiness: only a completed warmup
        # synthesis can prove this gateway may accept a design request. The probe
        # keeps its own budget and answers from the cached verdict.
        probe = speech_configuration.voice_design.warmup_probe()
        app.state.voice_design_warmup = probe
        probes.append(probe)
    if speech_configuration is not None and speech_configuration.voice_clone is not None:
        # The Base clone lane is a resident TTS variant too: the same rule applies,
        # a cached real synthesis is the only evidence this gateway may serve it.
        clone_probe = speech_configuration.voice_clone.warmup_probe()
        app.state.voice_clone_warmup = clone_probe
        probes.append(clone_probe)
    return ReadinessService(probes, timeout_seconds=settings.readiness_timeout_seconds)


class _ControlPools:
    """Close the two owned pools after all workers have joined."""

    def __init__(self, writer: GatewayPool, reader: GatewayPool) -> None:
        self._writer, self._reader = writer, reader

    def close(self) -> None:
        try:
            self._reader.close()
        finally:
            self._writer.close()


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
        queries = ExecutionQueryService(
            ingress=ingress,
            ledger=PostgresExecutionReader(
                query_pool,
                timeout_seconds=settings.control_timeout_seconds,
                expected_target=query_target,
            ),
        )
        worker = (
            None
            if configuration is None
            else RecoveryWorker(
                ExecutionRecoveryService(
                    ingress=ingress,
                    ledger=ledger,
                    submissions=queries,
                    terminations=configuration.source,
                ),
                interval_seconds=configuration.interval_seconds,
                batch_size=configuration.batch_size,
                pass_budget_seconds=configuration.pass_budget_seconds,
            )
        )
        return (
            GatewayBarrierService(ingress=ingress, ledger=ledger),
            queries,
            InstanceDrainService(ingress=ingress, ledger=ledger),
            ownership,
            _ControlPools(pool, query_pool),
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
    # One synchronous cleanup job retains ordering even if its async waiter is cancelled.
    # A failed join must retain resources/ownership, never leave a writer using closed state.
    if file_execution is not None:
        file_execution.close()
    if worker is not None:
        worker.close()
    try:
        pool.close()
    finally:
        ownership.close()


async def _join_lifecycle_call[T](call: Callable[[], T]) -> tuple[T, bool]:
    """Acquire the thread's result before propagating cancellation to its owner."""
    pending = asyncio.create_task(run_in_threadpool(call))
    cancelled = False
    while not pending.done():
        try:
            await asyncio.shield(pending)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            break  # Retrieve the original failure from the completed task.
    return pending.result(), cancelled


async def _finish_control(
    worker: RecoveryWorker | None,
    pool: GatewayPool | _ControlPools,
    ownership: ProcessIngressOwnership,
    file_execution: FileExecutionRuntime | None = None,
) -> None:
    if worker is not None:
        worker.request_stop()
    _, cancelled = await _join_lifecycle_call(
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
    speech_configuration = load_file_speech_configuration(resolved_settings)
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
    if speech_configuration is not None:
        file_execution_factory = speech_configuration.build

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if not resolved_settings.execution_control_enabled or barrier_control is not None:
            yield
            return
        control, cancelled = await _join_lifecycle_call(lambda: _build_control(resolved_settings))
        service, queries, drain, ownership, pool, worker, ingress, ledger = control
        app.state.barrier_control = service
        app.state.execution_query = queries
        app.state.instance_drain = drain
        app.state.recovery_worker = worker
        file_execution: FileExecutionRuntime | None = None
        try:
            if cancelled:
                raise asyncio.CancelledError
            if file_execution_factory is not None:
                runtime, cancelled = await _join_lifecycle_call(
                    lambda: file_execution_factory(ingress, ledger)
                )
                file_execution = runtime
                app.state.file_execution_runtime = runtime
                if cancelled:
                    raise asyncio.CancelledError
                _, cancelled = await _join_lifecycle_call(runtime.open)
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
                    # The same fact operators read at `/engine-reachability` also
                    # refuses a submission before it is sent: no dispatch, no budget.
                    reachability=(
                        app.state.engine_reachability.snapshot
                        if app.state.engine_reachability is not None
                        else None
                    ),
                )
                if speech_configuration is not None and speech_configuration.tts is not None:
                    tts = speech_configuration.tts
                    target = tts.endpoint.execution_target
                    if target is None:
                        raise ValueError("configured TTS target is unavailable")
                    app.state.tts_configuration_evidence = TtsConfigurationEvidence(
                        tts.policy, tts.builtin_voice_binding, target
                    )
                app.state.abort_execution = ExecutionAbortService(
                    ingress=ingress,
                    ledger=ledger,
                    abort=runtime,
                    durable_abort_enabled=ledger.durable_abort_enabled,
                )
                if worker is not None and ledger.durable_abort_enabled:
                    worker.configure_abort(
                        AbortRecoveryService(
                            ingress=ingress, ledger=ledger, abort=app.state.abort_execution
                        )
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
                app.state.barrier_control = None
                app.state.execution_query = None
                app.state.instance_drain = None
                app.state.recovery_worker = None
                app.state.tts_configuration_evidence = None
                app.state.file_execution_runtime = None
                app.state.submit_execution = None
                app.state.abort_execution = None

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
        app.include_router(create_tts_configuration_router(credential=credential))
    app.state.settings = resolved_settings
    return app

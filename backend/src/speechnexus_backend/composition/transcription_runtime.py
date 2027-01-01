"""Production composition for synchronous file ASR, outside ``create_app``.

The route accepts one injected ``Transcription`` service. This module owns the
process-wide clients and private admission recipe used by that service. Missing
operator inputs leave the route unavailable, with the exact environment setting
named in the startup log; malformed private files fail startup instead.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
from collections.abc import Callable

from fastapi import FastAPI

from speechnexus_backend.composition.app import create_app
from speechnexus_backend.composition.speech_runtime import build_speech
from speechnexus_backend.runtimes.batch_privilege_verifier import ApiMultiplexedPools
from speechnexus_backend.runtimes.settings import Settings
from speechnexus_backend.speech.application.admission import AdmissionService
from speechnexus_backend.speech.application.transcription import (
    Transcription,
    TranscriptionLimits,
)
from speechnexus_backend.speech.domain.gateway_origin import require_safe_gateway_origin
from speechnexus_backend.speech.infrastructure.asr_settlement_debt import (
    read_asr_settlement_debt,
)
from speechnexus_backend.speech.infrastructure.asr_settlement_preflight import (
    require_complete_asr_roots,
)
from speechnexus_backend.speech.infrastructure.audio_duration_probe import PyAvAudioProbe
from speechnexus_backend.speech.infrastructure.gateway_execution_client import (
    GatewayExecutionClient,
    MinioExecutionResultObjects,
)
from speechnexus_backend.speech.infrastructure.gateway_transcription import (
    GatewayTranscriber,
)
from speechnexus_backend.speech.infrastructure.postgres_pool import SpeechPool, speech_pool
from speechnexus_backend.speech.infrastructure.public_jobs_postgres import (
    PostgresPublicJobs,
)
from speechnexus_backend.speech.infrastructure.transcription_admission import (
    PostgresTranscriptionAdmission,
    PostgresTranscriptionAdmissionFacts,
)
from speechnexus_backend.speech.infrastructure.transcription_admission_postgres import (
    PostgresTranscriptionAdmissionTransactions,
)
from speechnexus_backend.speech.infrastructure.transcription_objects import (
    MinioTranscriptionInputs,
)
from speechnexus_backend.speech.infrastructure.transcription_recipe import (
    TranscriptionRecipe,
    load_transcription_recipe,
)
from speechnexus_backend.speech.infrastructure.transcription_submit import (
    TranscriptionCommandPlanner,
)
from speechnexus_backend.workers.asr_settlement_worker import (
    AsrSettlementRuntime,
    AsrSettlementWorkerSettings,
    build_worker,
    worker_settings,
)

_LOGGER = logging.getLogger(__name__)


class _MultiplexedAsrSettlementRuntime:
    """In-process ASR settlement loop over shared ``sn_api``/``sn_speech_settlement`` mux pools."""

    def __init__(
        self,
        settings: AsrSettlementWorkerSettings,
        *,
        admission_pool: SpeechPool,
        settlement_pool: SpeechPool,
    ) -> None:
        self._settings = settings
        self._admission_pool = admission_pool
        self._settlement_pool = settlement_pool
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task[None] | None = None
        self._thread = threading.Thread(
            target=self._thread_main, name="asr-settlement-mux", daemon=True
        )
        self._failed: BaseException | None = None

    async def _run_loop(self) -> None:
        await asyncio.to_thread(
            require_complete_asr_roots,
            self._admission_pool,
            timeout_seconds=self._settings.storage_timeout_seconds,
        )
        if self._settings.gateway_credential is None:
            raise ValueError("ASR settlement requires an execution-gateway credential")
        async with GatewayExecutionClient(
            base_url=self._settings.gateway_url,
            credential=self._settings.gateway_credential,
            timeout_seconds=self._settings.gateway_timeout_seconds,
            max_retries=0,
            backoff_seconds=0,
        ) as gateway:
            worker = build_worker(self._settings, self._settlement_pool, gateway)
            self._ready.set()
            while not self._stop.is_set():
                try:
                    await worker.run_once()
                except Exception:
                    _LOGGER.warning("ASR settlement scan unavailable")
                await asyncio.sleep(self._settings.poll_seconds)

    def _thread_main(self) -> None:
        async def execute() -> None:
            self._loop = asyncio.get_running_loop()
            self._task = asyncio.current_task()
            await self._run_loop()

        try:
            asyncio.run(execute())
        except BaseException as error:
            self._failed = error
            self._ready.set()

    def open(self) -> None:
        self._thread.start()
        if not self._ready.wait(15) or self._failed is not None:
            failure = self._failed
            self.close()
            if failure is not None:
                raise failure
            raise ValueError("ASR settlement worker failed to start")

    def close(self) -> None:
        self._stop.set()
        if self._thread.is_alive() and self._loop is not None and self._task is not None:
            with contextlib.suppress(RuntimeError):
                self._loop.call_soon_threadsafe(self._task.cancel)
        if self._thread.is_alive():
            self._thread.join(timeout=15)
        if self._thread.is_alive():
            raise RuntimeError("ASR settlement worker failed to stop")


def _mux_worker_settings(
    settings: Settings,
    recipe: TranscriptionRecipe,
    gateway_url: object,
) -> AsrSettlementWorkerSettings:
    binding = recipe.approved.stages[0].runtime_plan.binding
    assert settings.api_mux_database_url is not None
    return AsrSettlementWorkerSettings(
        database_url=settings.api_mux_database_url.get_secret_value(),
        admission_database_url=settings.api_mux_database_url.get_secret_value(),
        schema=settings.database_schema,
        gateway_id=binding.gateway_id,
        host_node_id=binding.target_node_id,
        poll_seconds=settings.asr_settlement_poll_seconds,
        batch_size=settings.asr_settlement_batch_size,
        storage_timeout_seconds=settings.asr_settlement_storage_timeout_seconds,
        gateway_url=str(gateway_url),
        gateway_credential=settings.execution_gateway_component_credential,
        allow_plaintext_origin=settings.file_asr_gateway_plaintext_origin,
        gateway_timeout_seconds=settings.execution_gateway_timeout_seconds,
        gateway_retries=settings.execution_gateway_max_retries,
    )


def build_transcription(
    settings: Settings,
    *,
    mux_pools: ApiMultiplexedPools | None = None,
) -> Transcription | None:
    """Build the explicit production chain, or return ``None`` when unconfigured."""
    is_mux = settings.db_pool_mode == "multiplexed"
    gateway_url = settings.file_asr_gateway_url
    missing = [
        name
        for name, configured in (
            (
                "SPEECHNEXUS_TRANSCRIPTION_RECIPE_FILE",
                settings.transcription_recipe_file is not None,
            ),
            (
                "SPEECHNEXUS_EXECUTION_GATEWAY_BASE_URL",
                gateway_url is not None,
            ),
            (
                "SPEECHNEXUS_EXECUTION_GATEWAY_COMPONENT_CREDENTIAL",
                settings.execution_gateway_component_credential is not None,
            ),
            (
                "SPEECHNEXUS_TRANSCRIPTION_INPUT_BUCKET",
                settings.transcription_input_bucket is not None,
            ),
            (
                "SPEECHNEXUS_OBJECT_STORAGE_ACCESS_KEY",
                settings.object_storage_access_key is not None,
            ),
            (
                "SPEECHNEXUS_OBJECT_STORAGE_SECRET_KEY",
                settings.object_storage_secret_key is not None,
            ),
            (
                "SPEECHNEXUS_SPEECH_SETTLEMENT_DATABASE_URL",
                is_mux or settings.speech_settlement_database_url is not None,
            ),
        )
        if not configured
    ]
    if missing:
        _LOGGER.warning(
            "Synchronous transcription is unavailable; missing configuration: %s",
            ", ".join(missing),
        )
        return None

    assert settings.transcription_recipe_file is not None
    assert gateway_url is not None
    assert settings.transcription_input_bucket is not None
    assert settings.object_storage_access_key is not None
    assert settings.object_storage_secret_key is not None
    # This route presents the component credential, so the origin rule is decided
    # before the private recipe is read or a pool is opened: a deployment that
    # cannot carry the credential fails at startup, not on the first request.
    require_safe_gateway_origin(
        str(gateway_url),
        allow_plaintext_origin=settings.file_asr_gateway_plaintext_origin,
        label="Synchronous transcription gateway",
    )
    recipe = load_transcription_recipe(settings.transcription_recipe_file)
    owns_mux = False
    active_mux = mux_pools
    if is_mux:
        if active_mux is None:
            active_mux = ApiMultiplexedPools.from_settings(settings)
            owns_mux = True
        active_mux.verify_once(extra_roles=("sn_api", "sn_speech_settlement"))
        pool: SpeechPool = active_mux.write_pool(
            "sn_api", timeout_seconds=settings.transcription_storage_timeout_seconds
        )
    else:
        dedicated_pool = speech_pool(
            settings.database_url.get_secret_value(),
            schema=settings.database_schema,
            name="speech-transcription",
        )
        dedicated_pool.open()
        pool = dedicated_pool

    created: list[object] = []
    try:
        gateway_settings = settings.model_copy(update={"execution_gateway_base_url": gateway_url})
        gateway = GatewayExecutionClient.from_settings(gateway_settings)
        inputs = MinioTranscriptionInputs(
            endpoint=str(settings.object_storage_endpoint),
            bucket=settings.transcription_input_bucket,
            access_key=settings.object_storage_access_key.get_secret_value(),
            secret_key=settings.object_storage_secret_key.get_secret_value(),
        )
        created.append(inputs)
        results = MinioExecutionResultObjects(
            endpoint=str(settings.object_storage_endpoint),
            bucket=settings.object_storage_bucket,
            access_key=settings.object_storage_access_key.get_secret_value(),
            secret_key=settings.object_storage_secret_key.get_secret_value(),
        )
        created.append(results)
        admission = PostgresTranscriptionAdmission(
            PostgresTranscriptionAdmissionFacts(
                pool, timeout_seconds=settings.transcription_storage_timeout_seconds
            ),
            AdmissionService(
                PostgresTranscriptionAdmissionTransactions(
                    pool,
                    max_command_bytes=settings.transcription_max_command_bytes,
                    enforce_binding_disable=True,
                )
            ),
            recipe,
            max_command_bytes=settings.transcription_max_command_bytes,
            close=pool.close,
        )
        created.append(admission)
        transcriber = GatewayTranscriber(
            gateway,
            admission,
            inputs,
            results,
            TranscriptionCommandPlanner(recipe.asr),
            poll_seconds=settings.transcription_poll_seconds,
        )
        created.append(transcriber)
        settlement: AsrSettlementRuntime | _MultiplexedAsrSettlementRuntime
        if is_mux:
            assert active_mux is not None
            settlement_pool_handle = active_mux.write_pool(
                "sn_speech_settlement",
                timeout_seconds=settings.asr_settlement_storage_timeout_seconds,
            )
            settlement = _MultiplexedAsrSettlementRuntime(
                _mux_worker_settings(settings, recipe, gateway_url),
                admission_pool=pool,
                settlement_pool=settlement_pool_handle,
            )
        else:
            settlement = AsrSettlementRuntime(worker_settings(settings))
        created.append(settlement)
        settlement.open()

        def close_service() -> None:
            try:
                settlement.close()
            finally:
                if owns_mux and active_mux is not None:
                    active_mux.close()

        return Transcription(
            PostgresPublicJobs(
                pool, timeout_seconds=settings.transcription_storage_timeout_seconds
            ),
            PyAvAudioProbe(),
            transcriber,
            TranscriptionLimits(
                max_audio_ms=settings.transcription_max_audio_ms,
                max_upload_bytes=settings.transcription_max_upload_bytes,
                timeout_seconds=settings.transcription_timeout_seconds,
            ),
            close=close_service,
        )
    except BaseException:
        for resource in reversed(created):
            closer = getattr(resource, "close", None)
            if callable(closer):
                with contextlib.suppress(Exception):
                    closer()
        if not pool.closed:
            pool.close()
        if owns_mux and active_mux is not None:
            active_mux.close()
        raise


def _debt_checks(
    settings: Settings,
    *,
    mux_pools: ApiMultiplexedPools | None = None,
) -> Callable[[], tuple[dict[str, object], ...]]:
    categories = "unknown/cleanup_pending/route_mismatch/settled_but_held/redacted_held"
    if settings.db_pool_mode == "multiplexed" and mux_pools is not None:
        if settings.transcription_recipe_file is None:
            detail = f"unavailable ({categories}; not configured)"
            return lambda: ({"name": "asr_settlement_debt", "status": "ok", "detail": detail},)
        try:
            recipe = load_transcription_recipe(settings.transcription_recipe_file)
        except Exception:
            detail = f"unavailable ({categories}; not configured)"
            return lambda: ({"name": "asr_settlement_debt", "status": "ok", "detail": detail},)
        binding = recipe.approved.stages[0].runtime_plan.binding
        route = (binding.gateway_id, binding.target_node_id)
        debt_pool = mux_pools.write_pool("sn_speech_settlement", read_only=True)

        def describe_mux() -> tuple[dict[str, object], ...]:
            try:
                detail = read_asr_settlement_debt(
                    "", settings.database_schema, route, pool=debt_pool
                ).detail()
            except Exception as error:
                detail = (f"unavailable ({categories}; reason={type(error).__name__})")[:512]
            return ({"name": "asr_settlement_debt", "status": "ok", "detail": detail},)

        return describe_mux

    try:
        resolved = worker_settings(settings)
    except Exception:
        detail = f"unavailable ({categories}; not configured)"
        return lambda: ({"name": "asr_settlement_debt", "status": "ok", "detail": detail},)
    route = (resolved.gateway_id, resolved.host_node_id)

    def describe() -> tuple[dict[str, object], ...]:
        try:
            debt = read_asr_settlement_debt(resolved.database_url, resolved.schema, route)
            detail = debt.detail()
        except Exception as error:
            detail = (f"unavailable ({categories}; reason={type(error).__name__})")[:512]
        return ({"name": "asr_settlement_debt", "status": "ok", "detail": detail},)

    return describe


def create_app_from_env() -> FastAPI:
    """Factory for ``speechnexus_backend.composition.transcription_runtime:create_app_from_env``."""
    settings = Settings()
    mux_pools = (
        ApiMultiplexedPools.from_settings(settings)
        if settings.db_pool_mode == "multiplexed"
        else None
    )
    transcriptions = None
    speech = None
    try:
        if mux_pools is None:
            transcriptions = build_transcription(settings)
            speech = build_speech(settings)
            return create_app(
                settings=settings,
                transcriptions=transcriptions,
                speech=speech,
                diagnostics_checks=_debt_checks(settings),
            )
        transcriptions = build_transcription(settings, mux_pools=mux_pools)
        speech = build_speech(settings, mux_pools=mux_pools)
        return create_app(
            settings=settings,
            transcriptions=transcriptions,
            speech=speech,
            diagnostics_checks=_debt_checks(settings, mux_pools=mux_pools),
            mux_pools=mux_pools,
        )
    except BaseException:
        for service in (speech, transcriptions):
            if service is not None:
                with contextlib.suppress(Exception):
                    service.close()
        if mux_pools is not None:
            with contextlib.suppress(Exception):
                mux_pools.close()
        raise


__all__ = ["build_transcription", "create_app_from_env"]

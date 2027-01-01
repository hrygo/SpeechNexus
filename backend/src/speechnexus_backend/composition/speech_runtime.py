"""Production composition for synchronous file TTS with qualified builtin voices."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from speechnexus_backend.runtimes.batch_privilege_verifier import ApiMultiplexedPools
from speechnexus_backend.runtimes.settings import Settings
from speechnexus_backend.speech.application.admission import AdmissionService
from speechnexus_backend.speech.application.leases import LeaseService
from speechnexus_backend.speech.application.speech_synthesis import SpeechLimits, SpeechSynthesis
from speechnexus_backend.speech.application.tts_settlement import TtsSettlementWorker
from speechnexus_backend.speech.domain.gateway_origin import require_safe_gateway_origin
from speechnexus_backend.speech.domain.publications import PublicationUnavailableError
from speechnexus_backend.speech.domain.runtime_intents import identifier
from speechnexus_backend.speech.infrastructure.admission_postgres import (
    PostgresAdmissionTransactions,
)
from speechnexus_backend.speech.infrastructure.builtin_voice_qualification import (
    require_builtin_voice,
)
from speechnexus_backend.speech.infrastructure.coordination_keyed_lock_schema import (
    require_coordination_keyed_lock_grants,
)
from speechnexus_backend.speech.infrastructure.gateway_execution_client import (
    GatewayExecutionClient,
    MinioExecutionResultObjects,
)
from speechnexus_backend.speech.infrastructure.gateway_synthesis import GatewaySynthesizer
from speechnexus_backend.speech.infrastructure.leases_postgres import PostgresLeaseTransactions
from speechnexus_backend.speech.infrastructure.postgres_pool import SpeechPool, speech_pool
from speechnexus_backend.speech.infrastructure.qualified_speech_facts_postgres import (
    QualifiedPostgresSpeechFacts,
)
from speechnexus_backend.speech.infrastructure.tts_admission import (
    PostgresOriginalTtsCommands,
    PostgresTtsAdmission,
    PostgresTtsFacts,
)
from speechnexus_backend.speech.infrastructure.tts_recipe import load_tts_recipe
from speechnexus_backend.speech.infrastructure.tts_settlement_postgres import (
    PostgresTtsSettlementStore,
)
from speechnexus_backend.speech.infrastructure.tts_settlement_preflight import (
    require_complete_tts_roots,
)
from speechnexus_backend.speech.infrastructure.tts_slot_queue import (
    PostgresTtsSlotQueue,
    require_tts_slot_queue,
)
from speechnexus_backend.workers.tts_settlement_worker import (
    TtsSettlementRuntime,
    TtsSettlementWorkerSettings,
)

_LOGGER = logging.getLogger(__name__)


class _MultiplexedTtsSettlementRuntime:
    """In-process TTS settlement loop over shared ``sn_speech_settlement`` mux pool."""

    def __init__(
        self,
        settings: TtsSettlementWorkerSettings,
        *,
        settlement_pool: SpeechPool,
    ) -> None:
        self._settings = settings
        self._settlement_pool = settlement_pool
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._store: PostgresTtsSettlementStore | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task[None] | None = None
        self._thread = threading.Thread(
            target=self._thread_main, name="tts-settlement-mux", daemon=True
        )
        self._failed = False

    async def _run_loop(self) -> None:
        identifier(self._settings.gateway_id)
        identifier(self._settings.node_id)
        token = self._settings.credential.get_secret_value()
        if not 16 <= len(token) <= 4096 or any(not 33 <= ord(c) <= 126 for c in token):
            raise ValueError("Invalid gateway credential")
        async with GatewayExecutionClient(
            base_url=self._settings.gateway_url,
            credential=self._settings.credential,
            timeout_seconds=self._settings.gateway_timeout,
            max_retries=0,
            backoff_seconds=0,
        ) as gateway:
            store = PostgresTtsSettlementStore(
                self._settlement_pool, timeout_seconds=self._settings.storage_timeout
            )
            worker = TtsSettlementWorker(
                store,
                gateway,
                LeaseService(
                    PostgresLeaseTransactions(
                        self._settlement_pool, timeout_seconds=self._settings.storage_timeout
                    )
                ),
                gateway_id=self._settings.gateway_id,
                node_id=self._settings.node_id,
                batch_size=self._settings.batch_size,
                poll_seconds=self._settings.poll_seconds,
            )
            self._store = store
            self._ready.set()
            while not self._stop.is_set():
                try:
                    await worker.run_once()
                except Exception:
                    _LOGGER.warning("TTS settlement scan unavailable")
                await asyncio.sleep(self._settings.poll_seconds)

    def _thread_main(self) -> None:
        async def execute() -> None:
            self._loop = asyncio.get_running_loop()
            self._task = asyncio.current_task()
            await self._run_loop()

        try:
            asyncio.run(execute())
        except BaseException:
            self._failed = True
            self._ready.set()

    def open(self) -> PostgresTtsSettlementStore:
        self._thread.start()
        if not self._ready.wait(15) or self._failed or self._store is None:
            self.close()
            raise ValueError("TTS settlement worker failed to start")
        return self._store

    def close(self) -> None:
        self._stop.set()
        if self._thread.is_alive() and self._loop is not None and self._task is not None:
            with contextlib.suppress(RuntimeError):
                self._loop.call_soon_threadsafe(self._task.cancel)
        if self._thread.is_alive():
            self._thread.join(timeout=15)
        if self._thread.is_alive():
            raise RuntimeError("TTS settlement worker failed to stop")


def build_speech(
    settings: Settings,
    *,
    mux_pools: ApiMultiplexedPools | None = None,
) -> SpeechSynthesis | None:
    """Compose only explicit deployment inputs and an independently qualified voice."""
    if settings.speech_enabled == "false":
        # Deliberate disable: an ASR-only deployment keeps every other runtime.
        # Unset stays "on" and a misspelt value never reaches here (the Literal
        # in Settings refuses it at startup), so this cannot mask a typo.
        _LOGGER.info("Synchronous speech disabled by SPEECHNEXUS_SPEECH_ENABLED=false")
        return None
    is_mux = settings.db_pool_mode == "multiplexed"
    gateway_url = settings.file_tts_gateway_url
    shared_tts_slot = settings.effective_speech_shared_tts_slot_enabled
    settlement_value = (
        settings.api_mux_database_url if is_mux else settings.speech_settlement_database_url
    )
    required = (
        ("SPEECHNEXUS_SPEECH_RECIPE_FILE", settings.speech_recipe_file),
        ("SPEECHNEXUS_SPEECH_DEFAULT_LANGUAGE", settings.speech_default_language),
        ("SPEECHNEXUS_SPEECH_SETTLEMENT_DATABASE_URL", settlement_value),
        ("SPEECHNEXUS_EXECUTION_GATEWAY_BASE_URL", gateway_url),
        (
            "SPEECHNEXUS_EXECUTION_GATEWAY_COMPONENT_CREDENTIAL",
            settings.execution_gateway_component_credential,
        ),
        ("SPEECHNEXUS_OBJECT_STORAGE_ACCESS_KEY", settings.object_storage_access_key),
        ("SPEECHNEXUS_OBJECT_STORAGE_SECRET_KEY", settings.object_storage_secret_key),
    )
    missing = [name for name, value in required if value is None]
    if missing:
        _LOGGER.warning(
            "Synchronous speech unavailable; missing configuration: %s", ", ".join(missing)
        )
        return None
    assert settings.speech_recipe_file is not None
    assert settings.speech_default_language is not None
    assert gateway_url is not None
    assert settings.object_storage_access_key is not None
    assert settings.object_storage_secret_key is not None
    # The synchronous route presents the component credential twice (its own
    # gateway client and the settlement runtime), so the origin rule is decided
    # before the private recipe, the pool or the fact reader: a deployment that
    # cannot carry the credential fails at startup instead of serving 503s.
    require_safe_gateway_origin(
        str(gateway_url),
        allow_plaintext_origin=settings.execution_gateway_allow_plaintext_origin,
        label="Synchronous speech gateway",
    )
    recipe = load_tts_recipe(settings.speech_recipe_file)
    if recipe.approved.admission_expires_at_us <= time.time_ns() // 1_000:
        _LOGGER.warning("Synchronous speech unavailable; private recipe expired")
        return None

    owns_mux = False
    active_mux = mux_pools
    if is_mux:
        if active_mux is None:
            active_mux = ApiMultiplexedPools.from_settings(settings)
            owns_mux = True
        active_mux.verify_once(extra_roles=("sn_api", "sn_speech_settlement"))
        pool: SpeechPool = active_mux.write_pool(
            "sn_api", timeout_seconds=settings.speech_storage_timeout_seconds
        )
    else:
        pool = speech_pool(
            settings.database_url.get_secret_value(),
            schema=settings.database_schema,
            name="speech-synthesis",
        )

    results: MinioExecutionResultObjects | None = None
    gateway: GatewayExecutionClient | None = None
    synthesizer: GatewaySynthesizer | None = None
    settlement: TtsSettlementRuntime | _MultiplexedTtsSettlementRuntime | None = None
    try:
        pool.open()
        # Order is part of the contract: ``require_complete_tts_roots`` is the first gate and
        # reports an unmigrated cluster as one ``FAIL:`` line. Verifying the keyed lock
        # surface before it would raise a traceback for the same missing-migration cause and
        # take that documented refusal away from the operator.
        require_complete_tts_roots(pool, timeout_seconds=settings.speech_storage_timeout_seconds)
        if not is_mux:
            # In dedicated mode, verify the keyed lock surface per pool; in multiplexed mode
            # the 1-query batch privilege verifier already validated all declared grants.
            with pool.connection(timeout=3) as connection:
                connection.execute("SET LOCAL statement_timeout='3s'")
                require_coordination_keyed_lock_grants(
                    connection, settings.database_schema, subject="Synchronous speech"
                )
                if shared_tts_slot:
                    require_tts_slot_queue(connection)
        elif shared_tts_slot:
            with pool.connection(timeout=3) as connection:
                require_tts_slot_queue(connection)
        facts = QualifiedPostgresSpeechFacts(
            pool, recipe, timeout_seconds=settings.speech_storage_timeout_seconds
        )
        try:
            qualified = facts.has_qualified_voice()
        except PublicationUnavailableError:
            qualified = False
        if not qualified:
            _LOGGER.warning("Synchronous speech unavailable; no current qualified voice")
            pool.close()
            if owns_mux and active_mux is not None:
                active_mux.close()
            return None
        binding = recipe.approved.stages[0].runtime_plan.binding
        worker_settings = TtsSettlementWorkerSettings.model_validate(
            {
                "SPEECHNEXUS_DATABASE_URL": (
                    settings.api_mux_database_url if is_mux else settings.database_url
                ),
                "SPEECHNEXUS_TTS_SETTLEMENT_DATABASE_URL": settlement_value,
                "SPEECHNEXUS_DATABASE_SCHEMA": settings.database_schema,
                "SPEECHNEXUS_TTS_GATEWAY_ID": binding.gateway_id,
                "SPEECHNEXUS_TTS_HOST_NODE_ID": binding.target_node_id,
                "SPEECHNEXUS_EXECUTION_GATEWAY_BASE_URL": str(gateway_url),
                "SPEECHNEXUS_EXECUTION_GATEWAY_ALLOW_PLAINTEXT_ORIGIN": (
                    settings.execution_gateway_allow_plaintext_origin
                ),
                "SPEECHNEXUS_EXECUTION_GATEWAY_COMPONENT_CREDENTIAL": (
                    settings.execution_gateway_component_credential
                ),
            }
        )
        if is_mux:
            assert active_mux is not None
            settlement = _MultiplexedTtsSettlementRuntime(
                worker_settings,
                settlement_pool=active_mux.write_pool(
                    "sn_speech_settlement",
                    timeout_seconds=worker_settings.storage_timeout,
                ),
            )
        else:
            settlement = TtsSettlementRuntime(worker_settings)
        cancellation = settlement.open()
        slot_queue = (
            PostgresTtsSlotQueue(pool, timeout_seconds=settings.speech_storage_timeout_seconds)
            if shared_tts_slot
            else None
        )

        def close_admission() -> None:
            try:
                pool.close()
            finally:
                if owns_mux and active_mux is not None:
                    active_mux.close()

        admission = PostgresTtsAdmission(
            PostgresTtsFacts(pool, timeout_seconds=settings.speech_storage_timeout_seconds),
            AdmissionService(
                PostgresAdmissionTransactions(
                    pool,
                    max_command_bytes=settings.speech_max_command_bytes,
                    timeout_seconds=settings.speech_storage_timeout_seconds,
                    enforce_binding_disable=True,
                    require_builtin_voice=require_builtin_voice,
                    tts_slot_queue=slot_queue,
                )
            ),
            PostgresOriginalTtsCommands(
                pool, timeout_seconds=settings.speech_storage_timeout_seconds
            ),
            recipe,
            max_command_bytes=settings.speech_max_command_bytes,
            default_language=settings.speech_default_language,
            close=close_admission,
            tts_slot_queue=slot_queue,
        )
        results = MinioExecutionResultObjects(
            endpoint=str(settings.object_storage_endpoint),
            bucket=settings.object_storage_bucket,
            access_key=settings.object_storage_access_key.get_secret_value(),
            secret_key=settings.object_storage_secret_key.get_secret_value(),
            max_bytes=settings.speech_max_payload_bytes,
        )
        gateway_settings = settings.model_copy(update={"execution_gateway_base_url": gateway_url})
        gateway = GatewayExecutionClient.from_settings(gateway_settings)
        synthesizer = GatewaySynthesizer(
            gateway,
            admission,
            results,
            poll_seconds=settings.speech_poll_seconds,
            cancellation=cancellation,
            settlement_runtime=settlement,
        )
        return SpeechSynthesis(
            facts,
            synthesizer,
            SpeechLimits(
                max_output_audio_ms=settings.speech_max_output_audio_ms,
                max_payload_bytes=settings.speech_max_payload_bytes,
                timeout_seconds=settings.speech_timeout_seconds,
            ),
        )
    except BaseException:
        if synthesizer is not None:
            with contextlib.suppress(Exception):
                synthesizer.close()
        else:
            if gateway is not None:
                # A newly created client has not yet been used on the gateway loop.
                with contextlib.suppress(Exception), ThreadPoolExecutor(max_workers=1) as executor:
                    executor.submit(lambda: asyncio.run(gateway.aclose())).result()
            if results is not None:
                with contextlib.suppress(Exception):
                    results.close()
            if settlement is not None:
                with contextlib.suppress(Exception):
                    settlement.close()
            if not pool.closed:
                pool.close()
            if owns_mux and active_mux is not None:
                with contextlib.suppress(Exception):
                    active_mux.close()
        raise


__all__ = ["build_speech"]

"""Compose the API's private realtime session authority."""

import logging
import uuid
from typing import Any

from speechnexus_contracts.realtime import parse

from speechnexus_backend.runtimes.pool_diagnostics import PoolDiagnostics
from speechnexus_backend.runtimes.realtime_cleanup_privileges import verify_realtime_role_grants
from speechnexus_backend.runtimes.settings import Settings
from speechnexus_backend.speech.application.realtime_sessions import RealtimeSessions
from speechnexus_backend.speech.domain.realtime_sessions import (
    SessionCreateIntent,
    SessionPlan,
    SessionRejectedError,
)
from speechnexus_backend.speech.domain.runtime_intents import identifier
from speechnexus_backend.speech.infrastructure.job_schema_preflight import require_migrated_schema
from speechnexus_backend.speech.infrastructure.postgres_pool import SpeechPool, speech_pool
from speechnexus_backend.speech.infrastructure.realtime_admission_facts_postgres import (
    PostgresRealtimeAdmissionPlanner,
)
from speechnexus_backend.speech.infrastructure.realtime_admission_recipe import (
    RealtimeRecipe,
    matches_realtime_plan,
)
from speechnexus_backend.speech.infrastructure.realtime_recipe_file import (
    load_realtime_asr_recipe,
    load_realtime_duplex_recipe,
    load_realtime_tts_recipe,
)
from speechnexus_backend.speech.infrastructure.realtime_session_grants import (
    SESSION_FULL_READ,
    SESSION_INSERT_COLUMNS,
    SESSION_READ_COLUMNS,
    SESSION_TABLES,
    SESSION_UPDATE_COLUMNS,
)
from speechnexus_backend.speech.infrastructure.realtime_session_policy import (
    PostgresRealtimeSessionPolicy,
)
from speechnexus_backend.speech.infrastructure.realtime_sessions_postgres import (
    PostgresRealtimeSessions,
    SpeechCursor,
)
from speechnexus_backend.speech.infrastructure.tts_recipe import load_tts_recipe
from speechnexus_portable_sql.realtime_fence import QUALIFICATION_REALTIME_DEPLOYMENT_PREFIX
from speechnexus_portable_sql.vendor import PoolClosed, PoolTimeout, TooManyRequests, psycopg

_DSN_VARIABLE = "SPEECHNEXUS_REALTIME_SESSION_DATABASE_URL"


def realtime_asr_sdk_defaults(settings: Settings) -> tuple[str, dict[str, Any]] | None:
    config = settings.realtime_asr_sdk_defaults
    if config is None:
        return None
    key = "SPEECHNEXUS_REALTIME_ASR_SDK_DEFAULTS"
    if (
        settings.process_role not in ("api", "realtime-gateway")
        or settings.realtime_asr_enabled != "true"
    ):
        raise ValueError(f"{key} requires realtime ASR on the API role")
    model = config.get("model")
    if (
        set(config) != {"model", "binding", "profile"}
        or not isinstance(model, str)
        or not 1 <= len(model) <= 128
        or not model.strip()
    ):
        raise ValueError(
            f"{key} requires a public model name and exact profile and binding references"
        )
    try:
        request = parse(
            "RealtimeSessionCreateRequest",
            {
                "profile": config["profile"],
                "models": {"asr": config["binding"]},
                "modalities": ["asr"],
            },
        )
    except ValueError:
        raise ValueError(f"{key} has an invalid profile or binding reference") from None
    return model, dict(request)


def realtime_sessions_enabled(settings: Settings) -> bool:
    return settings.realtime_duplex_recipe_file is not None or "true" in (
        settings.realtime_asr_enabled,
        settings.realtime_tts_enabled,
    )


def require_realtime_api_role(settings: Settings) -> None:
    if settings.process_role not in ("api", "realtime-gateway") and (
        realtime_sessions_enabled(settings) or settings.realtime_session_database_url is not None
    ):
        raise ValueError("Configure an explicit API realtime session identity")


class RealtimeSessionRuntime:
    def __init__(self, settings: Settings) -> None:
        require_realtime_api_role(settings)
        if settings.realtime_session_database_url is None:
            raise ValueError(f"Realtime session admission requires {_DSN_VARIABLE}")
        deployment = settings.realtime_deployment_id
        try:
            if deployment is None or deployment.startswith(
                QUALIFICATION_REALTIME_DEPLOYMENT_PREFIX
            ):
                raise ValueError
            identifier(deployment)
        except ValueError:
            raise ValueError(
                "Set SPEECHNEXUS_REALTIME_DEPLOYMENT_ID to the configured cleanup deployment ID"
            ) from None
        asr = tts = None
        if settings.realtime_asr_enabled == "true":
            if settings.realtime_asr_recipe_file is None:
                raise ValueError("Configure SPEECHNEXUS_REALTIME_ASR_RECIPE_FILE")
            asr = load_realtime_asr_recipe(settings.realtime_asr_recipe_file)
        if settings.realtime_tts_enabled == "true":
            if settings.realtime_tts_recipe_file is None:
                raise ValueError("Configure SPEECHNEXUS_REALTIME_TTS_RECIPE_FILE")
            tts = load_realtime_tts_recipe(settings.realtime_tts_recipe_file)
            if (
                settings.effective_speech_shared_tts_slot_enabled
                and settings.speech_recipe_file is not None
            ):
                file_tts = load_tts_recipe(settings.speech_recipe_file)
                (file_stage,) = file_tts.approved.stages
                (talker,) = tts.approved.stages
                (pin,) = tts.stage_pins
                if (
                    file_tts.instance_id != pin.instance_id
                    or file_stage.runtime_plan != talker.runtime_plan
                    or talker.runtime_plan.max_slots != 1
                    or (file_tts.reserved_slots, talker.minimum_slots) != (1, 1)
                ):
                    raise ValueError("Shared TTS recipes must pin the same one-slot runtime")
        singles = tuple(recipe for recipe in (asr, tts) if recipe is not None)
        duplex = None
        if settings.realtime_duplex_recipe_file is not None:
            if asr is None or tts is None:
                raise ValueError(
                    "SPEECHNEXUS_REALTIME_DUPLEX_RECIPE_FILE requires both realtime recipes enabled"
                )
            duplex = load_realtime_duplex_recipe(
                settings.realtime_duplex_recipe_file, asr=asr, tts=tts
            )
        self._recipes: tuple[RealtimeRecipe, ...] = (
            (*singles, duplex) if duplex is not None else singles
        )
        if not singles:
            raise ValueError("Enable at least one realtime recipe")
        self.gateway_targets = tuple(
            dict.fromkeys(
                (stage.runtime_plan.binding.gateway_id, stage.runtime_plan.binding.target_node_id)
                for recipe in singles
                for stage in recipe.approved.stages
            )
        )
        self._policy = PostgresRealtimeSessionPolicy(
            max_segment_ms=settings.capability_max_segment_ms,
            max_session_duration_ms=settings.capability_max_realtime_session_ms,
            tts_recipe=tts,
            duplex_recipe=duplex,
        )
        self._shared_tts_slot = settings.effective_speech_shared_tts_slot_enabled
        self._dsn = settings.realtime_session_database_url
        self._schema = settings.database_schema
        self._timeout = settings.realtime_session_transaction_timeout_seconds
        self._default_workspace_id = settings.capability_default_workspace_id
        self.deployment_id = deployment
        self._pool: SpeechPool | None = None
        self._diagnostics: PoolDiagnostics | None = None
        self.store: PostgresRealtimeSessions | None = None
        self.sessions: RealtimeSessions | None = None

    def _resolve(self, cursor: SpeechCursor, intent: SessionCreateIntent) -> SessionPlan:
        plan = self._policy.resolve(cursor, intent)
        if not any(
            matches_realtime_plan(intent.workspace_id, plan, recipe) for recipe in self._recipes
        ):
            raise SessionRejectedError("model_binding_task_not_supported")
        return plan

    def open(self) -> None:
        if self._pool is not None:
            raise ValueError("Realtime session database is already open")
        name = "speech-realtime-sessions-" + uuid.uuid4().hex
        self._diagnostics = PoolDiagnostics(
            name, "Realtime session database connection unavailable"
        )
        logging.getLogger("psycopg.pool").addFilter(self._diagnostics)
        try:
            pool = speech_pool(self._dsn.get_secret_value(), schema=self._schema, name=name)
            self._pool = pool
            pool.open()
            with pool.connection(timeout=self._timeout) as connection:
                connection.execute(
                    "SELECT set_config('statement_timeout', ?, true)",
                    (str(max(1, int(self._timeout * 1000))),),
                )
                require_migrated_schema(connection, self._schema, SESSION_TABLES)
                verify_realtime_role_grants(
                    connection,
                    self._schema,
                    subject=_DSN_VARIABLE,
                    declaration="realtime_session_grants",
                    tables=SESSION_TABLES,
                    full_read=SESSION_FULL_READ,
                    read=SESSION_READ_COLUMNS,
                    insert=SESSION_INSERT_COLUMNS,
                    update=SESSION_UPDATE_COLUMNS,
                )
        except psycopg.Error, PoolClosed, PoolTimeout, TooManyRequests:
            self.close()
            raise ValueError(f"{_DSN_VARIABLE} cannot open the realtime session database") from None
        except BaseException:
            self.close()
            raise
        max_command_bytes = 65_536
        self.store = PostgresRealtimeSessions(
            pool,
            self._resolve,
            check_workspace=self._policy.check_workspace,
            timeout_seconds=self._timeout,
            prepare_connection=PostgresRealtimeAdmissionPlanner(
                self._recipes, max_command_bytes=max_command_bytes
            ),
            max_command_bytes=max_command_bytes,
            shared_tts_slot=self._shared_tts_slot,
        )
        self.sessions = RealtimeSessions(
            self.store,
            deployment_id=self.deployment_id,
            default_workspace_id=self._default_workspace_id,
        )

    def close(self) -> None:
        self.sessions = None
        self.store = None
        try:
            if self._pool is not None:
                self._pool.close()
                self._pool = None
        finally:
            if self._diagnostics is not None:
                logging.getLogger("psycopg.pool").removeFilter(self._diagnostics)
                self._diagnostics = None

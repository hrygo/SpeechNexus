"""Validated process configuration for the speech backend."""

from __future__ import annotations

from ipaddress import ip_address
from pathlib import Path
from typing import Any, Literal, Self
from urllib.parse import urlsplit

from pydantic import AnyHttpUrl, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from speechnexus_backend.runtimes.environment import (
    PLANES,
    refuse_unrecognised_prefixed_environment,
)
from speechnexus_backend.speech.application.gateway_lane_catalog import GatewayLaneCatalog
from speechnexus_backend.speech.domain.gateway_origin import plaintext_origin_opt_in
from speechnexus_backend.speech.domain.job_dispatch import parse_dispatch_kinds

ProcessRole = Literal[
    "api",
    "realtime-gateway",
    "scheduler",
    "job-worker",
    "workbench-api",
    "workbench-export-worker",
]


class Settings(BaseSettings):
    """Runtime settings loaded from SPEECHNEXUS_* environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_prefix="SPEECHNEXUS_",
        extra="ignore",
        frozen=True,
        hide_input_in_errors=True,
    )

    environment: Literal["development", "test", "staging", "production"] = "development"
    service_name: str = Field(default="speechnexus-api", min_length=1, max_length=64)
    process_role: ProcessRole = "api"
    node_id: str = Field(default="node-local-1", min_length=1, max_length=128)
    instance_id: str = Field(default="api-1", min_length=1, max_length=128)
    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)
    log_level: Literal["debug", "info", "warning", "error", "critical"] = "info"

    database_url: SecretStr
    db_pool_mode: Literal["dedicated", "multiplexed"] = "dedicated"
    read_mux_pool_max_size: int = Field(default=4, ge=1, le=64)
    write_mux_pool_max_size: int = Field(default=4, ge=1, le=64)
    time_probe_pool_max_size: int = Field(default=4, ge=1, le=64)
    api_mux_database_url: SecretStr | None = Field(default=None, min_length=1)
    realtime_mux_database_url: SecretStr | None = Field(default=None, min_length=1)
    time_probe_database_url: SecretStr | None = Field(default=None, min_length=1)
    object_storage_endpoint: AnyHttpUrl
    object_storage_healthcheck_url: AnyHttpUrl
    object_storage_bucket: str = Field(min_length=3, max_length=63)
    readiness_timeout_seconds: float = Field(default=3.0, gt=0, le=30)
    database_schema: str = Field(default="speech", pattern=r"^[a-z][a-z0-9_]{2,62}$")
    # Optional dedicated read-only DSN for the cancellation-debt diagnostic. It is
    # separate on purpose: the API identity must not be granted the fence, ledger,
    # lease or execution tables just to populate a readiness detail (#852 review
    # P1), and a deployment that does not provision such a role simply gets
    # `cancellation_debt: unavailable (not configured)`.
    readiness_cancellation_dsn: SecretStr | None = None
    object_storage_access_key: SecretStr | None = Field(default=None, min_length=1)
    object_storage_secret_key: SecretStr | None = Field(default=None, min_length=1)
    asset_default_ttl_seconds: int | None = Field(default=604800, ge=60, le=31536000)
    asset_max_bytes: int = Field(default=4 * 1024 * 1024, ge=1, le=4 * 1024 * 1024)
    asset_upload_concurrency: int = Field(default=4, ge=1, le=4)
    asset_receive_timeout_seconds: float = Field(default=30, gt=0, le=120)
    asset_maintenance_interval_seconds: float = Field(default=5, gt=0, le=300)
    asset_maintenance_batch_size: int = Field(default=10, ge=1, le=100)
    asset_allowed_hosts: tuple[str, ...] = ("localhost", "127.0.0.1", "::1")
    asset_allowed_origins: tuple[str, ...] = ()
    # The default text inspector keeps asr_input/voice_reference unavailable; the
    # audio kind requires a configured HTTP inspector and never falls back to text.
    # Audio bytes are decoded by the separate `asset-inspector` deployment unit, so
    # this process holds only the request policy it revalidates locally.
    asset_inspector: Literal["text", "audio"] = "text"
    asset_inspection_url: AnyHttpUrl | None = None
    asset_inspection_token: SecretStr | None = Field(default=None, min_length=1)
    asset_inspection_timeout_seconds: float = Field(default=15, gt=0, le=60)
    asset_inspection_max_response_bytes: int = Field(default=4096, ge=1, le=65536)
    # Retained API-side policy for the audio inspector: the duration ceiling, the
    # local byte ceiling, the decode budget sent as a request header, and the
    # receipt bound. The remaining eight keys have no consumer left: the five
    # local process selectors and `audio_inspection_memory_bytes`, `_cpu_seconds`
    # and `_output_bytes` are declared so a stale environment is refused at
    # startup instead of being silently ignored (see `_RETIRED_PREREQUISITES` and
    # `_MIGRATED_LIMITS` in `asset_runtime.py`). They stay declared for that
    # diagnostic value alone.
    audio_inspection_runtime_root: Path | None = None
    audio_inspection_command: str = ""
    audio_inspection_launcher_python: str = ""
    audio_inspection_bubblewrap: Path | None = None
    audio_inspection_prlimit: Path | None = None
    audio_inspection_max_duration_ms: int = Field(default=120_000, ge=1, le=86_400_000)
    # A reference clip is a different asset from one ASR utterance, so its media
    # ceiling is configured separately. The clone policy the gateway enforces
    # admits 1-60 s of reference audio; this ceiling spans exactly that range, so
    # an upload can never become a `ready` asset that every clone call refuses.
    # An operator may narrow it, never widen it.
    audio_inspection_max_reference_duration_ms: int = Field(default=60_000, ge=1_000, le=60_000)
    audio_inspection_max_input_bytes: int = Field(default=25 * 1024 * 1024, ge=1, le=1024**3)
    audio_inspection_memory_bytes: int = Field(default=256 * 1024**2, ge=64 * 1024**2, le=1024**3)
    audio_inspection_cpu_seconds: int = Field(default=5, ge=1, le=30)
    audio_inspection_wall_seconds: float = Field(default=10, gt=0, le=60)
    audio_inspection_output_bytes: int = Field(default=4096, ge=1, le=65536)
    audio_inspection_max_receipt_bytes: int = Field(default=4096, ge=1, le=65536)
    profile_writer_database_url: SecretStr | None = Field(default=None, min_length=1)
    profile_receive_max_bytes: int = Field(default=262144, ge=1, le=1048576)
    profile_receive_concurrency: int = Field(default=4, ge=1, le=4)
    profile_receive_timeout_seconds: float = Field(default=5, gt=0, le=30)
    profile_transaction_timeout_seconds: float = Field(default=3, gt=0, le=30)
    # Publication authority is deployment-owned reviewed evidence, never a
    # default. The writer starts only with a readable document; a missing,
    # unreadable or malformed one stops startup naming this key instead of
    # letting a publication answer 503 profile_result_unknown after the write.
    profile_publication_evidence_file: Path | None = None

    model_catalog_reader_database_url: SecretStr | None = Field(default=None, min_length=1)
    model_catalog_read_concurrency: int = Field(default=2, ge=1, le=4)
    model_catalog_read_timeout_seconds: float = Field(default=3, gt=0, le=30)

    artifact_reader_database_url: SecretStr | None = Field(default=None, min_length=1)
    artifact_read_timeout_seconds: float = Field(default=3, gt=0, le=30)
    # The retention sweep is a separate process that reads committed Artifact rows
    # and moves their state through the same API runtime role
    # (`artifact_retention_grants`), so it reuses `database_url` rather than
    # introducing a second identity. The interval and the batch are the whole
    # bound on one pass; the retention window itself is recorded per row at
    # publication (`SPEECHNEXUS_ARTIFACT_RETENTION_SECONDS`) and is never
    # re-derived here.
    artifact_retention_interval_seconds: float = Field(default=60, gt=0, le=3600)
    artifact_retention_batch_size: int = Field(default=10, ge=1, le=100)

    resource_pool_reader_database_url: SecretStr | None = Field(default=None, min_length=1)
    resource_pool_read_concurrency: int = Field(default=2, ge=1, le=4)
    resource_pool_read_timeout_seconds: float = Field(default=3, gt=0, le=30)

    admin_observability_reader_database_url: SecretStr | None = Field(default=None, min_length=1)
    admin_observability_read_concurrency: int = Field(default=2, ge=1, le=4)
    admin_observability_read_timeout_seconds: float = Field(default=3, gt=0, le=30)
    telemetry_writer_database_url: SecretStr | None = Field(default=None, min_length=1)

    binding_list_reader_database_url: SecretStr | None = Field(default=None, min_length=1)
    binding_list_read_concurrency: int = Field(default=2, ge=1, le=4)
    binding_list_read_timeout_seconds: float = Field(default=3, gt=0, le=30)

    audit_reader_database_url: SecretStr | None = Field(default=None, min_length=1)
    audit_read_concurrency: int = Field(default=2, ge=1, le=4)
    audit_read_timeout_seconds: float = Field(default=3, gt=0, le=30)

    model_instance_reader_database_url: SecretStr | None = Field(default=None, min_length=1)
    model_instance_read_concurrency: int = Field(default=2, ge=1, le=4)
    model_instance_read_timeout_seconds: float = Field(default=3, gt=0, le=30)

    workspace_writer_database_url: SecretStr | None = Field(default=None, min_length=1)

    capability_default_workspace_id: str = Field(
        default="workspace-default", pattern=r"^[a-z0-9][a-z0-9._:-]{1,126}[a-z0-9]$"
    )
    capability_policy_revision: int = Field(default=1, ge=1, le=9_999_999_999_999_999_999)
    capability_max_text_codepoints: int = Field(default=1_000_000, ge=1, le=1_000_000)
    capability_max_segment_ms: int = Field(default=30_000, ge=1000, le=30_000)
    capability_max_realtime_session_ms: int = Field(default=600_000, ge=60_000)
    capability_max_queue_wait_ms: int = Field(default=600_000, ge=0)

    pronunciation_reader_database_url: SecretStr | None = Field(default=None, min_length=1)
    pronunciation_read_concurrency: int = Field(default=4, ge=1, le=4)
    pronunciation_read_timeout_seconds: float = Field(default=3, gt=0, le=30)
    pronunciation_writer_database_url: SecretStr | None = Field(default=None, min_length=1)
    pronunciation_publisher_database_url: SecretStr | None = Field(default=None, min_length=1)
    pronunciation_write_concurrency: int = Field(default=4, ge=1, le=4)
    pronunciation_receive_max_bytes: int = Field(
        default=32 * 1024 * 1024, ge=1024, le=32 * 1024 * 1024
    )
    pronunciation_receive_timeout_seconds: float = Field(default=30, gt=0, le=120)
    pronunciation_transaction_timeout_seconds: float = Field(default=3, gt=0, le=30)

    binding_writer_database_url: SecretStr | None = Field(default=None, min_length=1)
    binding_defaults_writer_database_url: SecretStr | None = Field(default=None, min_length=1)
    binding_admin_reader_database_url: SecretStr | None = Field(default=None, min_length=1)
    binding_lifecycle_database_url: SecretStr | None = Field(default=None, min_length=1)
    binding_receive_max_bytes: int = Field(default=262144, ge=1, le=1048576)
    binding_receive_concurrency: int = Field(default=4, ge=1, le=4)
    binding_receive_timeout_seconds: float = Field(default=5, gt=0, le=30)
    binding_transaction_timeout_seconds: float = Field(default=3, gt=0, le=30)

    quarantine_release_database_url: SecretStr | None = Field(default=None, min_length=1)
    quarantine_release_concurrency: int = Field(default=2, ge=1, le=4)
    quarantine_release_receive_max_bytes: int = Field(default=16384, ge=1, le=262144)
    quarantine_release_receive_timeout_seconds: float = Field(default=5, gt=0, le=30)
    quarantine_release_transaction_timeout_seconds: float = Field(default=3, gt=0, le=30)

    job_writer_database_url: SecretStr | None = Field(default=None, min_length=1)
    job_admission_database_url: SecretStr | None = Field(default=None, min_length=1)
    # Deployments can publish the worker's kind selection to limit new admissions.
    # An unset selection preserves admission for every kind supported by the release.
    job_dispatch_kinds: str | None = None
    voice_publisher_database_url: SecretStr | None = Field(default=None, min_length=1)
    job_receive_max_bytes: int = Field(default=262144, ge=1, le=1048576)
    job_receive_timeout_seconds: float = Field(default=5, gt=0, le=30)
    job_transaction_timeout_seconds: float = Field(default=3, gt=0, le=30)
    job_event_heartbeat_seconds: float = Field(default=15, gt=0, le=60)
    job_event_send_timeout_seconds: float = Field(default=10, gt=0, le=60)

    gateway_lane_catalog_file: Path | None = None
    execution_gateway_base_url: AnyHttpUrl | None = None
    execution_gateway_allow_plaintext_origin: str = ""
    execution_gateway_component_credential: SecretStr | None = Field(default=None, min_length=1)
    execution_gateway_timeout_seconds: float = Field(default=10, gt=0, le=600)
    execution_gateway_max_retries: int = Field(default=2, ge=0, le=5)
    execution_gateway_backoff_seconds: float = Field(default=0.25, ge=0, le=10)
    execution_gateway_max_response_bytes: int = Field(default=1_048_576, ge=1024, le=4_194_304)

    realtime_asr_enabled: Literal["true", "false"] = "false"
    realtime_tts_enabled: Literal["true", "false"] = "false"
    realtime_session_database_url: SecretStr | None = Field(default=None, min_length=1)
    realtime_deployment_id: str | None = None
    realtime_asr_recipe_file: Path | None = None
    realtime_asr_sdk_defaults: dict[str, Any] | None = None
    realtime_tts_recipe_file: Path | None = None
    realtime_duplex_recipe_file: Path | None = None
    realtime_session_transaction_timeout_seconds: float = Field(default=3, gt=0, le=30)
    realtime_gateway_base_url: AnyHttpUrl | None = None
    realtime_gateway_routes: SecretStr | None = None
    realtime_gateway_ca_file: Path | None = None
    realtime_public_trusted_proxy_ips: tuple[str, ...] = ()

    transcription_recipe_file: Path | None = None
    transcription_gateway_base_url: AnyHttpUrl | None = None
    transcription_gateway_allow_plaintext_origin: str = ""
    transcription_input_bucket: str | None = Field(default=None, min_length=3, max_length=63)
    transcription_poll_seconds: float = Field(default=0.25, gt=0, le=30)
    transcription_max_audio_ms: int = Field(default=120_000, ge=100, le=3_600_000)
    transcription_max_upload_bytes: int = Field(
        default=25 * 1024 * 1024, ge=1024, le=64 * 1024 * 1024
    )
    transcription_timeout_seconds: float = Field(default=120, gt=0, le=600)
    transcription_max_command_bytes: int = Field(default=65_536, ge=1024, le=1_048_576)
    transcription_storage_timeout_seconds: float = Field(default=3, gt=0, le=30)
    asr_settlement_poll_seconds: float = Field(default=1, ge=0.1, le=300, allow_inf_nan=False)
    asr_settlement_batch_size: int = Field(default=32, ge=1, le=128)
    asr_settlement_storage_timeout_seconds: float = Field(default=3, gt=0, le=30)

    speech_enabled: Literal["true", "false"] = "true"
    speech_shared_tts_slot_enabled: bool = False
    speech_recipe_file: Path | None = None
    speech_settlement_database_url: SecretStr | None = Field(default=None, min_length=1)
    speech_default_language: str | None = Field(
        default=None, pattern=r"^[a-z]{2,3}(-[A-Za-z0-9]{2,8}){0,4}$"
    )
    speech_poll_seconds: float = Field(default=0.25, gt=0, le=30)
    speech_timeout_seconds: float = Field(default=120, gt=0, le=600)
    speech_storage_timeout_seconds: float = Field(default=3, gt=0, le=30)
    speech_max_command_bytes: int = Field(default=65_536, ge=1024, le=1_048_576)
    speech_max_output_audio_ms: int = Field(default=120_000, ge=100, le=3_600_000)
    speech_max_payload_bytes: int = Field(default=8 * 1024 * 1024, ge=1024, le=64 * 1024 * 1024)

    def load_gateway_lane_catalog(self) -> GatewayLaneCatalog | None:
        if self.gateway_lane_catalog_file is None:
            return None
        return GatewayLaneCatalog.from_file(
            self.gateway_lane_catalog_file,
            allow_plaintext_origin=self.execution_gateway_allow_plaintext_origin,
        )

    @property
    def file_asr_gateway_url(self) -> AnyHttpUrl | None:
        catalog = self.load_gateway_lane_catalog()
        if catalog is not None and catalog.asr_file is not None:
            return AnyHttpUrl(catalog.asr_file.origin)
        return self.transcription_gateway_base_url or self.execution_gateway_base_url

    @property
    def file_tts_gateway_url(self) -> AnyHttpUrl | None:
        catalog = self.load_gateway_lane_catalog()
        if catalog is not None and catalog.tts_file is not None:
            return AnyHttpUrl(catalog.tts_file.origin)
        return self.execution_gateway_base_url

    @property
    def effective_speech_shared_tts_slot_enabled(self) -> bool:
        catalog = self.load_gateway_lane_catalog()
        if catalog is not None and catalog.tts_file is not None:
            return self.speech_shared_tts_slot_enabled or catalog.tts_file.shared_realtime_slot
        return self.speech_shared_tts_slot_enabled

    @property
    def file_asr_gateway_plaintext_origin(self) -> str:
        return (
            self.transcription_gateway_allow_plaintext_origin
            or self.execution_gateway_allow_plaintext_origin
        )

    @model_validator(mode="before")
    @classmethod
    def default_realtime_gateway_non_object_fields(cls, values: Any) -> Any:
        if not isinstance(values, dict):
            return values
        raw_role = values.get("process_role") or values.get("SPEECHNEXUS_PROCESS_ROLE")
        if isinstance(raw_role, str) and raw_role.strip() == "realtime-gateway":
            updated = dict(values)
            has_db = any(
                bool(str(updated.get(k) or "").strip())
                for k in ("database_url", "SPEECHNEXUS_DATABASE_URL")
            )
            if not has_db:
                fallback_db = (
                    updated.get("realtime_mux_database_url")
                    or updated.get("SPEECHNEXUS_REALTIME_MUX_DATABASE_URL")
                    or updated.get("realtime_session_database_url")
                    or updated.get("SPEECHNEXUS_REALTIME_SESSION_DATABASE_URL")
                )
                if fallback_db:
                    updated["database_url"] = fallback_db
            for field_key, env_key, default_val in (
                (
                    "read_mux_pool_max_size",
                    "SPEECHNEXUS_READ_MUX_POOL_MAX_SIZE",
                    2,
                ),
                (
                    "write_mux_pool_max_size",
                    "SPEECHNEXUS_WRITE_MUX_POOL_MAX_SIZE",
                    2,
                ),
                (
                    "time_probe_pool_max_size",
                    "SPEECHNEXUS_TIME_PROBE_POOL_MAX_SIZE",
                    2,
                ),
                (
                    "object_storage_endpoint",
                    "SPEECHNEXUS_OBJECT_STORAGE_ENDPOINT",
                    "http://127.0.0.1:9000",
                ),
                (
                    "object_storage_healthcheck_url",
                    "SPEECHNEXUS_OBJECT_STORAGE_HEALTHCHECK_URL",
                    "http://127.0.0.1:9000/minio/health/live",
                ),
                (
                    "object_storage_bucket",
                    "SPEECHNEXUS_OBJECT_STORAGE_BUCKET",
                    "realtime-unused",
                ),
            ):
                if field_key not in updated and env_key not in updated:
                    updated[field_key] = default_val
            return updated
        return values

    @field_validator("process_role", mode="before")
    @classmethod
    def normalize_speech_api_role_alias(cls, value: Any) -> Any:
        if isinstance(value, str) and value.strip() == "speech-api":
            return "api"
        return value

    @field_validator(
        "api_mux_database_url",
        "realtime_mux_database_url",
        "time_probe_database_url",
        "gateway_lane_catalog_file",
        "profile_writer_database_url",
        "model_catalog_reader_database_url",
        "artifact_reader_database_url",
        "resource_pool_reader_database_url",
        "binding_list_reader_database_url",
        "audit_reader_database_url",
        "model_instance_reader_database_url",
        "workspace_writer_database_url",
        "pronunciation_reader_database_url",
        "pronunciation_writer_database_url",
        "pronunciation_publisher_database_url",
        "binding_writer_database_url",
        "binding_defaults_writer_database_url",
        "binding_admin_reader_database_url",
        "binding_lifecycle_database_url",
        "quarantine_release_database_url",
        "job_writer_database_url",
        "job_admission_database_url",
        "job_dispatch_kinds",
        "voice_publisher_database_url",
        "execution_gateway_component_credential",
        "realtime_session_database_url",
        "realtime_deployment_id",
        "realtime_asr_recipe_file",
        "realtime_tts_recipe_file",
        "realtime_duplex_recipe_file",
        "realtime_gateway_base_url",
        "realtime_gateway_routes",
        "realtime_gateway_ca_file",
        "profile_publication_evidence_file",
        "transcription_recipe_file",
        "transcription_gateway_base_url",
        "transcription_input_bucket",
        "speech_recipe_file",
        "speech_settlement_database_url",
        "speech_default_language",
        "audio_inspection_runtime_root",
        "audio_inspection_bubblewrap",
        "audio_inspection_prlimit",
        "asset_inspection_url",
        "asset_inspection_token",
        mode="before",
    )
    @classmethod
    def empty_profile_writer_is_disabled(cls, value: Any) -> Any:
        raw = value.get_secret_value() if isinstance(value, SecretStr) else value
        return None if isinstance(raw, str) and not raw.strip() else value

    @field_validator("db_pool_mode", mode="before")
    @classmethod
    def empty_db_pool_mode_is_dedicated(cls, value: Any) -> Any:
        return "dedicated" if isinstance(value, str) and not value.strip() else value

    @field_validator("job_dispatch_kinds")
    @classmethod
    def validate_job_dispatch_kinds(cls, value: str | None) -> str | None:
        if value is not None:
            parse_dispatch_kinds(value)
        return value

    @field_validator("realtime_public_trusted_proxy_ips")
    @classmethod
    def validate_realtime_trusted_proxy_ips(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        addresses: list[str] = []
        try:
            for value in values:
                address = ip_address(value)
                if "%" in value or address.is_unspecified or address.is_multicast:
                    raise ValueError
                addresses.append(str(address))
        except ValueError:
            raise ValueError(
                "SPEECHNEXUS_REALTIME_PUBLIC_TRUSTED_PROXY_IPS requires exact proxy IP addresses"
            ) from None
        return tuple(dict.fromkeys(addresses))

    @field_validator("asset_inspection_url")
    @classmethod
    def inspection_url_carries_no_credentials(cls, value: AnyHttpUrl | None) -> AnyHttpUrl | None:
        """Keep the inspector bearer in its own secret field, never in the URL."""
        if value is not None and (value.username or value.password):
            raise ValueError(
                "SPEECHNEXUS_ASSET_INSPECTION_URL must not embed credentials; "
                "set SPEECHNEXUS_ASSET_INSPECTION_TOKEN"
            )
        return value

    @field_validator("asset_inspector", mode="before")
    @classmethod
    def empty_asset_inspector_is_text(cls, value: Any) -> Any:
        return "text" if isinstance(value, str) and not value.strip() else value

    @field_validator("speech_enabled", mode="before")
    @classmethod
    def speech_enabled_names_its_environment_key(cls, value: Any) -> Any:
        """Unset means "on"; only the literal ``false`` disables, and typos refuse.

        Fail-closed twice over: a deployment that never sets the switch still
        requires its private recipe at startup, so "TTS off" cannot happen by
        accident; and a misspelt value is a named startup refusal instead of
        being read as truthiness (which is what made an unset switch unsafe).
        """
        if isinstance(value, str):
            token = value.strip()
            if not token:
                return "true"
            if token not in ("true", "false"):
                raise ValueError(
                    f"SPEECHNEXUS_SPEECH_ENABLED must be 'true' or 'false'; got {value!r}"
                )
            return token
        return value

    @model_validator(mode="after")
    def prefixed_environment_names_a_setting(self) -> Self:
        # A `SPEECHNEXUS_*` name that matches no field is inert: the operator
        # believes the capability is configured and the start says nothing.
        # Refuse it here, before any other assembled-state complaint, so the
        # typo is named instead of being reported as a missing capability.
        refuse_unrecognised_prefixed_environment(
            Settings,
            f"the speech backend process (SPEECHNEXUS_PROCESS_ROLE={self.process_role})",
            planes=PLANES,
        )
        return self

    @model_validator(mode="after")
    def validate_multiplexed_pool_bounds(self) -> Self:
        # Portable data contract §7.1 / WS-1 §2.3: probe pool capacity must at
        # least cover the allowed concurrent write transactions.
        if self.time_probe_pool_max_size < self.write_mux_pool_max_size:
            raise ValueError(
                "SPEECHNEXUS_TIME_PROBE_POOL_MAX_SIZE must be >= "
                "SPEECHNEXUS_WRITE_MUX_POOL_MAX_SIZE "
                f"(got time_probe_pool_max_size={self.time_probe_pool_max_size} < "
                f"write_mux_pool_max_size={self.write_mux_pool_max_size})"
            )
        if self.db_pool_mode == "multiplexed":
            if self.process_role == "api":
                if self.api_mux_database_url is None:
                    raise ValueError(
                        "SPEECHNEXUS_API_MUX_DATABASE_URL is required when "
                        "SPEECHNEXUS_DB_POOL_MODE=multiplexed"
                    )
            elif self.process_role == "realtime-gateway":
                if self.realtime_mux_database_url is None:
                    raise ValueError(
                        "SPEECHNEXUS_REALTIME_MUX_DATABASE_URL is required when "
                        "SPEECHNEXUS_DB_POOL_MODE=multiplexed on realtime-gateway"
                    )
            else:
                raise ValueError(
                    "SPEECHNEXUS_DB_POOL_MODE=multiplexed on Settings requires "
                    "SPEECHNEXUS_PROCESS_ROLE=api or realtime-gateway"
                )
        return self

    @model_validator(mode="after")
    def plaintext_gateway_opt_in_is_an_origin(self) -> Self:
        # Validate the authorisation even when the API does not assemble a
        # consumer (no qualified voice, ASR-only): an opt-in that can never
        # match is a configuration defect, not a dormant setting.
        plaintext_origin_opt_in(self.execution_gateway_allow_plaintext_origin)
        plaintext_origin_opt_in(self.transcription_gateway_allow_plaintext_origin)
        return self

    @model_validator(mode="after")
    def asset_credentials_are_paired(self) -> Self:
        if (
            self.binding_writer_database_url is not None
            and self.binding_defaults_writer_database_url is not None
        ):
            raise ValueError("Configure one explicit binding writer mode")
        if (self.object_storage_access_key is None) != (self.object_storage_secret_key is None):
            raise ValueError("Configure both object-storage keys together")
        catalog = self.load_gateway_lane_catalog()
        gateway_url = (
            self.execution_gateway_base_url
            or self.realtime_gateway_base_url
            or self.transcription_gateway_base_url
        )
        if catalog is not None:
            if (
                catalog.requires_shared_component_credential
                and self.execution_gateway_component_credential is None
            ):
                raise ValueError("Configure both execution-gateway URL and credential together")
        elif (gateway_url is None) != (self.execution_gateway_component_credential is None):
            raise ValueError("Configure both execution-gateway URL and credential together")
        for host in self.asset_allowed_hosts:
            if not host or host != host.lower() or any(c in host for c in "*/@?# "):
                raise ValueError("Configure explicit lowercase asset hostnames")
            parsed = urlsplit("//" + (f"[{host}]" if ":" in host else host))
            if not parsed.hostname or parsed.port is not None or parsed.path:
                raise ValueError("Configure asset hostnames without a scheme or port")
        for origin in self.asset_allowed_origins:
            parsed = urlsplit(origin)
            if (
                parsed.scheme not in ("http", "https")
                or not parsed.hostname
                or parsed.username
                or parsed.password
                or parsed.path
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError("Configure explicit HTTP origins without a path or credentials")
        return self

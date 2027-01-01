"""Validated execution gateway settings."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal, get_args

from pydantic import Field, IPvAnyAddress, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from speechnexus_gateway.domain.target_credentials import parse_pinned_generation_overrides
from speechnexus_gateway.environment import (
    PLANES,
    refuse_unrecognised_prefixed_environment,
)


class Settings(BaseSettings):
    """Runtime settings loaded from SPEECHNEXUS_GATEWAY_* environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_prefix="SPEECHNEXUS_GATEWAY_",
        extra="ignore",
        frozen=True,
        hide_input_in_errors=True,
    )

    environment: Literal["development", "test", "staging", "production"] = "development"
    service_name: str = Field(
        default="speechnexus-execution-gateway",
        min_length=1,
        max_length=64,
    )
    node_id: str = Field(default="node-local-1", pattern=r"^[a-z0-9][a-z0-9._:-]{1,126}[a-z0-9]$")
    gateway_id: str = Field(default="gateway-1", pattern=r"^[a-z0-9][a-z0-9._:-]{1,126}[a-z0-9]$")
    host: str = "127.0.0.1"
    port: int = Field(default=8010, ge=1, le=65535)
    log_level: Literal["debug", "info", "warning", "error", "critical"] = "info"

    control_database_url: SecretStr
    control_query_database_url: SecretStr | None = Field(default=None, repr=False)
    readiness_timeout_seconds: float = Field(default=3.0, gt=0, le=30)
    component_token: SecretStr | None = Field(default=None, min_length=1)
    ingress_lock_directory: Path | None = None
    control_schema: str = Field(default="speech", pattern=r"^[a-z][a-z0-9_]{2,62}$")
    control_timeout_seconds: float = Field(default=3.0, gt=0, le=30)
    recovery_config_file: Path | None = Field(default=None, repr=False)
    recovery_node_component_token: SecretStr | None = Field(default=None, repr=False)
    instance_target_keys_file: Path | None = Field(default=None, repr=False)
    instance_target_key: SecretStr | None = Field(default=None, min_length=1, repr=False)
    pinned_generation_override: SecretStr | None = Field(default=None, min_length=1, repr=False)
    realtime_asr_endpoint_file: Path | None = Field(default=None, repr=False)
    realtime_asr_preview_endpoint_file: Path | None = Field(default=None, repr=False)
    realtime_tts_config_file: Path | None = Field(default=None, repr=False)
    realtime_trusted_proxy_ip: IPvAnyAddress | None = None
    file_asr_config_file: Path | None = Field(default=None, repr=False)
    file_asr_object_access_key: SecretStr | None = Field(default=None, min_length=1, repr=False)
    file_asr_object_secret_key: SecretStr | None = Field(default=None, min_length=1, repr=False)
    file_tts_config_file: Path | None = Field(default=None, repr=False)
    file_tts_object_access_key: SecretStr | None = Field(default=None, min_length=1, repr=False)
    file_tts_object_secret_key: SecretStr | None = Field(default=None, min_length=1, repr=False)
    file_voice_design_config_file: Path | None = Field(default=None, repr=False)
    file_voice_design_object_access_key: SecretStr | None = Field(
        default=None, min_length=1, repr=False
    )
    file_voice_design_object_secret_key: SecretStr | None = Field(
        default=None, min_length=1, repr=False
    )
    file_voice_clone_config_file: Path | None = Field(default=None, repr=False)
    file_voice_clone_object_access_key: SecretStr | None = Field(
        default=None, min_length=1, repr=False
    )
    file_voice_clone_object_secret_key: SecretStr | None = Field(
        default=None, min_length=1, repr=False
    )

    @model_validator(mode="before")
    @classmethod
    def blank_optional_values_are_unconfigured(cls, values: Any) -> Any:
        """Treat a blank env value as "not configured".

        A hand-written env file or platform env list spells an unset optional key
        as ``KEY=``. Before this, pydantic turned that into ``''``/``SecretStr('')``
        and the pair validators reported a configuration the operator never made
        (#660 review FP-2). Required fields are left alone so a blank DSN still
        fails as an empty value.
        """
        if not isinstance(values, dict):
            return values
        normalized = dict(values)
        for name, field in cls.model_fields.items():
            if type(None) not in get_args(field.annotation):
                continue
            value = normalized.get(name)
            if isinstance(value, str) and not value.strip():
                normalized[name] = None
        return normalized

    @model_validator(mode="after")
    def prefixed_environment_names_a_setting(self) -> Settings:
        # A `SPEECHNEXUS_GATEWAY_*` name that matches no field is inert, so the
        # operator cannot tell a configured gateway from a misspelled one.
        refuse_unrecognised_prefixed_environment(
            Settings, "the execution gateway service", planes=PLANES
        )
        return self

    @model_validator(mode="after")
    def validate_control_configuration(self) -> Settings:
        if (self.component_token is None) != (self.ingress_lock_directory is None):
            raise ValueError(
                "execution control requires both a component token and a lock directory"
            )
        if self.control_query_database_url is not None and self.component_token is None:
            # Without execution control this DSN is never opened: the read-only
            # query pool belongs to the control lifespan. Accepting it alone would
            # leave an operator believing a reader identity is in use (#660).
            raise ValueError(
                "SPEECHNEXUS_GATEWAY_CONTROL_QUERY_DATABASE_URL is configured but "
                "SPEECHNEXUS_GATEWAY_COMPONENT_TOKEN is blank; the read-only query pool "
                "belongs to execution control, so configure the component token and ingress "
                "lock directory or unset the query DSN"
            )
        if self.ingress_lock_directory is not None:
            if not self.ingress_lock_directory.is_absolute():
                raise ValueError("ingress lock directory must be an absolute host-mounted path")
            if not {"node_id", "gateway_id"} <= self.model_fields_set:
                raise ValueError("execution control requires explicit node and gateway identities")
        if any(
            item is not None
            for item in (
                self.instance_target_keys_file,
                self.instance_target_key,
                self.pinned_generation_override,
            )
        ):
            if not self.execution_control_enabled:
                raise ValueError(
                    "target subkeys and pinned generation overrides require execution control"
                )
            if self.instance_target_keys_file is not None and self.instance_target_key is not None:
                raise ValueError(
                    "configure either SPEECHNEXUS_GATEWAY_INSTANCE_TARGET_KEYS_FILE or "
                    "SPEECHNEXUS_GATEWAY_INSTANCE_TARGET_KEY, not both"
                )
            if (
                self.instance_target_keys_file is not None
                and not self.instance_target_keys_file.is_absolute()
            ):
                raise ValueError(
                    "SPEECHNEXUS_GATEWAY_INSTANCE_TARGET_KEYS_FILE must be an absolute path"
                )
            if (
                self.instance_target_key is not None
                and re.fullmatch(r"[0-9a-f]{64}", self.instance_target_key.get_secret_value())
                is None
            ):
                raise ValueError(
                    "SPEECHNEXUS_GATEWAY_INSTANCE_TARGET_KEY must be a 32-byte lowercase hex key"
                )
            if self.pinned_generation_override is not None:
                parse_pinned_generation_overrides(
                    self.pinned_generation_override.get_secret_value()
                )
        if (self.recovery_config_file is None) != (self.recovery_node_component_token is None):
            raise ValueError("recovery requires both a configuration file and a node credential")
        if self.recovery_config_file is not None:
            if not self.execution_control_enabled or not self.recovery_config_file.is_absolute():
                raise ValueError(
                    "recovery requires execution control and an absolute configuration"
                )
            if self.recovery_node_component_token == self.component_token:
                raise ValueError("recovery requires an independent node credential")
        if any(
            path is not None and (not self.execution_control_enabled or not path.is_absolute())
            for path in (self.realtime_asr_endpoint_file, self.realtime_asr_preview_endpoint_file)
        ):
            raise ValueError("realtime ASR requires owned control and an absolute endpoint file")
        if self.realtime_tts_config_file is not None and (
            not self.execution_control_enabled or not self.realtime_tts_config_file.is_absolute()
        ):
            raise ValueError("realtime TTS requires owned control and an absolute configuration")
        if self.realtime_trusted_proxy_ip is not None and not self.execution_control_enabled:
            raise ValueError(
                "SPEECHNEXUS_GATEWAY_REALTIME_TRUSTED_PROXY_IP requires execution control"
            )
        file_asr = (
            self.file_asr_config_file,
            self.file_asr_object_access_key,
            self.file_asr_object_secret_key,
        )
        if any(value is not None for value in file_asr):
            if not all(value is not None for value in file_asr):
                raise ValueError("file ASR requires a configuration and both object credentials")
            if (
                not self.execution_control_enabled
                or self.file_asr_config_file is None
                or not self.file_asr_config_file.is_absolute()
            ):
                raise ValueError("file ASR requires owned control and an absolute configuration")
        file_tts = (
            self.file_tts_config_file,
            self.file_tts_object_access_key,
            self.file_tts_object_secret_key,
        )
        if any(value is not None for value in file_tts):
            if not all(value is not None for value in file_tts):
                raise ValueError("file TTS requires a configuration and both object credentials")
            if (
                not self.execution_control_enabled
                or self.file_tts_config_file is None
                or not self.file_tts_config_file.is_absolute()
            ):
                raise ValueError("file TTS requires owned control and an absolute configuration")
        voice_design = (
            self.file_voice_design_config_file,
            self.file_voice_design_object_access_key,
            self.file_voice_design_object_secret_key,
        )
        if any(value is not None for value in voice_design):
            if not all(value is not None for value in voice_design):
                raise ValueError(
                    "file VoiceDesign requires a configuration and both object credentials"
                )
            if (
                not self.execution_control_enabled
                or self.file_voice_design_config_file is None
                or not self.file_voice_design_config_file.is_absolute()
            ):
                raise ValueError(
                    "file VoiceDesign requires owned control and an absolute configuration"
                )
        voice_clone = (
            self.file_voice_clone_config_file,
            self.file_voice_clone_object_access_key,
            self.file_voice_clone_object_secret_key,
        )
        if any(value is not None for value in voice_clone):
            if not all(value is not None for value in voice_clone):
                raise ValueError(
                    "file voice clone requires a configuration and both object credentials"
                )
            if (
                not self.execution_control_enabled
                or self.file_voice_clone_config_file is None
                or not self.file_voice_clone_config_file.is_absolute()
            ):
                raise ValueError(
                    "file voice clone requires owned control and an absolute configuration"
                )
        variants = (
            self.file_tts_config_file,
            self.file_voice_design_config_file,
            self.file_voice_clone_config_file,
        )
        if sum(value is not None for value in variants) > 1:
            raise ValueError("one gateway cannot serve more than one resident TTS variant")
        return self

    @property
    def execution_control_enabled(self) -> bool:
        return self.component_token is not None

    @property
    def realtime_asr_enabled(self) -> bool:
        return (
            self.realtime_asr_endpoint_file is not None
            or self.realtime_asr_preview_endpoint_file is not None
        )

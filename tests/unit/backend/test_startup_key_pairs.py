"""Every configured key must either take effect, name its prerequisite, or warn.

This module is the executable half of the configuration-prerequisite scan
(``tests/ci/configuration_prerequisites.py`` and
``docs/operations/configuration-prerequisites.md``). Issue #660: a key that is
accepted at startup but never used is worse than an absent one -- the operator
cannot tell a typo, a missing companion key or an intentionally disabled
capability apart from the documented "not configured" 503.

The refusals asserted here are construction-time only; no PostgreSQL connection is
opened unless a test says so (the cross-database cases live in
``tests/integration/test_job_database_pair_pg.py`` because they need two real
databases).
"""

from __future__ import annotations

import json
import logging
import ssl
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from pydantic import AnyHttpUrl, SecretStr, ValidationError

from speechnexus_backend.composition import app as backend_app
from speechnexus_backend.composition.app import create_app
from speechnexus_backend.composition.speech_runtime import build_speech
from speechnexus_backend.composition.transcription_runtime import build_transcription
from speechnexus_backend.runtimes.settings import Settings
from speechnexus_backend.speech.infrastructure.gateway_execution_client import (
    GatewayExecutionClient,
)
from speechnexus_backend.speech.infrastructure.gateway_realtime_stream import (
    GatewayRealtimeStreamClient,
)
from tests.unit.backend.test_health import _settings

JOB_WRITER = "SPEECHNEXUS_JOB_WRITER_DATABASE_URL"
JOB_ADMISSION = "SPEECHNEXUS_JOB_ADMISSION_DATABASE_URL"
VOICE_PUBLISHER = "SPEECHNEXUS_VOICE_PUBLISHER_DATABASE_URL"
DSN = "postgresql://identity@127.0.0.1:1/speechnexus"


def _field(variable: str) -> str:
    return variable.removeprefix("SPEECHNEXUS_").lower()


def _base(**changes: Any) -> Settings:
    """Settings that compose a whole API process without any optional identity.

    Object-storage credentials are supplied because the asset runtime is the base
    of several capability chains; no pool is opened by the constructors.
    """
    return Settings(
        **_settings().model_dump()
        | {
            "object_storage_access_key": SecretStr("test-key"),
            "object_storage_secret_key": SecretStr("test-secret"),
        }
        | changes
    )


@pytest.mark.parametrize("companion", [JOB_ADMISSION, VOICE_PUBLISHER])
def test_a_job_companion_dsn_without_the_writer_names_both_keys(companion: str) -> None:
    """The publisher/admission pools are created by the Job writer runtime (#660).

    Configuring either DSN alone used to start clean and keep the capability at
    its documented 503, indistinguishable from an intentional absence.
    """
    settings = _base(**{_field(companion): SecretStr(DSN)})

    with pytest.raises(ValueError) as caught:
        create_app(settings=settings)

    message = str(caught.value)
    assert companion in message
    assert JOB_WRITER in message
    assert "unset" in message and "set SPEECHNEXUS_JOB_WRITER_DATABASE_URL" in message


def test_a_job_companion_dsn_is_accepted_when_the_writer_is_configured() -> None:
    """The refusal is about the missing writer, not about the companion DSN."""
    settings = _base(
        **{
            _field(JOB_WRITER): SecretStr(DSN),
            _field(JOB_ADMISSION): SecretStr(DSN),
            _field(VOICE_PUBLISHER): SecretStr(DSN),
        }
    )

    app = create_app(settings=settings)

    runtime = app.state.job_runtime
    assert runtime is not None
    assert runtime._settings.job_admission_database_url is not None
    assert runtime._settings.voice_publisher_database_url is not None


# Identity DSNs each runtime refuses outside the API role. Derived from the settings
# model instead of the scan table so a newly added identity field is exercised here
# until it is classified: a key is exempt only when something other than the API
# composition root consumes it.
NON_IDENTITY_DSNS = frozenset(
    {
        # Composed for any role once object-storage credentials exist.
        "artifact_reader_database_url",
        # Companions of the Job writer: the missing-writer refusal owns them.
        "job_admission_database_url",
        "voice_publisher_database_url",
        # Worker-only settlement identity.
        "speech_settlement_database_url",
    }
)
IDENTITY_DSNS = tuple(
    "SPEECHNEXUS_" + name.upper()
    for name in Settings.model_fields
    if name.endswith("_database_url") and name not in NON_IDENTITY_DSNS
)


@pytest.mark.parametrize("variable", IDENTITY_DSNS)
def test_a_non_api_role_refuses_every_identity_dsn(variable: str) -> None:
    """An identity DSN is only composed for the API role; other roles refuse.

    The message names the identity rather than the variable -- that is the
    pre-existing subject style and this card does not rewrite it.
    """
    settings = _base(
        process_role="scheduler",
        **{_field(variable): SecretStr(DSN)},
    )

    with pytest.raises(ValueError, match="Configure an explicit API"):
        create_app(settings=settings)


def test_enabled_realtime_asr_refuses_an_incomplete_deployment() -> None:
    settings = _base(realtime_asr_enabled="true")
    with pytest.raises(ValueError, match="SPEECHNEXUS_REALTIME_SESSION_DATABASE_URL"):
        create_app(settings=settings)

    settings = _base(realtime_asr_enabled="true", realtime_session_database_url=SecretStr(DSN))
    with pytest.raises(ValueError, match="SPEECHNEXUS_REALTIME_DEPLOYMENT_ID"):
        create_app(settings=settings)

    settings = _base(
        realtime_asr_enabled="true",
        realtime_session_database_url=SecretStr(DSN),
        realtime_deployment_id="test-deployment",
    )
    with pytest.raises(ValueError, match="SPEECHNEXUS_REALTIME_ASR_RECIPE_FILE"):
        create_app(settings=settings)


@pytest.mark.parametrize(
    ("role", "enabled", "binding"),
    [
        ("api", "false", {"id": "fixture-binding", "revision": "1"}),
        ("scheduler", "false", {"id": "fixture-binding", "revision": "1"}),
        ("api", "true", {"id": "fixture-binding"}),
    ],
)
def test_realtime_sdk_defaults_require_the_asr_api_and_fixed_references(
    role: str, enabled: str, binding: dict[str, str]
) -> None:
    settings = _base(
        process_role=role,
        realtime_asr_enabled=enabled,
        realtime_asr_sdk_defaults={
            "model": "fixture-asr",
            "profile": {"id": "fixture-profile", "revision": "1"},
            "binding": binding,
        },
    )
    with pytest.raises(ValueError, match="SPEECHNEXUS_REALTIME_ASR_SDK_DEFAULTS"):
        create_app(settings=settings)


@pytest.mark.parametrize(
    ("shared_url", "override"),
    [
        ("https://gateway.example:8010", None),
        ("http://127.0.0.1:8010", "https://realtime-gateway.example:8443"),
        (None, "https://realtime-gateway.example:8443"),
    ],
)
def test_api_assembles_both_realtime_gateway_transports_with_one_tls_origin(
    shared_url: str | None, override: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    if override:
        monkeypatch.setenv("SPEECHNEXUS_REALTIME_GATEWAY_BASE_URL", override)
    else:
        monkeypatch.delenv("SPEECHNEXUS_REALTIME_GATEWAY_BASE_URL", raising=False)
    settings = Settings(
        _env_file=None,
        **_required_fields(),
        realtime_asr_enabled="true",
        execution_gateway_base_url=AnyHttpUrl(shared_url) if shared_url else None,
        execution_gateway_component_credential=SecretStr("synthetic-component"),
    )
    runtime = Mock(
        gateway_targets=(("gateway-test", "node-test"),),
        deployment_id="deployment-test",
    )
    monkeypatch.setattr(backend_app, "RealtimeSessionRuntime", Mock(return_value=runtime))
    http_factory = Mock(wraps=GatewayExecutionClient.from_settings)
    stream_factory = Mock(wraps=GatewayRealtimeStreamClient.from_settings)
    monkeypatch.setattr(GatewayExecutionClient, "from_settings", http_factory)
    monkeypatch.setattr(GatewayRealtimeStreamClient, "from_settings", stream_factory)

    with TestClient(create_app(settings=settings)) as client:
        assert client.get("/healthz").status_code == 200

    http_factory.assert_called_once()
    stream_factory.assert_called_once()
    http_settings = http_factory.call_args.args[0]
    assert str(http_settings.execution_gateway_base_url) == f"{override or shared_url}/"
    assert stream_factory.call_args.args[0] is http_settings
    tls = http_factory.call_args.kwargs["ssl_context"]
    assert tls is stream_factory.call_args.kwargs["ssl_context"]
    assert tls.check_hostname and tls.verify_mode == ssl.CERT_REQUIRED
    assert settings.execution_gateway_base_url == (AnyHttpUrl(shared_url) if shared_url else None)


@pytest.mark.parametrize(
    ("override", "invalid_ca", "error_key"),
    [
        ("http://127.0.0.1:8010", False, "SPEECHNEXUS_REALTIME_GATEWAY_BASE_URL"),
        ("https://realtime.example/private", False, "SPEECHNEXUS_REALTIME_GATEWAY_BASE_URL"),
        ("https://realtime-gateway.example", True, "SPEECHNEXUS_REALTIME_GATEWAY_CA_FILE"),
    ],
)
def test_api_refuses_unsafe_realtime_gateway_configuration_even_with_a_valid_shared_origin(
    override: str,
    invalid_ca: bool,
    error_key: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    settings = _base(
        realtime_asr_enabled="true",
        execution_gateway_base_url="https://gateway.example:8010",
        execution_gateway_component_credential=SecretStr("synthetic-component"),
        realtime_gateway_base_url=override,
        realtime_gateway_ca_file=(tmp_path / "missing-ca.pem") if invalid_ca else None,
    )
    runtime = Mock(gateway_targets=(("gateway-test", "node-test"),))
    monkeypatch.setattr(backend_app, "RealtimeSessionRuntime", Mock(return_value=runtime))

    with pytest.raises(ValueError, match=error_key):
        create_app(settings=settings)
    runtime.open.assert_not_called()


@pytest.mark.parametrize(
    ("second", "override", "enabled", "message"),
    [
        (None, None, "true", "missing approved Gateway placements: gateway-b@node-b"),
        ({"host_node_id": "node-a"}, None, "true", "gateway-b@node-b"),
        ({"origin": "http://gateway-b.example"}, None, "true", "unique HTTPS origins"),
        ({"origin": "https://GATEWAY-A.example:443/"}, None, "true", "unique HTTPS origins"),
        ({}, "https://legacy.example", "true", "SPEECHNEXUS_REALTIME_GATEWAY_BASE_URL"),
        ({}, None, "false", "requires realtime sessions enabled"),
    ],
)
def test_realtime_gateway_directory_requires_the_approved_placements(
    second: dict[str, str] | None,
    override: str | None,
    enabled: str,
    message: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    routes = [
        {
            "gateway_id": "gateway-a",
            "host_node_id": "node-a",
            "origin": "https://gateway-a.example",
            "credential": "synthetic-component-a",
        }
    ]
    if second is not None:
        routes.append(
            {
                "gateway_id": "gateway-b",
                "host_node_id": "node-b",
                "origin": "https://gateway-b.example",
                "credential": "synthetic-component-b",
            }
            | second
        )
    runtime = Mock(gateway_targets=(("gateway-a", "node-a"), ("gateway-b", "node-b")))
    monkeypatch.setattr(backend_app, "RealtimeSessionRuntime", Mock(return_value=runtime))
    settings = _base(
        realtime_asr_enabled=enabled,
        realtime_gateway_routes=SecretStr(json.dumps(routes)),
        realtime_gateway_base_url=override,
        execution_gateway_component_credential=SecretStr("synthetic-legacy") if override else None,
    )

    pattern = f"SPEECHNEXUS_REALTIME_GATEWAY_ROUTES.*{message}"
    with pytest.raises(ValueError, match=pattern) as error:
        create_app(settings=settings)

    assert "synthetic-component-" not in str(error.value)
    runtime.open.assert_not_called()


def test_the_profile_writer_and_evidence_document_name_each_other() -> None:
    """Either half alone stops startup and names the other key."""
    evidence = "tests/unit/backend/test_startup_key_pairs.py"

    with pytest.raises(ValueError) as without_writer:
        create_app(settings=_base(profile_publication_evidence_file=evidence))
    assert "SPEECHNEXUS_PROFILE_PUBLICATION_EVIDENCE_FILE" in str(without_writer.value)
    assert "SPEECHNEXUS_PROFILE_WRITER_DATABASE_URL" in str(without_writer.value)

    with pytest.raises(ValueError) as without_evidence:
        create_app(
            settings=_base(profile_writer_database_url=SecretStr(DSN)),
        )
    evidence_message = str(without_evidence.value)
    assert "SPEECHNEXUS_PROFILE_PUBLICATION_EVIDENCE_FILE" in evidence_message
    assert "SPEECHNEXUS_PROFILE_WRITER_DATABASE_URL" in evidence_message


@pytest.mark.parametrize("missing", ["secret", "access"])
def test_a_partial_object_storage_pair_is_refused(missing: str) -> None:
    """A lone object-storage key is a configuration error, not a disabled store."""
    pair = {
        "object_storage_access_key": SecretStr("test-key"),
        "object_storage_secret_key": SecretStr("test-secret"),
    }
    pair.pop(f"object_storage_{missing}_key")

    with pytest.raises(ValueError, match="object-storage"):
        Settings(**_settings().model_dump() | pair)


@pytest.mark.parametrize("missing", ["component_credential", "base_url"])
def test_a_partial_execution_gateway_pair_is_refused(missing: str) -> None:
    """URL and component credential are one configuration, never one of two."""
    pair: dict[str, Any] = {
        "execution_gateway_base_url": AnyHttpUrl("http://127.0.0.1:8010"),
        "execution_gateway_component_credential": SecretStr("component-credential-0001"),
    }
    pair.pop(f"execution_gateway_{missing}")

    with pytest.raises(ValueError, match="execution-gateway"):
        Settings(**_settings().model_dump() | pair)


def test_both_binding_writer_modes_are_refused() -> None:
    """Two explicit binding writer modes cannot be resolved by preference."""
    with pytest.raises(ValueError, match="one explicit binding writer mode"):
        Settings(
            **_settings().model_dump()
            | {
                "binding_writer_database_url": SecretStr(DSN),
                "binding_defaults_writer_database_url": SecretStr(DSN),
            }
        )


def _required_fields() -> dict[str, Any]:
    """A complete required-field set, so assertions fail on the key under test."""
    return {
        "service_name": "speechnexus-api-test",
        "database_url": SecretStr("postgresql://unused@127.0.0.1/unused"),
        "object_storage_endpoint": AnyHttpUrl("http://127.0.0.1:9000"),
        "object_storage_healthcheck_url": AnyHttpUrl("http://127.0.0.1:9000/health"),
        "object_storage_bucket": "test",
    }


def _bare(**changes: Any) -> Settings:
    """Settings without object-storage credentials, for the full-set warnings."""
    return Settings(**_settings().model_dump() | changes)


def test_partial_transcription_configuration_warns_with_every_missing_key(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A partial synchronous-transcription configuration is reported, not silent."""
    caplog.set_level(
        logging.WARNING, logger="speechnexus_backend.composition.transcription_runtime"
    )

    assert build_transcription(_bare(transcription_input_bucket="speechnexus-inputs")) is None

    message = caplog.records[-1].getMessage()
    for variable in (
        "SPEECHNEXUS_TRANSCRIPTION_RECIPE_FILE",
        "SPEECHNEXUS_EXECUTION_GATEWAY_BASE_URL",
        "SPEECHNEXUS_EXECUTION_GATEWAY_COMPONENT_CREDENTIAL",
        "SPEECHNEXUS_OBJECT_STORAGE_ACCESS_KEY",
        "SPEECHNEXUS_OBJECT_STORAGE_SECRET_KEY",
    ):
        assert variable in message


def test_partial_speech_configuration_warns_with_every_missing_key(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A partial synchronous-TTS configuration is reported, not silent."""
    caplog.set_level(logging.WARNING, logger="speechnexus_backend.composition.speech_runtime")

    assert build_speech(_bare(speech_default_language="zh")) is None

    message = caplog.records[-1].getMessage()
    for variable in (
        "SPEECHNEXUS_SPEECH_RECIPE_FILE",
        "SPEECHNEXUS_SPEECH_SETTLEMENT_DATABASE_URL",
        "SPEECHNEXUS_EXECUTION_GATEWAY_BASE_URL",
        "SPEECHNEXUS_EXECUTION_GATEWAY_COMPONENT_CREDENTIAL",
        "SPEECHNEXUS_OBJECT_STORAGE_ACCESS_KEY",
        "SPEECHNEXUS_OBJECT_STORAGE_SECRET_KEY",
    ):
        assert variable in message


def test_speech_enabled_is_unset_on_and_only_the_literal_false_disables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ASR-only switch is fail-closed: unset or blank means enabled."""
    monkeypatch.delenv("SPEECHNEXUS_SPEECH_ENABLED", raising=False)
    assert Settings(**_required_fields()).speech_enabled == "true"
    for value in ("", " ", "true"):
        monkeypatch.setenv("SPEECHNEXUS_SPEECH_ENABLED", value)
        assert Settings(**_required_fields()).speech_enabled == "true", value
    monkeypatch.setenv("SPEECHNEXUS_SPEECH_ENABLED", "false")
    assert Settings(**_required_fields()).speech_enabled == "false"


@pytest.mark.parametrize("value", ["ture", "FALSE", "1", "off", "yes"])
def test_a_misspelt_speech_enabled_refuses_startup_and_names_the_key(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """A typo must never be read as "off": it stops the process and names the key."""
    monkeypatch.setenv("SPEECHNEXUS_SPEECH_ENABLED", value)
    with pytest.raises(ValidationError) as raised:
        Settings(**_required_fields())
    message = str(raised.value)
    assert "SPEECHNEXUS_SPEECH_ENABLED" in message
    assert "'true' or 'false'" in message


def test_speech_disabled_turns_only_synchronous_tts_off(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`false` is a deliberate disable: TTS off, the rest of the app still starts."""
    caplog.set_level(logging.INFO, logger="speechnexus_backend.composition.speech_runtime")
    settings = Settings(**(_required_fields() | {"speech_enabled": "false"}))

    assert build_speech(settings) is None

    assert [record.getMessage() for record in caplog.records if record.levelno == logging.INFO] == [
        "Synchronous speech disabled by SPEECHNEXUS_SPEECH_ENABLED=false"
    ]
    # The deliberate disable must not disturb the rest of the composition.
    assert create_app(settings=settings) is not None

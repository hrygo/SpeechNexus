"""Issue, execute, observe, or approve an authorized private PCM probe."""

import argparse
import asyncio
import json
import logging
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from copy import copy
from dataclasses import asdict
from pathlib import Path
from typing import Any

from pydantic import Field, SecretStr, create_model, field_validator
from pydantic_settings import BaseSettings

from speechnexus_backend.lease_reconciler import RealtimeCleanupSettings
from speechnexus_backend.managed_realtime_pcm_approval import (
    ManagedRealtimePcmApprovalError,
    approve_managed_realtime_pcm,
)
from speechnexus_backend.qualification_probe_authorizer import (
    ProbeAuthorizationError,
    issue_probe_authorization,
    realtime_probe_gateway_settings,
)
from speechnexus_backend.realtime_cleanup_privileges import (
    verify_realtime_cleanup_role,
    verify_realtime_qualification_observer_role,
    verify_realtime_qualification_probe_role,
)
from speechnexus_backend.realtime_pcm_observation import (
    RealtimePcmObservationUnknownError,
    observe_probe,
    query_probe_observation,
)
from speechnexus_backend.realtime_qualification_probe import (
    RealtimeQualificationProbe,
    RealtimeQualificationProbeError,
    query_probe,
    run_probe,
)
from speechnexus_backend.run_builtin_voice_qualification import QualificationSettings
from speechnexus_backend.settings import Settings
from speechnexus_backend.speech.application.realtime_session_cleanup import RealtimeSessionCleanup
from speechnexus_backend.speech.domain.realtime_sessions import SessionRejectedError
from speechnexus_backend.speech.infrastructure.gateway_execution_client import (
    GatewayExecutionClient,
)
from speechnexus_backend.speech.infrastructure.gateway_realtime_abort import (
    GatewayRealtimeAbortClient,
)
from speechnexus_backend.speech.infrastructure.gateway_realtime_stream import (
    GatewayRealtimeStreamClient,
)
from speechnexus_backend.speech.infrastructure.leases_postgres import PostgresLeaseTransactions
from speechnexus_backend.speech.infrastructure.postgres_pool import (
    SpeechPool,
    require_non_owner_runtime_role,
    speech_pool,
)
from speechnexus_backend.speech.infrastructure.publications_postgres import PostgresPublications
from speechnexus_backend.speech.infrastructure.realtime_admission_recipe import (
    ApprovedRealtimeRecipe,
)
from speechnexus_backend.speech.infrastructure.realtime_recipe_file import load_realtime_tts_recipe
from speechnexus_backend.speech.infrastructure.realtime_sessions_postgres import (
    PostgresRealtimeSessions,
)
from speechnexus_backend.speech.infrastructure.transcription_recipe import (
    nonfinite,
    private_file,
    unique_pairs,
)

_MAX_BYTES = 1_048_576


class _WriterSettings(QualificationSettings):
    database_url: SecretStr = Field(
        validation_alias="SPEECHNEXUS_QUALIFICATION_WRITER_DATABASE_URL", min_length=1
    )


class _AdmissionSettings(QualificationSettings):
    database_url: SecretStr = Field(
        validation_alias="SPEECHNEXUS_REALTIME_QUALIFICATION_ADMISSION_DATABASE_URL", min_length=1
    )


class _ObserverSettings(QualificationSettings):
    database_url: SecretStr = Field(
        validation_alias="SPEECHNEXUS_REALTIME_QUALIFICATION_OBSERVER_DATABASE_URL", min_length=1
    )


class _GatewayEnvironment(BaseSettings):
    model_config = Settings.model_config


def _gateway_settings() -> Settings:
    """Read only the configuration consumed by the operator's Gateway clients."""
    optional = (
        "execution_gateway_component_credential",
        "realtime_gateway_base_url",
        "realtime_gateway_routes",
        "realtime_gateway_ca_file",
    )
    names = (
        "execution_gateway_base_url",
        "execution_gateway_timeout_seconds",
        "execution_gateway_max_retries",
        "execution_gateway_backoff_seconds",
        "execution_gateway_max_response_bytes",
        *optional,
    )
    fields: dict[str, Any] = {
        name: (field.annotation, copy(field))
        for name, field in Settings.model_fields.items()
        if name in names
    }
    environment = create_model(
        "RealtimeProbeGatewaySettings",
        __base__=_GatewayEnvironment,
        __validators__={
            "normalize_unset": field_validator(*optional, mode="before")(
                Settings.empty_profile_writer_is_disabled
            )
        },
        **fields,
    )
    return Settings.model_construct(**environment().model_dump())


def _absolute(path: Path | None) -> Path:
    if path is None or not path.is_absolute():
        raise ValueError("Use an absolute private input path")
    return path


def _read_private(path: Path | None) -> bytes:
    return private_file(_absolute(path), _MAX_BYTES)


def _read_authorization(path: Path | None, *, schema: str) -> dict[str, Any]:
    document = json.loads(
        _read_private(path), object_pairs_hook=unique_pairs, parse_constant=nonfinite
    )
    if not isinstance(document, dict) or document.get("schema") != schema:
        raise ValueError("Private authorization must match the requested schema")
    return document


@contextmanager
def _role_pool(database_url: SecretStr, *, schema: str, name: str) -> Iterator[SpeechPool]:
    pool = speech_pool(database_url.get_secret_value(), schema=schema, max_size=1, name=name)
    try:
        pool.open()
        with pool.connection(timeout=3) as connection:
            connection.execute("SET LOCAL statement_timeout='3s'")
            require_non_owner_runtime_role(connection, schema)
        yield pool
    finally:
        pool.close()


def _issue(
    options: argparse.Namespace,
    *,
    settings: Settings,
    authorization: dict[str, Any],
    recipe: ApprovedRealtimeRecipe,
) -> dict[str, str]:
    writer = _WriterSettings()
    template = _read_private(options.template_file)
    inventory = _read_private(options.controller_inventory_file)
    pin_path = _absolute(options.pin_file)
    model_root = _absolute(options.model_root)
    pin = _read_private(pin_path)
    manifest = _read_private(options.manifest_file)
    report = _read_private(options.report_file)
    scenario = _read_private(options.scenario_file)
    with _role_pool(
        writer.database_url, schema=options.schema, name="qualify-realtime-writer"
    ) as pool:
        outcome = issue_probe_authorization(
            PostgresPublications(pool, timeout_seconds=writer.timeout_seconds),
            settings=settings,
            intent=authorization,
            template_document=template,
            controller_inventory=inventory,
            pin_path=pin_path,
            model_root=model_root,
            artifact_pin=pin,
            manifest=manifest,
            report=report,
            scenario_evidence=scenario,
            realtime_recipe=recipe,
        )
    return {"outcome": outcome, "authorization_id": authorization["authorization_id"]}


def _execute(
    schema: str,
    *,
    settings: Settings,
    authorization: dict[str, Any],
    probe: RealtimeQualificationProbe,
    writer_pool: SpeechPool | None = None,
) -> dict[str, Any]:
    admission = _AdmissionSettings()
    cleanup_settings = RealtimeCleanupSettings()
    gateway_id, host_node_id = authorization["gateway_id"], authorization["host_node_id"]
    endpoint, tls = realtime_probe_gateway_settings(
        settings, gateway_id=gateway_id, host_node_id=host_node_id
    )

    def open_gateway() -> GatewayExecutionClient:
        return GatewayExecutionClient.from_settings(endpoint, ssl_context=tls)

    with (
        _role_pool(
            admission.database_url, schema=schema, name="qualify-realtime-admission"
        ) as pool,
        _role_pool(
            cleanup_settings.database_url, schema=schema, name="qualify-realtime-cleanup"
        ) as cleanup_pool,
    ):
        verify_realtime_qualification_probe_role(pool, schema)
        verify_realtime_cleanup_role(cleanup_pool, schema)
        store = probe.session_store(pool)
        abort = GatewayRealtimeAbortClient(
            open_gateway, gateway_id=gateway_id, host_node_id=host_node_id, realtime_only=True
        )
        cleanup = RealtimeSessionCleanup(
            PostgresRealtimeSessions(cleanup_pool),
            PostgresLeaseTransactions(cleanup_pool),
            deployment_id=probe.deployment_id,
            abort_gateways=(abort,),
        )

        async def execute() -> dict[str, Any]:
            async with open_gateway() as gateway:
                client = GatewayRealtimeStreamClient.from_settings(
                    endpoint,
                    gateway=gateway,
                    ssl_context=tls,
                    gateway_id=gateway_id,
                    host_node_id=host_node_id,
                )
                if writer_pool is None:
                    evidence = await run_probe(probe, store, client, cleanup)
                else:
                    evidence = await observe_probe(probe, store, client, cleanup, writer_pool)
                return asdict(evidence)

        return asyncio.run(execute())


def _observe(
    schema: str, *, authorization: dict[str, Any], recipe: ApprovedRealtimeRecipe
) -> dict[str, Any]:
    probe = RealtimeQualificationProbe(authorization, recipe)
    with _role_pool(
        _ObserverSettings().database_url, schema=schema, name="qualify-realtime-observer"
    ) as writer_pool:
        verify_realtime_qualification_observer_role(writer_pool, schema)
        original = query_probe_observation(probe, writer_pool, verify_writer=True)
        if original is not None:
            return asdict(original)
        return _execute(
            schema,
            settings=_gateway_settings(),
            authorization=authorization,
            probe=probe,
            writer_pool=writer_pool,
        )


def _status(
    schema: str, *, authorization: dict[str, Any], recipe: ApprovedRealtimeRecipe
) -> dict[str, Any]:
    probe = RealtimeQualificationProbe(authorization, recipe)
    with _role_pool(
        _AdmissionSettings().database_url, schema=schema, name="qualify-realtime-status"
    ) as pool:
        verify_realtime_qualification_probe_role(pool, schema)
        return query_probe(probe, probe.session_store(pool))


def _approve(
    options: argparse.Namespace,
    *,
    full_authorization: dict[str, Any],
    recipe: ApprovedRealtimeRecipe,
) -> dict[str, str]:
    if options.approval_id is None:
        raise ValueError("--approve requires --approval-id")
    cancel = _read_authorization(options.cancel_authorization_file, schema=options.schema)
    artifact_pin = _read_private(options.pin_file)
    manifest = _read_private(options.manifest_file)
    report = _read_private(options.report_file)
    scenario_evidence = _read_private(options.scenario_file)
    writer = _WriterSettings()
    with _role_pool(
        writer.database_url, schema=options.schema, name="qualify-realtime-approval"
    ) as pool:
        outcome = approve_managed_realtime_pcm(
            PostgresPublications(pool, timeout_seconds=writer.timeout_seconds),
            approval_id=options.approval_id,
            full_authorization=full_authorization,
            cancel_authorization=cancel,
            recipe=recipe,
            artifact_pin=artifact_pin,
            manifest=manifest,
            report=report,
            scenario_evidence=scenario_evidence,
        )
    return {"outcome": outcome, "approval_id": options.approval_id}


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schema", required=True)
    parser.add_argument(
        "--authorization-file",
        required=True,
        type=Path,
        help="full PCM authorization for --approve",
    )
    parser.add_argument("--recipe-file", required=True, type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--issue", action="store_true", help="issue from trusted operator evidence")
    mode.add_argument("--execute", action="store_true", help="execute the authorized probe once")
    mode.add_argument(
        "--observe", action="store_true", help="record or read the original PCM evidence"
    )
    mode.add_argument(
        "--approve", action="store_true", help="approve an independently observed pair"
    )
    mode.add_argument("--status", action="store_true", help="read the original receipt and stop")
    parser.add_argument("--approval-id", help="required with --approve")
    parser.add_argument("--cancel-authorization-file", type=Path, help="required with --approve")
    for argument in ("template-file", "controller-inventory-file", "model-root"):
        parser.add_argument("--" + argument, type=Path, help="required with --issue")
    for argument in ("pin-file", "manifest-file", "report-file", "scenario-file"):
        parser.add_argument("--" + argument, type=Path, help="required with --issue or --approve")
    options = parser.parse_args(argv)

    driver_logger = logging.getLogger("psycopg.pool")
    previous_disabled = driver_logger.disabled
    driver_logger.disabled = True
    try:
        authorization = _read_authorization(options.authorization_file, schema=options.schema)
        recipe = load_realtime_tts_recipe(_absolute(options.recipe_file))
        if options.status:
            result = _status(options.schema, authorization=authorization, recipe=recipe)
        elif options.issue:
            result = _issue(
                options, settings=_gateway_settings(), authorization=authorization, recipe=recipe
            )
        elif options.observe:
            result = _observe(options.schema, authorization=authorization, recipe=recipe)
        elif options.approve:
            result = _approve(options, full_authorization=authorization, recipe=recipe)
        else:
            result = _execute(
                options.schema,
                settings=_gateway_settings(),
                authorization=authorization,
                probe=RealtimeQualificationProbe(authorization, recipe),
            )
    except ProbeAuthorizationError:
        parser.exit(3, "realtime probe authorization refused\n")
    except SessionRejectedError:
        parser.exit(3, "realtime probe admission refused\n")
    except RealtimePcmObservationUnknownError as error:
        parser.exit(5, f"{error}\n")
    except (RealtimeQualificationProbeError, ManagedRealtimePcmApprovalError) as error:
        parser.exit(4, f"{error}\n")
    except OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError:
        parser.exit(2, "invalid private realtime qualification input or scope\n")
    except Exception:
        original_mode = (
            "--approve" if options.approve else "--observe" if options.observe else "--status"
        )
        parser.exit(
            5, f"realtime probe outcome unavailable. Use {original_mode} with the original input.\n"
        )
    finally:
        driver_logger.disabled = previous_disabled
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()

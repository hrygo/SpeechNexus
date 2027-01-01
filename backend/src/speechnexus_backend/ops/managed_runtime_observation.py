"""Apply an independently approved first readiness receipt to the original prepare."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import ssl
import time
from collections.abc import Callable, Sequence
from contextlib import AsyncExitStack, closing
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path

from speechnexus_backend.speech.application.runtime_controller import (
    NativeRuntimeController,
    RuntimeController,
)
from speechnexus_backend.speech.application.runtime_intents import RuntimeService
from speechnexus_backend.speech.domain.qualification_native_observation import (
    MAX_NATIVE_READY_AGE_US,
    ExpectedNativeRuntime,
    require_native_ready,
)
from speechnexus_backend.speech.domain.runtime_controller import ControllerCallError
from speechnexus_backend.speech.domain.runtime_intents import (
    RuntimeIdentity,
    RuntimeResult,
    digest,
    identifier,
    integer,
    rejected,
    runtime_timestamp_us,
)
from speechnexus_backend.speech.domain.runtime_observations import ObserveRuntimeIntent
from speechnexus_backend.speech.infrastructure.gateway_execution_client import (
    GatewayExecutionClient,
    GatewayExecutionError,
)
from speechnexus_backend.speech.infrastructure.managed_gateway_readiness import (
    GATEWAY_TOKEN_ENV,
    READINESS_PROOF_MAX_AGE_US,
    gateway_observation_matches,
    is_managed_readiness_pool,
    managed_gateway_client,
    query_managed_readiness,
)
from speechnexus_backend.speech.infrastructure.postgres_pool import (
    require_non_owner_runtime_role,
    speech_pool,
)
from speechnexus_backend.speech.infrastructure.runtime_controller_http import (
    HttpRuntimeController,
    RuntimeControllerEndpoint,
)
from speechnexus_backend.speech.infrastructure.runtime_observation_codec import (
    decode_observation,
    validate_stored_readiness,
)
from speechnexus_backend.speech.infrastructure.runtime_postgres import PostgresRuntimeTransactions
from speechnexus_backend.speech.infrastructure.transcription_recipe import (
    nonfinite,
    private_file,
    unique_pairs,
)
from speechnexus_portable_sql.vendor import (
    PoolClosed,
    PoolTimeout,
    TooManyRequests,
    conninfo_to_dict,
    psycopg,
)

_DATABASE_URL = "SPEECHNEXUS_MANAGED_PREPARE_DATABASE_URL"
_CONTROLLER_TOKEN = "SPEECHNEXUS_MANAGED_PREPARE_CONTROLLER_TOKEN"


@dataclass(frozen=True, slots=True)
class ManagedPrepareEvidence:
    image_digest: str
    template_digest: str
    controller_artifact_digest: str
    observation_digest: str
    readiness_document: str = field(repr=False)

    def __post_init__(self) -> None:
        for value in (
            self.image_digest,
            self.template_digest,
            self.controller_artifact_digest,
            self.observation_digest,
        ):
            digest(value)


async def observe_managed_prepare(
    service: RuntimeService,
    controller: RuntimeController,
    *,
    identity: RuntimeIdentity,
    request_digest: str,
    instance_version: int,
    intent_version: int,
    owner_id: str,
    evidence: ManagedPrepareEvidence,
    now_us: Callable[[], int],
    gateway: GatewayExecutionClient | None = None,
) -> RuntimeResult:
    digest(request_digest)
    identifier(owner_id)
    integer(instance_version, minimum=1)
    integer(intent_version, minimum=1)
    current = await asyncio.to_thread(service.query, identity, request_digest=request_digest)
    record = current.fact
    if record is None:
        return current
    request = record.request
    pool_id = request.binding.pool_id
    file_asr = pool_id == "asr-batch"
    if request.action != "prepare" or not (file_asr or is_managed_readiness_pool(pool_id)):
        return rejected(identity, "invalid_runtime_request")
    try:
        readiness = validate_stored_readiness(
            evidence.readiness_document, request, record.approved_plan
        )
        if record.intent_state == "succeeded":
            # Check the recorded result without contacting the controller or
            # extending an expired receipt.
            if record.readiness_document is None or record.observation_document is None:
                return rejected(identity, "reconciliation_required")
            if readiness != validate_stored_readiness(
                record.readiness_document, request, record.approved_plan
            ):
                return rejected(identity, "intent_conflict")
            original = decode_observation(record.observation_document)
            recorded_digest = "sha256:" + sha256(original.semantic_document.encode()).hexdigest()
            if recorded_digest != evidence.observation_digest:
                return rejected(identity, "intent_conflict")
            return current
        if record.version != intent_version:
            return rejected(identity, "version_conflict")
        realtime = not file_asr and pool_id != "tts-batch"
        if realtime and (gateway is None or not isinstance(controller, NativeRuntimeController)):
            return rejected(identity, "invalid_runtime_request")
        response = await controller.query(request)
        observation = decode_observation(response.original_document)
        if response.observation != observation.observation or not response.observation.matches(
            request
        ):
            return rejected(identity, "invalid_runtime_request")
        observed_digest = "sha256:" + sha256(observation.semantic_document.encode()).hexdigest()
        if evidence.observation_digest != observed_digest:
            return rejected(identity, "reconciliation_required")
        at_us = now_us()
        require_native_ready(
            response.observation,
            ExpectedNativeRuntime(
                request.binding,
                request.instance_id,
                request.instance_generation,
                request.fencing_token,
                evidence.image_digest,
                evidence.template_digest,
                evidence.controller_artifact_digest,
            ),
            now_us=at_us,
            max_age_us=MAX_NATIVE_READY_AGE_US,
        )
        native = response.observation.native_runtime_evidence
        assert native is not None
        native_expires_at_us = native.observed_at_us + MAX_NATIVE_READY_AGE_US
        if (
            (readiness.verified_at_us, "") < (native.observed_at_us, native.observed_submicrosecond)
            or readiness.verified_at_us > at_us
            or not at_us < readiness.expires_at_us <= native_expires_at_us
        ):
            return rejected(identity, "reconciliation_required")
        if realtime:
            assert gateway is not None and isinstance(controller, NativeRuntimeController)
            continuity = await controller.query_native_continuity(request, response)
            gateway_proof = await query_managed_readiness(gateway, request)
            gateway_at_us = runtime_timestamp_us(gateway_proof["verified_at"])
            oldest = min(continuity.verified_at_us, gateway_at_us)
            newest = max(continuity.verified_at_us, gateway_at_us)
            at_us = now_us()
            if not (
                gateway_observation_matches(request, continuity.served_model, gateway_proof)
                and native.observed_at_us <= oldest <= newest <= at_us < readiness.expires_at_us
                and at_us - oldest <= READINESS_PROOF_MAX_AGE_US
            ):
                return rejected(identity, "reconciliation_required")
    except ValueError, ControllerCallError, GatewayExecutionError:
        return rejected(identity, "reconciliation_required")
    command = ObserveRuntimeIntent(
        response.observation,
        instance_version,
        intent_version,
        owner_id,
        response.original_document,
        readiness,
    )
    return await asyncio.to_thread(service.observe, command)


def _load_evidence(path: Path) -> ManagedPrepareEvidence:
    value = json.loads(
        private_file(path, 16384), object_pairs_hook=unique_pairs, parse_constant=nonfinite
    )
    if not isinstance(value, dict) or set(value) != {
        "image_digest",
        "template_digest",
        "controller_artifact_digest",
        "observation_digest",
        "readiness",
    }:
        raise ValueError("Invalid managed prepare evidence")
    return ManagedPrepareEvidence(
        value["image_digest"],
        value["template_digest"],
        value["controller_artifact_digest"],
        value["observation_digest"],
        json.dumps(value["readiness"], allow_nan=False),
    )


def _arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target-node-id", required=True)
    parser.add_argument("--intent-id", required=True)
    parser.add_argument("--request-digest", required=True)
    parser.add_argument("--database-schema", required=True)
    parser.add_argument("--query-only", action="store_true", help="query the original stored fact")
    parser.add_argument("--expected-instance-version", type=int)
    parser.add_argument("--expected-intent-version", type=int)
    parser.add_argument("--owner-id")
    parser.add_argument("--evidence-file", type=Path)
    parser.add_argument("--controller-address")
    parser.add_argument("--controller-port", type=int)
    parser.add_argument("--controller-ca-file", type=Path)
    parser.add_argument("--gateway-url")
    parser.add_argument("--gateway-ca-file", type=Path)
    args = parser.parse_args(argv)
    applied = (
        args.expected_instance_version,
        args.expected_intent_version,
        args.owner_id,
        args.evidence_file,
        args.controller_address,
        args.controller_port,
    )
    has_all = all(value is not None for value in applied)
    has_any = any(
        value is not None
        for value in (*applied, args.controller_ca_file, args.gateway_url, args.gateway_ca_file)
    )
    if (args.query_only and has_any) or (not args.query_only and not has_all):
        parser.error("use --query-only or supply all observation inputs")
    if args.gateway_ca_file is not None and args.gateway_url is None:
        parser.error("a gateway CA requires a configured gateway URL")
    return args


async def _apply(
    service: RuntimeService,
    identity: RuntimeIdentity,
    arguments: argparse.Namespace,
    evidence: ManagedPrepareEvidence,
    endpoint: RuntimeControllerEndpoint,
    tls: ssl.SSLContext,
) -> RuntimeResult:
    async with AsyncExitStack() as stack:
        controller = await stack.enter_async_context(
            HttpRuntimeController(
                endpoint, timeout_seconds=5, ssl_context=tls, max_in_flight=1, max_waiting=1
            )
        )
        gateway = None
        if arguments.gateway_url is not None:
            gateway = await stack.enter_async_context(
                managed_gateway_client(
                    arguments.gateway_url,
                    arguments.gateway_ca_file,
                    os.environ[GATEWAY_TOKEN_ENV],
                )
            )
        return await observe_managed_prepare(
            service,
            controller,
            identity=identity,
            request_digest=arguments.request_digest,
            instance_version=arguments.expected_instance_version,
            intent_version=arguments.expected_intent_version,
            owner_id=arguments.owner_id,
            evidence=evidence,
            now_us=lambda: time.time_ns() // 1000,
            gateway=gateway,
        )


def main(argv: Sequence[str] | None = None) -> int:
    arguments = _arguments(argv)
    try:
        identity = RuntimeIdentity(arguments.target_node_id, arguments.intent_id)
        digest(arguments.request_digest)
        dsn = os.environ[_DATABASE_URL]
        info = conninfo_to_dict(dsn)
        if (
            not info.get("user")
            or not info.get("dbname")
            or not (info.get("host") or info.get("hostaddr"))
        ):
            raise ValueError
        if not arguments.query_only:
            evidence = _load_evidence(arguments.evidence_file)
            endpoint = RuntimeControllerEndpoint(
                identity.target_node_id,
                arguments.controller_address,
                arguments.controller_port,
                os.environ[_CONTROLLER_TOKEN],
            )
            tls = ssl.create_default_context(cafile=arguments.controller_ca_file)
    except KeyError, OSError, ValueError, psycopg.Error, RecursionError:
        print("managed_prepare_configuration_invalid")
        return 2
    pool_logger = logging.getLogger("psycopg.pool")
    previous_disabled = pool_logger.disabled
    pool_logger.disabled = True
    try:
        with closing(speech_pool(dsn, schema=arguments.database_schema, max_size=1)) as pool:
            pool.open()
            with pool.connection() as connection:
                connection.execute("SET TRANSACTION READ ONLY")
                connection.execute("SELECT set_config('statement_timeout', '3000', true)")
                require_non_owner_runtime_role(connection, arguments.database_schema)
            service = RuntimeService(PostgresRuntimeTransactions(pool))
            versions: dict[str, int | None] = {}
            if arguments.query_only:
                result = service.query(identity, request_digest=arguments.request_digest)
                if result.fact is not None:
                    request = result.fact.request
                    with pool.connection() as connection:
                        connection.execute("SET TRANSACTION READ ONLY")
                        connection.execute("SELECT set_config('statement_timeout', '3000', true)")
                        row = connection.execute(
                            "SELECT version FROM engine_instances WHERE instance_id = ? "
                            "AND instance_generation = ?",
                            (request.instance_id, request.instance_generation),
                        ).fetchone()
                    versions = {
                        "intent_version": result.fact.version,
                        "instance_version": row["version"] if row is not None else None,
                    }
            else:
                try:
                    result = asyncio.run(
                        _apply(service, identity, arguments, evidence, endpoint, tls)
                    )
                except KeyError, OSError, ValueError:
                    print("managed_prepare_configuration_invalid")
                    return 2
    except OSError, psycopg.Error, PoolClosed, PoolTimeout, TooManyRequests, ValueError:
        print("managed_prepare_storage_unavailable")
        return 3
    finally:
        pool_logger.disabled = previous_disabled
    fact = result.fact
    print(
        json.dumps(
            {
                "outcome": result.outcome,
                "intent_state": fact.intent_state if fact else None,
                "has_recorded_readiness": bool(fact and fact.readiness_document),
                "error_code": result.error_code,
                "recovery": result.recovery,
                **versions,
            }
        )
    )
    if arguments.query_only:
        return 0 if fact is not None else 3
    return 0 if fact and fact.intent_state == "succeeded" and fact.readiness_document else 3


if __name__ == "__main__":
    raise SystemExit(main())

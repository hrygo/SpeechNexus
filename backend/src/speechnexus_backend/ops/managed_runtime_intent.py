"""Manage approved runtime intents and settle an original, verified stop."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import ssl
import time
from collections.abc import Callable, Sequence
from contextlib import closing
from pathlib import Path

from speechnexus_contracts import ContractValidationError

from speechnexus_backend.speech.application.runtime_intents import RuntimeService
from speechnexus_backend.speech.domain.runtime_controller import (
    ControllerCallError,
    ControllerObservation,
)
from speechnexus_backend.speech.domain.runtime_intents import (
    CreateRuntimeIntent,
    RuntimeDeadline,
    RuntimeIdentity,
    RuntimeIntent,
    RuntimeResult,
    digest,
    identifier,
    integer,
    rejected,
)
from speechnexus_backend.speech.domain.runtime_observations import ObserveRuntimeIntent
from speechnexus_backend.speech.infrastructure.postgres_pool import (
    SpeechPool,
    require_non_owner_runtime_role,
    speech_pool,
)
from speechnexus_backend.speech.infrastructure.realtime_admission_recipe import realtime_pool
from speechnexus_backend.speech.infrastructure.realtime_recipe_file import (
    load_realtime_asr_recipe,
    load_realtime_tts_recipe,
)
from speechnexus_backend.speech.infrastructure.runtime_codec import prepare_request
from speechnexus_backend.speech.infrastructure.runtime_controller_http import (
    HttpRuntimeController,
    RuntimeControllerEndpoint,
)
from speechnexus_backend.speech.infrastructure.runtime_postgres import PostgresRuntimeTransactions
from speechnexus_backend.speech.infrastructure.transcription_recipe import (
    TranscriptionRecipe,
    load_transcription_recipe,
)
from speechnexus_backend.speech.infrastructure.tts_admission import TtsRecipe
from speechnexus_backend.speech.infrastructure.tts_recipe import load_tts_recipe
from speechnexus_portable_sql.clock import to_epoch_us
from speechnexus_portable_sql.vendor import PoolClosed, PoolTimeout, conninfo_to_dict, psycopg

_DATABASE_URL = "SPEECHNEXUS_MANAGED_INTENT_DATABASE_URL"
_STOP_DATABASE_URL = "SPEECHNEXUS_MANAGED_STOP_DATABASE_URL"
_STOP_CONTROLLER_TOKEN = "SPEECHNEXUS_MANAGED_STOP_CONTROLLER_TOKEN"
_OWNER_ID = "SPEECHNEXUS_MANAGED_INTENT_OWNER_ID"
_RECIPE_FILES = {
    "asr": ("SPEECHNEXUS_REALTIME_ASR_RECIPE_FILE", load_realtime_asr_recipe),
    "tts": ("SPEECHNEXUS_REALTIME_TTS_RECIPE_FILE", load_realtime_tts_recipe),
}
_FILE_RECIPES: dict[str, tuple[str, Callable[[Path], TtsRecipe | TranscriptionRecipe], str]] = {
    "file-tts": ("SPEECHNEXUS_SPEECH_RECIPE_FILE", load_tts_recipe, "tts-batch"),
    "file-asr": ("SPEECHNEXUS_TRANSCRIPTION_RECIPE_FILE", load_transcription_recipe, "asr-batch"),
}
_MANAGED_SPEECH_POOLS = {pool for _, _, pool in _FILE_RECIPES.values()} | {
    realtime_pool("asr_realtime"),
    realtime_pool("tts_realtime"),
}


def _prepare(args: argparse.Namespace, owner_id: str) -> CreateRuntimeIntent:
    digest(args.recipe_digest)
    deadline = RuntimeDeadline(args.deadline_at)
    if args.lane in _FILE_RECIPES:
        variable, load_file_recipe, pool_id = _FILE_RECIPES[args.lane]
        file_recipe = load_file_recipe(Path(os.environ[variable]))
        approved = file_recipe.approved
        (stage,) = approved.stages
        if stage.stage_id != args.stage_id or stage.runtime_plan.binding.pool_id != pool_id:
            raise ValueError("Stage must match the reviewed file speech pool")
        instance_id = file_recipe.instance_id
    else:
        variable, load_recipe = _RECIPE_FILES[args.lane]
        recipe = load_recipe(Path(os.environ[variable]))
        approved = recipe.approved
        stages = [stage for stage in approved.stages if stage.stage_id == args.stage_id]
        pins = [pin for pin in recipe.stage_pins if pin.stage_id == args.stage_id]
        if len(stages) != 1 or len(pins) != 1:
            raise ValueError("Stage is absent from the reviewed plan")
        (stage,), (pin,) = stages, pins
        instance_id = pin.instance_id
        qualified_at_us = to_epoch_us(recipe.release.qualified_at)
        expires_at = recipe.release.expires_at
        if (
            qualified_at_us > time.time_ns() // 1_000
            or deadline.at_us <= qualified_at_us
            or (expires_at is not None and deadline.at_us > to_epoch_us(expires_at))
        ):
            raise ValueError("Prepare deadline is outside the realtime qualification window")

    if approved.recipe_digest != args.recipe_digest:
        raise ValueError("Reviewed recipe digest changed")
    if deadline.at_us > approved.admission_expires_at_us:
        raise ValueError("Prepare deadline is outside the reviewed plan's validity")
    plan = stage.runtime_plan
    request = RuntimeIntent(
        args.intent_id,
        plan.binding,
        instance_id,
        args.generation,
        "prepare",
        args.fencing_token,
        plan.memory,
        deadline,
    )
    return CreateRuntimeIntent(request, args.expected_head_version, plan, owner_id)


def _stop(args: argparse.Namespace, owner_id: str, original: RuntimeIntent) -> CreateRuntimeIntent:
    if (
        original.action != "prepare"
        or original.binding.pool_id not in _MANAGED_SPEECH_POOLS
        or original.intent_id == args.intent_id
    ):
        raise ValueError("Stop requires a distinct identity for an original speech prepare")
    request = RuntimeIntent(
        args.intent_id,
        original.binding,
        original.instance_id,
        original.instance_generation,
        "stop",
        args.fencing_token,
        original.reserved_memory,
        RuntimeDeadline(args.deadline_at),
    )
    return CreateRuntimeIntent(request, args.expected_head_version, None, owner_id)


def _result(result: RuntimeResult, request_digest: str, **details: object) -> int:
    fact = result.fact
    print(
        json.dumps(
            {
                "target_node_id": result.identity.target_node_id,
                "intent_id": result.identity.intent_id,
                "request_digest": request_digest,
                "outcome": result.outcome,
                "intent_state": fact.intent_state if fact else None,
                "intent_version": fact.version if fact else None,
                "error_code": result.error_code,
                "recovery": result.recovery,
                **details,
            }
        )
    )
    return 0 if fact is not None else 3


async def _get_stop_proof(
    args: argparse.Namespace, request: RuntimeIntent
) -> ControllerObservation:
    endpoint = RuntimeControllerEndpoint(
        request.binding.target_node_id,
        args.controller_address,
        args.controller_port,
        os.environ[_STOP_CONTROLLER_TOKEN],
    )
    tls = ssl.create_default_context(cafile=args.controller_ca_file)
    async with HttpRuntimeController(
        endpoint, timeout_seconds=5, ssl_context=tls, max_in_flight=1, max_waiting=1
    ) as controller:
        return await controller.query_verified_stop(request)


def _observe_stop(
    service: RuntimeService, args: argparse.Namespace, owner_id: str
) -> RuntimeResult:
    identity = RuntimeIdentity(args.target_node_id, args.intent_id)
    result = service.query(identity, request_digest=args.request_digest)
    record = result.fact
    if record is None:
        return result
    if record.request.action != "stop":
        return rejected(identity, "invalid_runtime_request")
    if args.query_only or record.intent_state in ("succeeded", "failed"):
        return result
    if record.version != args.expected_intent_version:
        return rejected(identity, "version_conflict")
    try:
        proof = asyncio.run(_get_stop_proof(args, record.request))
    except ControllerCallError:
        return rejected(identity, "reconciliation_required")
    return service.observe(
        ObserveRuntimeIntent(
            proof.observation,
            args.expected_instance_version,
            args.expected_intent_version,
            owner_id,
            proof.original_document,
            readiness=None,
        )
    )


def _stop_result(pool: SpeechPool, result: RuntimeResult, request_digest: str) -> int:
    released = None
    instance_version = None
    if result.fact is not None:
        request = result.fact.request
        with pool.connection() as connection:
            connection.execute("SET TRANSACTION READ ONLY")
            connection.execute("SELECT set_config('statement_timeout', '3000', true)")
            row = connection.execute(
                "SELECT base_budget_kind, stopped_at_us, version FROM engine_instances "
                "WHERE instance_id = ? AND instance_generation = ?",
                (request.instance_id, request.instance_generation),
            ).fetchone()
        if row is not None:
            released = row["base_budget_kind"] == "released" and row["stopped_at_us"] is not None
            instance_version = row["version"]
    _result(
        result, request_digest, base_budget_released=released, instance_version=instance_version
    )
    return (
        0 if released and result.fact is not None and result.fact.intent_state == "succeeded" else 3
    )


def _execute(
    command: CreateRuntimeIntent, args: argparse.Namespace, service: RuntimeService | None
) -> int:
    prepared = prepare_request(command.request)
    identity = command.request.identity
    if args.preview:
        print(
            json.dumps(
                {
                    "outcome": "preview",
                    "target_node_id": identity.target_node_id,
                    "intent_id": identity.intent_id,
                    "request_digest": prepared.request_digest,
                }
            )
        )
        return 0
    if args.request_digest != prepared.request_digest or service is None:
        raise ValueError("Submission must match the reviewed original request digest")
    return _result(service.create(command), prepared.request_digest)


def _run(
    service: RuntimeService,
    args: argparse.Namespace,
    command: CreateRuntimeIntent | None,
    owner_id: str,
) -> int:
    if args.action == "prepare":
        assert command is not None
        return _execute(command, args, service)
    if args.action == "query":
        identity = RuntimeIdentity(args.target_node_id, args.intent_id)
        return _result(
            service.query(identity, request_digest=args.request_digest), args.request_digest
        )

    original_identity = RuntimeIdentity(args.target_node_id, args.prepare_intent_id)
    original = service.query(original_identity, request_digest=args.prepare_request_digest)
    if original.fact is None:
        return _result(original, args.prepare_request_digest)
    return _execute(_stop(args, owner_id, original.fact.request), args, service)


def _arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-schema", required=True)
    actions = parser.add_subparsers(dest="action", required=True)
    prepare = actions.add_parser("prepare", help="prepare the instance pinned by a reviewed recipe")
    prepare.add_argument("--lane", choices=(*_RECIPE_FILES, *_FILE_RECIPES), required=True)
    prepare.add_argument("--stage-id", required=True)
    prepare.add_argument("--recipe-digest", required=True)
    prepare.add_argument("--generation", type=int, required=True)
    stop = actions.add_parser("stop", help="drain using the original prepare's immutable plan")
    stop.add_argument("--target-node-id", required=True)
    stop.add_argument("--prepare-intent-id", required=True)
    stop.add_argument("--prepare-request-digest", required=True)
    for action in (prepare, stop):
        action.add_argument("--intent-id", required=True)
        action.add_argument("--fencing-token", type=int, required=True)
        action.add_argument("--deadline-at", required=True)
        action.add_argument(
            "--expected-head-version",
            type=int,
            required=action is stop,
            help="exact ledger head revision; omit only for initial prepare",
        )
        mode = action.add_mutually_exclusive_group(required=True)
        mode.add_argument(
            "--preview", action="store_true", help="print the canonical request digest"
        )
        mode.add_argument("--request-digest", help="submit the exact request pinned by this digest")
    query = actions.add_parser("query", help="read the exact original without replaying writes")
    query.add_argument("--target-node-id", required=True)
    query.add_argument("--intent-id", required=True)
    query.add_argument("--request-digest", required=True)
    settle = actions.add_parser("settle-stop", help="verify and settle the original stop")
    settle.add_argument("--target-node-id", required=True)
    settle.add_argument("--intent-id", required=True)
    settle.add_argument("--request-digest", required=True)
    settle.add_argument("--expected-instance-version", type=int)
    settle.add_argument("--expected-intent-version", type=int)
    settle.add_argument("--controller-address")
    settle.add_argument("--controller-port", type=int)
    settle.add_argument("--controller-ca-file", type=Path)
    settle.add_argument("--query-only", action="store_true", help="read the stored stop and budget")
    args = parser.parse_args(argv)
    if args.action == "settle-stop":
        required = (
            args.expected_instance_version,
            args.expected_intent_version,
            args.controller_address,
            args.controller_port,
        )
        if args.query_only:
            if any(value is not None for value in (*required, args.controller_ca_file)):
                settle.error("--query-only accepts only the original identity and digest")
        elif any(value is None for value in required):
            settle.error(
                "settle-stop requires both versions and the configured controller endpoint"
            )
    return args


def main(argv: Sequence[str] | None = None) -> int:
    args = _arguments(argv)
    settling_stop = args.action == "settle-stop"
    try:
        owner_id = ""
        if args.action != "query" and not (settling_stop and args.query_only):
            owner_id = os.environ[_OWNER_ID]
            identifier(owner_id)
        if settling_stop and not args.query_only:
            integer(args.expected_intent_version, minimum=1)
            integer(args.expected_instance_version, minimum=1)
        if args.request_digest is not None:
            digest(args.request_digest)
        if args.action == "stop":
            digest(args.prepare_request_digest)
        command = _prepare(args, owner_id) if args.action == "prepare" else None
        if command is not None and args.preview:
            return _execute(command, args, None)
        dsn = os.environ[_STOP_DATABASE_URL if settling_stop else _DATABASE_URL]
        info = conninfo_to_dict(dsn)
        if not all(info.get(key) for key in ("user", "dbname")) or not (
            info.get("host") or info.get("hostaddr")
        ):
            raise ValueError("Explicit runtime database required")
        pool = speech_pool(dsn, schema=args.database_schema, max_size=1)
    except ContractValidationError, KeyError, OSError, ValueError, psycopg.Error:
        print("managed_intent_configuration_invalid")
        return 2

    pool_logger = logging.getLogger("psycopg.pool")
    previous = pool_logger.disabled
    pool_logger.disabled = True
    try:
        with closing(pool):
            pool.open()
            with pool.connection() as connection:
                connection.execute("SET TRANSACTION READ ONLY")
                connection.execute("SELECT set_config('statement_timeout', '3000', true)")
                require_non_owner_runtime_role(connection, args.database_schema)
            service = RuntimeService(PostgresRuntimeTransactions(pool))
            if settling_stop:
                return _stop_result(
                    pool, _observe_stop(service, args, owner_id), args.request_digest
                )
            return _run(service, args, command, owner_id)
    except ContractValidationError, KeyError, ValueError:
        print("managed_intent_configuration_invalid")
        return 2
    except OSError, psycopg.Error, PoolClosed, PoolTimeout:
        print("managed_intent_storage_unavailable")
        return 3
    finally:
        pool_logger.disabled = previous


if __name__ == "__main__":
    raise SystemExit(main())

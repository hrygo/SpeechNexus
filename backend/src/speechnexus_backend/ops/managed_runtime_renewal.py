"""Refresh the readiness window of the original managed speech prepare."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import ssl
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

from speechnexus_backend.speech.application.runtime_intents import RuntimeService
from speechnexus_backend.speech.domain.runtime_controller import (
    ControllerCallError,
    ControllerObservation,
)
from speechnexus_backend.speech.domain.runtime_intents import (
    RuntimeIdentity,
    RuntimeRejectedError,
)
from speechnexus_backend.speech.infrastructure.gateway_execution_client import (
    GatewayExecutionClient,
    GatewayExecutionError,
)
from speechnexus_backend.speech.infrastructure.managed_gateway_readiness import (
    GATEWAY_TOKEN_ENV,
    is_managed_readiness_pool,
    managed_gateway_client,
    query_managed_readiness,
)
from speechnexus_backend.speech.infrastructure.postgres_pool import (
    require_non_owner_runtime_role,
    speech_pool,
)
from speechnexus_backend.speech.infrastructure.readiness_renewal import (
    PostgresReadinessRenewals,
    RenewalIntent,
    RenewalResult,
)
from speechnexus_backend.speech.infrastructure.runtime_controller_http import (
    HttpRuntimeController,
    RuntimeControllerEndpoint,
)
from speechnexus_backend.speech.infrastructure.runtime_observation_codec import decode_observation
from speechnexus_backend.speech.infrastructure.runtime_postgres import PostgresRuntimeTransactions
from speechnexus_portable_sql.vendor import (
    PoolClosed,
    PoolTimeout,
    TooManyRequests,
    conninfo_to_dict,
    psycopg,
)

_DATABASE_URL = "SPEECHNEXUS_MANAGED_RENEWAL_DATABASE_URL"
_CONTROLLER_TOKEN = "SPEECHNEXUS_MANAGED_PREPARE_CONTROLLER_TOKEN"


async def renew_managed_readiness(
    service: RuntimeService,
    store: PostgresReadinessRenewals,
    intent: RenewalIntent,
    controller: HttpRuntimeController,
    gateway: GatewayExecutionClient,
) -> RenewalResult:
    known = await asyncio.to_thread(store.query, intent)
    if known.outcome != "absent":
        return known
    result = await asyncio.to_thread(
        service.query, intent.identity, request_digest=intent.original_request_digest
    )
    record = result.fact
    if record is None or record.readiness_document is None or record.observation_document is None:
        return RenewalResult("rejected", error_code=result.error_code or "reconciliation_required")
    pool_id = record.request.binding.pool_id
    if not is_managed_readiness_pool(pool_id) or record.intent_state != "succeeded":
        return RenewalResult("rejected", error_code="invalid_runtime_request")
    try:
        observed = decode_observation(record.observation_document)
        first = ControllerObservation(observed.observation, observed.document)
        node_proof = await controller.query_native_continuity(record.request, first)
        gateway_proof = await query_managed_readiness(gateway, record.request)
    except ControllerCallError, GatewayExecutionError, ValueError:
        return RenewalResult("rejected", error_code="readiness_unobserved")
    return await asyncio.to_thread(
        store.commit,
        intent,
        node_document=node_proof.original_document,
        gateway_document=json.dumps(gateway_proof, allow_nan=False),
    )


def _arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target-node-id", required=True)
    parser.add_argument("--intent-id")
    parser.add_argument("--renewal-id")
    parser.add_argument("--owner-id")
    parser.add_argument("--request-digest")
    parser.add_argument("--previous-receipt-digest")
    parser.add_argument("--current-instance-id", help="Read the current managed generation")
    parser.add_argument("--pool-id", help="Require the instance's current pool in scheduled mode")
    parser.add_argument("--database-schema", required=True)
    parser.add_argument("--query-only", action="store_true")
    parser.add_argument("--controller-address")
    parser.add_argument("--controller-port", type=int)
    parser.add_argument("--controller-ca-file", type=Path)
    parser.add_argument("--gateway-url")
    parser.add_argument("--gateway-ca-file", type=Path)
    args = parser.parse_args(argv)
    manual = (
        args.intent_id,
        args.renewal_id,
        args.owner_id,
        args.request_digest,
        args.previous_receipt_digest,
    )
    if args.current_instance_id is not None:
        if args.query_only or any(value is not None for value in manual):
            parser.error("--current-instance-id cannot be combined with a manual renewal identity")
        if args.pool_id is None or not is_managed_readiness_pool(args.pool_id):
            parser.error("--current-instance-id requires a supported managed --pool-id")
    elif args.pool_id is not None or any(value is None for value in manual):
        parser.error(
            "supply the full original prepare and renewal identity or --current-instance-id"
        )
    required = (args.controller_address, args.controller_port, args.gateway_url)
    network = (*required, args.controller_ca_file, args.gateway_ca_file)
    if args.query_only:
        if any(value is not None for value in network):
            parser.error("--query-only reads the stored renewal without network probe options")
    elif any(value is None for value in required):
        parser.error("supply the controller address and port and the gateway URL")
    return args


async def _apply(
    transactions: PostgresRuntimeTransactions,
    store: PostgresReadinessRenewals,
    intent: RenewalIntent,
    arguments: argparse.Namespace,
) -> RenewalResult:
    endpoint = RuntimeControllerEndpoint(
        intent.identity.target_node_id,
        arguments.controller_address,
        arguments.controller_port,
        os.environ[_CONTROLLER_TOKEN],
    )
    async with (
        HttpRuntimeController(
            endpoint,
            timeout_seconds=6,
            ssl_context=ssl.create_default_context(cafile=arguments.controller_ca_file),
            max_in_flight=1,
            max_waiting=1,
        ) as controller,
        managed_gateway_client(
            arguments.gateway_url,
            arguments.gateway_ca_file,
            os.environ[GATEWAY_TOKEN_ENV],
        ) as gateway,
    ):
        return await renew_managed_readiness(
            RuntimeService(transactions), store, intent, controller, gateway
        )


def main(argv: Sequence[str] | None = None) -> int:
    args = _arguments(argv)
    try:
        scheduled = args.current_instance_id is not None
        intent = (
            None
            if scheduled
            else RenewalIntent(
                RuntimeIdentity(args.target_node_id, args.intent_id),
                args.renewal_id,
                args.owner_id,
                args.request_digest,
                args.previous_receipt_digest,
            )
        )
        dsn = os.environ[_DATABASE_URL]
        info = conninfo_to_dict(dsn)
        if not (
            info.get("user") and info.get("dbname") and (info.get("host") or info.get("hostaddr"))
        ):
            raise ValueError("configure the managed renewal database role explicitly")
        with closing(speech_pool(dsn, schema=args.database_schema, max_size=1)) as pool:
            pool.open()
            with pool.connection() as connection:
                connection.execute("SET TRANSACTION READ ONLY")
                connection.execute("SELECT set_config('statement_timeout', '3000', true)")
                require_non_owner_runtime_role(connection, args.database_schema)
            store = PostgresReadinessRenewals(pool)
            if intent is None:
                intent, previous = store.scheduled_intent(
                    target_node_id=args.target_node_id,
                    instance_id=args.current_instance_id,
                    pool_id=args.pool_id,
                )
                if intent is None:
                    print(json.dumps({"outcome": "fresh", "expires_at_us": previous.expires_at_us}))
                    return 0
            if args.query_only:
                result = store.query(intent)
            else:
                result = asyncio.run(_apply(PostgresRuntimeTransactions(pool), store, intent, args))
                if scheduled and result.error_code == "intent_conflict":
                    # Duplicate scheduled jobs can collect different observations for one tip.
                    # Recover only the committed receipt of the same derived intent.
                    known = store.query(intent)
                    if known.renewal is not None:
                        result = known
    except RuntimeRejectedError as error:
        print(json.dumps({"outcome": "rejected", "error_code": error.code}))
        return 3
    except KeyError, OSError, ValueError:
        print("managed_renewal_configuration_invalid")
        return 2
    except psycopg.Error, PoolClosed, PoolTimeout, TooManyRequests:
        print("managed_renewal_storage_unavailable")
        return 3
    renewal = result.renewal
    response: dict[str, object] = {
        "outcome": result.outcome,
        "renewal_id": intent.renewal_id,
        "renewal_seq": renewal.sequence if renewal else None,
        "verified_at_us": renewal.receipt.verified_at_us if renewal else None,
        "expires_at_us": renewal.receipt.expires_at_us if renewal else None,
        "error_code": result.error_code,
    }
    if scheduled and result.outcome == "commit_unknown":
        response["intent"] = intent.payload()
    print(json.dumps(response))
    return 0 if renewal is not None else 3


if __name__ == "__main__":
    raise SystemExit(main())

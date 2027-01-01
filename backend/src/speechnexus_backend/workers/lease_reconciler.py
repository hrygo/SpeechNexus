"""Bounded automatic sweep of reserved leases no dispatch can reach (#1248).

A Job that terminated before any dispatcher claimed it left its admission lease in
``reserved`` and the four capacity projections held: the return path
(``_settle_not_submitted``) is only reachable *after* a claim, so an accepted
cancellation of a still-``pending`` Job leaked the slots for good and the next
admission answered ``capacity_exhausted``. This process is the coordinator-side
sweep that settles exactly that shape.

One invocation is one bounded pass: read at most ``--limit`` eligible leases (the
predicate lives in ``speech/infrastructure/lease_reconciliation_sql.py`` and nowhere
else) and release each through the one release implementation
(``LeaseService.release`` -> ``lease_release_sql.release_in_transaction``). It writes
no testimony and no ledger row: the released lease row itself is the durable fact,
as it is for the dispatcher's own release.

Scheduling is a CronJob in ``deploy/cluster/app-plane/workers.yaml`` (one pass per
run, ``concurrencyPolicy: Forbid``). Idempotency comes from the release itself: a
second run -- racing or after a crash -- reads an already released lease and reports
``replayed`` instead of rolling any counter back twice.

With ``--realtime-deployment-id``, the command uses the separate realtime cleanup
identity and scans the named deployment's persisted closure ledger. It requests
durable aborts at the authenticated origin for each original Gateway scope.
Only the lease authority settles the work. The opt-in
``--watch`` loop advances past sessions waiting for stop evidence, and starts a
fresh traversal of the ledger on restart.

Output is one JSON line per examined lease plus a pass summary, so a backlog can be
audited against the rows afterwards::

    {"attempt_id":"...","decision":"released","operation_id":"...","reserved_slots":1,...}
    {"event":"lease_reconciliation_pass","candidates":1,"limit":8,"released":1,...}

Exit codes: ``0`` the pass completed (including "nothing to do"), ``2`` at least one
lease was refused or its outcome is unknown -- the failed Job is the alarm, ``3``
the release identity or the database is unavailable, ``4`` usage.
"""

from __future__ import annotations

import argparse
import json
import logging
import signal
import ssl
import sys
import time
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Final, TextIO

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from speechnexus_backend.runtimes.quarantine_release_runtime import (
    verify_quarantine_release_role,
)
from speechnexus_backend.runtimes.realtime_cleanup_privileges import verify_realtime_cleanup_role
from speechnexus_backend.speech.application.lease_reconciliation import (
    DEFAULT_SWEEP,
    MAX_SWEEP,
    LeaseReconciliation,
    LeaseReconciliationReport,
    LeaseSweep,
)
from speechnexus_backend.speech.application.realtime_session_cleanup import RealtimeSessionCleanup
from speechnexus_backend.speech.domain.gateway_origin import require_safe_gateway_origin
from speechnexus_backend.speech.domain.realtime_sessions import SessionUnavailableError
from speechnexus_backend.speech.domain.runtime_intents import identifier
from speechnexus_backend.speech.infrastructure.gateway_execution_client import (
    GatewayExecutionClient,
)
from speechnexus_backend.speech.infrastructure.gateway_realtime_abort import (
    GatewayRealtimeAbortClient,
)
from speechnexus_backend.speech.infrastructure.lease_reconciliation_postgres import (
    PostgresLeaseReconciliation,
)
from speechnexus_backend.speech.infrastructure.leases_postgres import (
    PostgresLeaseTransactions,
)
from speechnexus_backend.speech.infrastructure.postgres_pool import speech_pool
from speechnexus_backend.speech.infrastructure.realtime_gateway_routes import (
    GATEWAY_ROUTES_KEY,
    REALTIME_GATEWAY_CA_FILE_KEY,
    parse_realtime_gateway_routes,
    realtime_gateway_tls,
)
from speechnexus_backend.speech.infrastructure.realtime_sessions_postgres import (
    PostgresRealtimeSessions,
)

#: The release identity. It is the same identity the operator release CLI uses, and
#: it deliberately is not the API runtime role: only this role holds the column
#: UPDATE set the release performs.
DSN_VARIABLE: Final = "SPEECHNEXUS_QUARANTINE_RELEASE_DATABASE_URL"
REALTIME_DSN_VARIABLE: Final = "SPEECHNEXUS_REALTIME_CLEANUP_DATABASE_URL"
_ABORT_GATEWAY_KEY: Final = "SPEECHNEXUS_REALTIME_ABORT_GATEWAY_ID"
_ABORT_HOST_KEY: Final = "SPEECHNEXUS_REALTIME_ABORT_HOST_NODE_ID"
_GATEWAY_ORIGIN_KEY: Final = "SPEECHNEXUS_EXECUTION_GATEWAY_BASE_URL"
_GATEWAY_CREDENTIAL_KEY: Final = "SPEECHNEXUS_EXECUTION_GATEWAY_COMPONENT_CREDENTIAL"
DEFAULT_SCHEMA: Final = "speech"
DEFAULT_INTERVAL_SECONDS: Final = 5

EXIT_CLEAN: Final = 0
EXIT_ALARM: Final = 2
EXIT_UNAVAILABLE: Final = 3
EXIT_USAGE: Final = 4


class LeaseReconcilerSettings(BaseSettings):
    """The two operating values; a missing DSN prevents startup instead of guessing."""

    model_config = SettingsConfigDict(
        env_file=None,
        extra="ignore",
        populate_by_name=True,
        hide_input_in_errors=True,
        frozen=True,
    )

    database_url: SecretStr = Field(validation_alias=DSN_VARIABLE, min_length=1)
    database_schema: str = Field(
        default=DEFAULT_SCHEMA,
        validation_alias="SPEECHNEXUS_DATABASE_SCHEMA",
        pattern=r"^[a-z][a-z0-9_]{2,62}$",
    )


class RealtimeCleanupSettings(LeaseReconcilerSettings):
    model_config = SettingsConfigDict(env_ignore_empty=True)

    database_url: SecretStr = Field(validation_alias=REALTIME_DSN_VARIABLE, min_length=1)
    abort_gateway_id: str | None = Field(default=None, validation_alias=_ABORT_GATEWAY_KEY)
    abort_host_node_id: str | None = Field(default=None, validation_alias=_ABORT_HOST_KEY)
    gateway_base_url: str | None = Field(default=None, validation_alias=_GATEWAY_ORIGIN_KEY)
    gateway_credential: SecretStr | None = Field(
        default=None, validation_alias=_GATEWAY_CREDENTIAL_KEY
    )
    gateway_routes: SecretStr | None = Field(default=None, validation_alias=GATEWAY_ROUTES_KEY)
    gateway_ca_file: Path | None = Field(
        default=None, validation_alias=REALTIME_GATEWAY_CA_FILE_KEY
    )

    def abort_gateways(self) -> tuple[GatewayRealtimeAbortClient, ...]:
        gateway_id = self.abort_gateway_id
        host_node_id = self.abort_host_node_id
        if self.gateway_routes is not None:
            if gateway_id is not None or host_node_id is not None:
                raise ValueError(
                    f"use {GATEWAY_ROUTES_KEY} or the legacy "
                    f"{_ABORT_GATEWAY_KEY} and {_ABORT_HOST_KEY}"
                )
            routes = parse_realtime_gateway_routes(self.gateway_routes)
            context = realtime_gateway_tls(self.gateway_ca_file)
            return tuple(
                _abort_gateway(
                    gateway_id=route.gateway_id,
                    host_node_id=route.host_node_id,
                    origin=route.origin,
                    credential=route.credential,
                    ssl_context=context,
                    realtime_only=True,
                )
                for route in routes
            )
        if gateway_id is None and host_node_id is None:
            return ()
        legacy_context = (
            realtime_gateway_tls(self.gateway_ca_file) if self.gateway_ca_file is not None else None
        )
        credential = self.gateway_credential
        try:
            if (
                gateway_id is None
                or host_node_id is None
                or self.gateway_base_url is None
                or credential is None
                or not credential.get_secret_value()
            ):
                raise ValueError
            origin = require_safe_gateway_origin(
                self.gateway_base_url, allow_plaintext_origin=None, label="Realtime abort Gateway"
            )
            return (
                _abort_gateway(
                    gateway_id=gateway_id,
                    host_node_id=host_node_id,
                    origin=origin,
                    credential=credential,
                    ssl_context=legacy_context,
                ),
            )
        except ValueError:
            raise ValueError(
                f"set both {_ABORT_GATEWAY_KEY} and {_ABORT_HOST_KEY}, a TLS origin "
                f"in {_GATEWAY_ORIGIN_KEY} and {_GATEWAY_CREDENTIAL_KEY}"
            ) from None


def _abort_gateway(
    *,
    gateway_id: str,
    host_node_id: str,
    origin: str,
    credential: SecretStr,
    ssl_context: ssl.SSLContext | None,
    realtime_only: bool = False,
) -> GatewayRealtimeAbortClient:
    return GatewayRealtimeAbortClient(
        lambda: GatewayExecutionClient(
            base_url=origin,
            credential=credential,
            timeout_seconds=6,
            max_retries=0,
            backoff_seconds=0,
            ssl_context=ssl_context,
        ),
        gateway_id=gateway_id,
        host_node_id=host_node_id,
        realtime_only=realtime_only,
    )


def sweep_line(sweep: LeaseSweep) -> dict[str, Any]:
    """One reviewable line: which lease, which operation, what it became.

    The signed numbers are the reservation that was returned, read from the row the
    selection statement returned rather than recomputed here, so the line and the
    database can be compared after the fact.
    """
    candidate = sweep.candidate
    return {
        "event": "lease_reconciliation",
        "lease_id": candidate.lease_id,
        "operation_id": candidate.operation_id,
        "attempt_id": candidate.attempt_id,
        "stage_id": candidate.stage_id,
        "decision": sweep.decision,
        "reserved_slots": candidate.reserved_slots,
        "attempt_quota_state": candidate.attempt_quota_state,
        "error_code": sweep.error_code,
    }


def pass_line(report: LeaseReconciliationReport) -> dict[str, Any]:
    """The pass summary: how much was read, how much was returned, and the bound."""
    return {
        "event": "lease_reconciliation_pass",
        "limit": report.limit,
        "candidates": len(report.sweeps),
        "planned": report.planned,
        "released": report.released,
        "replayed": report.replayed,
        "refused": report.refused,
        "unknown": report.unknown,
        "returned_slots": report.returned_slots,
    }


def _emit(out: TextIO, payload: dict[str, Any]) -> None:
    print(json.dumps(payload, sort_keys=True, separators=(",", ":")), file=out, flush=True)


def run(
    *,
    release: LeaseReconciliation,
    limit: int,
    dry_run: bool,
    out: TextIO,
) -> int:
    """The whole pass: bounded read, one release per candidate, one line each."""
    report = release.run_once(limit=limit, dry_run=dry_run)
    for sweep in report.sweeps:
        _emit(out, sweep_line(sweep))
    _emit(out, pass_line(report))
    if report.refused or report.unknown:
        # A conservative selection that still hit a refusal means the ledger and the
        # lease disagree; that is an operator alarm, not a quiet line in a log.
        return EXIT_ALARM
    return EXIT_CLEAN


def _run_realtime(
    cleanup: RealtimeSessionCleanup,
    *,
    limit: int,
    dry_run: bool,
    out: TextIO,
    interval_seconds: int | None,
) -> int:
    def pass_once() -> int:
        sweeps = cleanup.run_once(limit=limit, dry_run=dry_run)
        for sweep in sweeps:
            _emit(
                out,
                {
                    "event": "realtime_session_cleanup",
                    "session_id": sweep.session_id,
                    "decision": sweep.decision,
                },
            )
        unknown = sum(sweep.decision == "unknown" for sweep in sweeps)
        _emit(
            out,
            {
                "event": "realtime_session_cleanup_pass",
                "candidates": len(sweeps),
                "unknown": unknown,
                "limit": limit,
            },
        )
        return EXIT_ALARM if unknown else EXIT_CLEAN

    if interval_seconds is None:
        return pass_once()

    stopping = False

    def stop(signum: int, frame: object) -> None:
        nonlocal stopping
        stopping = True

    previous = signal.signal(signal.SIGTERM, stop)
    try:
        while not stopping:
            try:
                pass_once()
            except SessionUnavailableError:
                _emit(out, {"event": "realtime_session_cleanup_unavailable"})
            # Poll the stop flag during longer intervals so a service manager
            # can stop the process without waiting for the next full interval.
            due = time.monotonic() + interval_seconds
            while not stopping and (remaining := due - time.monotonic()) > 0:
                time.sleep(min(remaining, 0.25))
    finally:
        signal.signal(signal.SIGTERM, previous)
    return EXIT_CLEAN


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="speechnexus-lease-reconciler",
        description=(
            "Return the capacity of reserved admission leases whose Job is already "
            "terminal, or recover durably closing realtime sessions."
        ),
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_SWEEP,
        help=f"candidates one pass may examine, 1..{MAX_SWEEP} (default {DEFAULT_SWEEP})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the bounded set and write nothing",
    )
    parser.add_argument("--realtime-deployment-id", help="scan the named realtime deployment")
    parser.add_argument(
        "--watch", action="store_true", help="continue realtime cleanup until SIGTERM"
    )
    parser.add_argument("--interval-seconds", type=int, help="seconds between realtime passes")
    return parser


def main(argv: Sequence[str] | None = None, *, out: TextIO | None = None) -> int:
    stream = sys.stdout if out is None else out
    args = _parser().parse_args(argv)
    if not 1 <= args.limit <= MAX_SWEEP:
        print(f"usage: --limit must be within 1..{MAX_SWEEP}", file=stream)
        return EXIT_USAGE
    deployment_id: str | None = args.realtime_deployment_id
    interval: int | None = args.interval_seconds
    if (args.watch and (deployment_id is None or args.dry_run)) or (
        interval is not None and (not args.watch or not 1 <= interval <= 300)
    ):
        print(
            "usage: --watch requires a realtime deployment and an interval of 1..300 seconds",
            file=stream,
        )
        return EXIT_USAGE
    if deployment_id is not None:
        try:
            identifier(deployment_id)
        except ValueError:
            print("usage: set a valid --realtime-deployment-id", file=stream)
            return EXIT_USAGE
    try:
        settings = LeaseReconcilerSettings() if deployment_id is None else RealtimeCleanupSettings()
    except Exception:
        # A pydantic validation error renders its input, and the input is a DSN.
        dsn_variable = DSN_VARIABLE if deployment_id is None else REALTIME_DSN_VARIABLE
        print(f"usage: set {dsn_variable} and a valid database schema", file=stream)
        return EXIT_USAGE
    try:
        abort_gateways = (
            settings.abort_gateways() if isinstance(settings, RealtimeCleanupSettings) else ()
        )
    except ValueError as error:
        print(f"usage: {error}", file=stream)
        return EXIT_USAGE
    name = "speech-lease-reconciler-" + uuid.uuid4().hex[:8]
    # The pool's own diagnostic logger can print the host and principal; the sweep
    # replaces that with its own stable line below instead of leaking either.
    pool_logger = logging.getLogger("psycopg.pool")
    previous_disabled = pool_logger.disabled
    pool_logger.disabled = True
    pool = None
    try:
        try:
            pool = speech_pool(
                settings.database_url.get_secret_value(),
                schema=settings.database_schema,
                max_size=1,
                name=name,
            )
            pool.open()
            # Each mode verifies its own declared role before examining candidates.
            if deployment_id is None:
                verify_quarantine_release_role(pool, settings.database_schema)
            else:
                verify_realtime_cleanup_role(pool, settings.database_schema)
        except ValueError as error:
            # Only our own boundary checks carry a safe message (relation/column names).
            print(f"unavailable: lease reconciliation startup rejected ({error})", file=stream)
            return EXIT_UNAVAILABLE
        except Exception:
            print("unavailable: the release identity could not open a pool", file=stream)
            return EXIT_UNAVAILABLE
        try:
            releases = PostgresLeaseTransactions(pool)
            if deployment_id is not None:
                cleanup = RealtimeSessionCleanup(
                    PostgresRealtimeSessions(pool),
                    releases,
                    deployment_id=deployment_id,
                    abort_gateways=abort_gateways,
                )
                return _run_realtime(
                    cleanup,
                    limit=args.limit,
                    dry_run=args.dry_run,
                    out=stream,
                    interval_seconds=(interval or DEFAULT_INTERVAL_SECONDS) if args.watch else None,
                )
            reconciliation = LeaseReconciliation(PostgresLeaseReconciliation(pool, releases))
            return run(release=reconciliation, limit=args.limit, dry_run=args.dry_run, out=stream)
        except Exception:
            # Never echo the driver message: a conninfo can carry the DSN.
            print("unavailable: the sweep did not complete; rerun it", file=stream)
            return EXIT_UNAVAILABLE
    finally:
        pool_logger.disabled = previous_disabled
        if pool is not None:
            pool.close()


if __name__ == "__main__":  # pragma: no cover - module entry point
    raise SystemExit(main())

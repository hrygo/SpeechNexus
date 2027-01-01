"""Read-only readiness-window report for registered engine instances."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from typing import Any, TextIO, cast

from speechnexus_backend.ops.controller_head import (
    ControllerConsultationError,
    configured_endpoint,
)
from speechnexus_backend.ops.controller_head import (
    read_head as read_head,
)
from speechnexus_backend.ops.engine_registration import EXIT_INVALID, EXIT_UNAVAILABLE
from speechnexus_backend.speech.domain.runtime_observations import (
    READINESS_EXPIRED,
    READINESS_EXPIRING,
    READINESS_UNOBSERVED,
    READINESS_VALID,
)
from speechnexus_backend.speech.infrastructure.effective_readiness import (
    READINESS_PROJECTION_QUERY,
)
from speechnexus_backend.speech.infrastructure.readiness_inspection import (
    DEFAULT_WARNING_SECONDS,
    GENERATION_AGREEMENT_QUERY,
    MANAGED_RENEW_COMMAND,
    READINESS_INVALID,
    READINESS_MISSING,
    RENEW_COMMAND,
    generation_agreement_rows,
    readiness_report,
    with_node_generations,
)
from speechnexus_portable_sql.clock import ClockReader
from speechnexus_portable_sql.clock import now_us as now_us_for
from speechnexus_portable_sql.psycopg_driver import connect as portable_connect
from speechnexus_portable_sql.vendor import dict_row, psycopg

type Row = dict[str, Any]


def _settings(env: Mapping[str, str]) -> tuple[str, str]:
    database_url = env.get("SPEECHNEXUS_DATABASE_URL", "").strip()
    if not database_url:
        raise ValueError("set --database-url or SPEECHNEXUS_DATABASE_URL")
    schema = env.get("SPEECHNEXUS_DATABASE_SCHEMA", "speech").strip()
    if not re.fullmatch(r"[a-z][a-z0-9_]{2,62}", schema):
        raise ValueError("schema name is invalid")
    return database_url, schema


def _summary(report: Sequence[Row]) -> Row:
    counts = {
        READINESS_VALID: 0,
        READINESS_EXPIRING: 0,
        READINESS_UNOBSERVED: 0,
        READINESS_EXPIRED: 0,
        READINESS_MISSING: 0,
        READINESS_INVALID: 0,
    }
    for entry in report:
        counts[cast(str, entry["readiness_state"])] += 1
    return {
        "ready_instances": len(report),
        **counts,
        # One number a monitor can threshold without enumerating states.
        "unusable": counts[READINESS_EXPIRED]
        + counts[READINESS_UNOBSERVED]
        + counts[READINESS_MISSING]
        + counts[READINESS_INVALID],
    }


_QUERY = (
    READINESS_PROJECTION_QUERY + " WHERE e.instance_state = 'ready' "
    "ORDER BY e.instance_id, e.instance_generation"
)


def _queried_rows(database_url: str, schema: str, *, connect_timeout_seconds: int) -> list[Row]:
    connection = portable_connect(
        database_url,
        row_factory=dict_row,
        connect_timeout=connect_timeout_seconds,
    )
    try:
        # The report must never depend on write rights, and a read-only session
        # makes that a database-enforced property rather than a promise.
        connection.read_only = True
        with connection.cursor() as cursor:
            cursor.execute("SELECT set_config('search_path', ?, true)", (schema + ",pg_catalog",))
            cursor.execute(_QUERY)
            rows = [dict(row) for row in cursor.fetchall()]
            # After the projection so a concurrently committed receipt is not ahead of this clock.
            now_us = now_us_for(cast(ClockReader, cursor))
        return [{**row, "database_now_us": now_us} for row in rows]
    finally:
        connection.close()


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    connect: Callable[..., list[Row]] = _queried_rows,
    output: TextIO | None = None,
    error: TextIO | None = None,
) -> int:
    """Print the report, then return the exit code for a supervisor to alert on."""
    parser = argparse.ArgumentParser(
        description=(
            "Report the readiness window of every registered ready engine instance; "
            "a read-only check, never a renewal"
        )
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="PostgreSQL DSN; defaults to SPEECHNEXUS_DATABASE_URL",
    )
    parser.add_argument(
        "--schema",
        default=None,
        help="Coordination schema; defaults to SPEECHNEXUS_DATABASE_SCHEMA or speech",
    )
    parser.add_argument(
        "--warn-within-seconds",
        type=int,
        default=DEFAULT_WARNING_SECONDS,
        help=(
            "Report a still-valid receipt as expiring when less than this much of its "
            f"window is left (default {DEFAULT_WARNING_SECONDS} s)"
        ),
    )
    parser.add_argument(
        "--fail-on-expiring",
        action="store_true",
        help="Return the unavailable exit code for an expiring receipt as well as an expired one",
    )
    parser.add_argument("--connect-timeout-seconds", type=int, default=5)
    options = parser.parse_args(argv)
    source = os.environ if env is None else env
    stream = sys.stdout if output is None else output
    failures = sys.stderr if error is None else error
    if options.warn_within_seconds < 0:
        parser.exit(EXIT_INVALID, "error: invalid_warning: --warn-within-seconds must be >= 0\n")
    if not 0 < options.connect_timeout_seconds <= 60:
        parser.exit(
            EXIT_INVALID, "error: invalid_timeout: --connect-timeout-seconds is out of range\n"
        )
    overrides = {
        key: value
        for key, value in (
            ("SPEECHNEXUS_DATABASE_URL", options.database_url),
            ("SPEECHNEXUS_DATABASE_SCHEMA", options.schema),
        )
        if value
    }
    try:
        database_url, schema = _settings({**source, **overrides})
    except ValueError as invalid:
        parser.exit(EXIT_INVALID, f"error: invalid_settings: {invalid}\n")
    try:
        rows = connect(
            database_url, schema, connect_timeout_seconds=options.connect_timeout_seconds
        )
    except psycopg.Error as unavailable:
        # The report cannot read the facts; that is its own unavailable state, not
        # evidence that every instance expired.
        failures.write(f"error: database_unavailable: {type(unavailable).__name__}\n")
        return EXIT_UNAVAILABLE
    if not rows:
        print(json.dumps({"summary": _summary([])}, sort_keys=True), file=stream)
        return 0
    now_us = int(rows[0]["database_now_us"])
    report = readiness_report(
        rows,
        now_us=now_us,
        warn_within_us=options.warn_within_seconds * 1_000_000,
    )
    try:
        endpoint = configured_endpoint(source)
    except ControllerConsultationError as invalid:
        parser.exit(EXIT_INVALID, f"error: {invalid.code}: {invalid.message}\n")
    report = with_node_generations(report, endpoint=endpoint, read=read_head)
    for entry in report:
        print(json.dumps(entry, sort_keys=True), file=stream)
    summary = _summary(report)
    print(json.dumps({"summary": summary}, sort_keys=True), file=stream)
    for entry in report:
        if entry["readiness_state"] in (
            READINESS_EXPIRED,
            READINESS_UNOBSERVED,
            READINESS_MISSING,
            READINESS_INVALID,
        ):
            failures.write(
                f"error: readiness_{entry['readiness_state']}: "
                f"{entry['instance_id']} g{entry['instance_generation']} "
                f"(expires_at_us={entry['expires_at_us']}, "
                f"observed_seconds_ago={entry.get('observed_seconds_ago')})\n"
            )
    if (
        summary[READINESS_EXPIRED]
        or summary[READINESS_UNOBSERVED]
        or summary[READINESS_MISSING]
        or summary[READINESS_INVALID]
    ):
        return EXIT_UNAVAILABLE
    if options.fail_on_expiring and summary[READINESS_EXPIRING]:
        failures.write(
            f"error: readiness_expiring: {summary[READINESS_EXPIRING]} instance(s) inside the "
            f"{options.warn_within_seconds} s warning window\n"
        )
        return EXIT_UNAVAILABLE
    return 0


if __name__ == "__main__":
    sys.exit(main())

__all__ = (
    "DEFAULT_WARNING_SECONDS",
    "GENERATION_AGREEMENT_QUERY",
    "MANAGED_RENEW_COMMAND",
    "READINESS_INVALID",
    "READINESS_MISSING",
    "RENEW_COMMAND",
    "generation_agreement_rows",
    "main",
    "read_head",
    "readiness_report",
    "with_node_generations",
)

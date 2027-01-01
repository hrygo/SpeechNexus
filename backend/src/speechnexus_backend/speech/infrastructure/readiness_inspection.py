"""Shared read-only readiness window projection and generation-agreement queries.

Shared between ``workers/reconciler_worker.py`` and ``ops/{engine_readiness,runtime_check}.py``
so long-running workers never import offline ``ops/`` CLI modules.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from speechnexus_backend.speech.application.runtime_invariants import (
    ADOPTION_COMMAND,
    CONTROLLER_URL_VARIABLE,
    ControllerConsultationError,
    ControllerEndpoint,
    NodeInstanceHead,
    decide_generation_adoption,
    generation_disagreement,
    read_head,
)
from speechnexus_backend.speech.domain.readiness_verdict import (
    READINESS_INVALID as READINESS_INVALID_STATE,
)
from speechnexus_backend.speech.domain.readiness_verdict import (
    READINESS_MISSING as READINESS_MISSING_STATE,
)
from speechnexus_backend.speech.domain.readiness_verdict import ReadinessVerdict
from speechnexus_backend.speech.domain.readiness_void import void_invalidates_receipt
from speechnexus_backend.speech.domain.runtime_intents import (
    ApprovedRuntimePlan,
    RuntimeIntent,
)
from speechnexus_backend.speech.domain.runtime_observations import (
    DEFAULT_READINESS_FRESHNESS_US,
    READINESS_EXPIRED,
    READINESS_EXPIRING,
    READINESS_UNOBSERVED,
    VerifiedRuntimeReadiness,
)
from speechnexus_backend.speech.infrastructure.effective_readiness import (
    effective_readiness_document,
    readiness_receipt_digest,
)
from speechnexus_backend.speech.infrastructure.readiness_void_schema import (
    READINESS_VOID_REASON_GENERATION_MISMATCH,
    READINESS_VOID_TABLE,
)
from speechnexus_backend.speech.infrastructure.runtime_codec import decode_record
from speechnexus_backend.speech.infrastructure.runtime_observation_codec import (
    decode_observation,
    readiness_from_document,
    stored_readiness_verdict,
)
from speechnexus_portable_sql.psycopg_driver import connect as portable_connect
from speechnexus_portable_sql.vendor import dict_row

READINESS_MISSING = READINESS_MISSING_STATE
READINESS_INVALID = READINESS_INVALID_STATE

DEFAULT_WARNING_SECONDS = 21_600
RENEW_COMMAND = "speechnexus-register-engine --renew-readiness"
MANAGED_RENEW_COMMAND = "speechnexus-renew-managed-readiness"

type Row = dict[str, Any]

GENERATION_AGREEMENT_QUERY = (
    "SELECT e.instance_id, e.instance_generation, e.host_node_id, "
    "h.current_generation, h.generation_high_water "
    "FROM engine_instances AS e "
    "LEFT JOIN runtime_instance_heads AS h ON h.instance_id = e.instance_id "
    "WHERE e.instance_state = 'ready' "
    "ORDER BY e.instance_id, e.instance_generation"
)


def _stored_identity(
    row: Row,
) -> tuple[RuntimeIntent | None, ApprovedRuntimePlan | None, str | None]:
    document = row.get("request_document")
    if not isinstance(document, str):
        return None, None, "the prepare intent has no readable request document"
    try:
        prepared, plan, _creator = decode_record(document)
    except ValueError as error:
        return None, None, f"the stored runtime plan does not decode: {error}"
    return prepared.request, plan, None


def _decoded_receipt(document: object) -> VerifiedRuntimeReadiness | None:
    if not isinstance(document, str):
        return None
    try:
        return readiness_from_document(document)
    except ValueError:
        return None


def _voided_at_us(row: Row) -> int | None:
    value = row.get("readiness_voided_at_us")
    return None if value is None else int(value)


def _renew_command(row: Row) -> str:
    if row.get("renewal_seq") is not None:
        return MANAGED_RENEW_COMMAND
    document = row.get("observation_document")
    if isinstance(document, str):
        try:
            observation = decode_observation(document).observation
        except ValueError, TypeError, KeyError, RecursionError:
            pass
        else:
            if observation.native_runtime_evidence is not None:
                return MANAGED_RENEW_COMMAND
    return RENEW_COMMAND


def readiness_report(rows: Sequence[Row], *, now_us: int, warn_within_us: int) -> list[Row]:
    """Classify every ready instance from its stored receipt and one clock."""
    report: list[Row] = []
    for row in rows:
        request, plan, unreadable = _stored_identity(row)
        renew_command = _renew_command(row)
        try:
            document, _ = effective_readiness_document(row, request, plan, now_us=now_us)
        except ValueError, TypeError, KeyError, RecursionError:
            document = None
            unreadable = "the latest readiness renewal cannot be verified"
        receipt_for_void = _decoded_receipt(document)
        if receipt_for_void is not None and void_invalidates_receipt(
            voided_at_us=_voided_at_us(row), receipt_verified_at_us=receipt_for_void.verified_at_us
        ):
            report.append(
                {
                    "instance_id": row["instance_id"],
                    "instance_generation": int(row["instance_generation"]),
                    "target_node_id": row.get("host_node_id"),
                    "readiness_state": READINESS_INVALID,
                    "expires_at_us": None,
                    "remaining_seconds": None,
                    "reason": READINESS_VOID_REASON_GENERATION_MISMATCH,
                    "voided_at_us": _voided_at_us(row),
                    "remediation": (
                        "the node controller reported another generation after this receipt "
                        f"was signed, so the receipt is voided and admission answers 503 "
                        f"engine_state_mismatch; run {ADOPTION_COMMAND} or register the "
                        f"generation the node actually serves, then {renew_command}, and the "
                        "void stops applying to the new receipt (audit: "
                        f"{READINESS_VOID_TABLE})"
                    ),
                }
            )
            continue
        if unreadable is not None:
            verdict = ReadinessVerdict(READINESS_INVALID, None, None, unreadable)
        else:
            verdict = stored_readiness_verdict(
                document if isinstance(document, str) else None,
                request=request,
                plan=plan,
                now_us=now_us,
                warning_us=warn_within_us,
                freshness_us=DEFAULT_READINESS_FRESHNESS_US,
            )
        state = verdict.state
        reason = verdict.reason
        if verdict.expires_at_us is None or reason is not None:
            report.append(
                {
                    "instance_id": row["instance_id"],
                    "instance_generation": int(row["instance_generation"]),
                    "target_node_id": row.get("host_node_id"),
                    "readiness_state": state,
                    "expires_at_us": verdict.expires_at_us,
                    "remaining_seconds": None,
                    "reason": reason,
                    "remediation": (
                        "the ready instance has no usable readiness receipt; "
                        f"inspect the recorded evidence and run {renew_command}"
                    ),
                }
            )
            continue
        receipt = _decoded_receipt(document)
        assert receipt is not None
        remaining_us = verdict.expires_at_us - now_us
        observed_us = now_us - receipt.verified_at_us
        remediation: str | None = None
        if state == READINESS_EXPIRED:
            remediation = (
                "admission refuses this instance with 503 engine_not_ready; "
                f"run {renew_command} to re-sign the receipt"
            )
        elif state == READINESS_UNOBSERVED:
            remediation = (
                "admission refuses this instance with 503 engine_not_ready; no health "
                f"probe has re-signed the receipt inside "
                f"{DEFAULT_READINESS_FRESHNESS_US // 1_000_000} s, so run {renew_command} "
                "and check the renewal task (a failed probe names the engine)"
            )
        elif state == READINESS_EXPIRING:
            remediation = f"run {renew_command} before expires_at_us"
        report.append(
            {
                "instance_id": row["instance_id"],
                "instance_generation": int(row["instance_generation"]),
                "target_node_id": row.get("host_node_id"),
                "readiness_state": state,
                "expires_at_us": receipt.expires_at_us,
                "remaining_seconds": remaining_us // 1_000_000,
                "readiness_receipt_digest": readiness_receipt_digest(receipt),
                "observed_at_us": receipt.verified_at_us,
                "observed_seconds_ago": observed_us // 1_000_000,
                "remediation": remediation,
            }
        )
    return report


def with_node_generations(
    report: Sequence[Row],
    *,
    endpoint: ControllerEndpoint | None,
    read: Callable[..., NodeInstanceHead] | None = None,
    timeout_seconds: float = 5.0,
) -> list[Row]:
    """Downgrade every row whose generation the node never prepared (#1282)."""
    if endpoint is None:
        return list(report)
    reader = read_head if read is None else read
    checked: list[Row] = []
    for entry in report:
        node_id = entry.get("target_node_id")
        if not isinstance(node_id, str) or not node_id:
            checked.append(entry)
            continue
        try:
            head = reader(
                endpoint,
                node_id=node_id,
                instance_id=str(entry["instance_id"]),
                timeout_seconds=timeout_seconds,
            )
        except ControllerConsultationError as error:
            checked.append(
                {
                    **entry,
                    "readiness_state": READINESS_INVALID,
                    "expires_at_us": None,
                    "remaining_seconds": None,
                    "reason": error.code,
                    "remediation": (
                        f"the node controller could not be asked which generation it prepared "
                        f"({error.message}); fix {CONTROLLER_URL_VARIABLE} or the controller, "
                        "then re-run this report"
                    ),
                }
            )
            continue
        disagreement = generation_disagreement(
            int(entry["instance_generation"]), head, node_id=node_id
        )
        if disagreement is None:
            checked.append(entry)
            continue
        decision = decide_generation_adoption(
            int(entry["instance_generation"]), head, node_id=node_id
        )
        checked.append(
            {
                **entry,
                "readiness_state": READINESS_INVALID,
                "expires_at_us": None,
                "remaining_seconds": None,
                "reason": "instance_generation_mismatch",
                "remediation": disagreement,
                "adoption": {
                    "outcome": decision.outcome,
                    "code": decision.code,
                    "reason": decision.reason,
                    "ledger_generation": decision.ledger_generation,
                    "adopted_generation": decision.adopted_generation,
                    "previous_stop_evidence": decision.previous_stop_evidence,
                    "command": (
                        f"{ADOPTION_COMMAND} --instance {entry['instance_id']} "
                        f"--node {node_id} --engine-url <url>"
                    ),
                },
            }
        )
    return checked


def generation_agreement_rows(
    database_url: str, schema: str, *, connect_timeout_seconds: int = 5
) -> list[Row]:
    """One row per ready instance: the ledger's generation and the node's head."""
    connection = portable_connect(
        database_url, row_factory=dict_row, connect_timeout=connect_timeout_seconds
    )
    try:
        connection.read_only = True
        with connection.cursor() as cursor:
            cursor.execute("SELECT set_config('search_path', ?, true)", (schema + ",pg_catalog",))
            cursor.execute(GENERATION_AGREEMENT_QUERY)
            return [dict(row) for row in cursor.fetchall()]
    finally:
        connection.close()

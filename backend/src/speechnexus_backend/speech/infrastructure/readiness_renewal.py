"""Atomically extend managed speech readiness while preserving the first prepare."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any, Literal, cast

from speechnexus_contracts.validation import validate_profile

from speechnexus_backend.speech.domain.runtime_intents import (
    RuntimeHead,
    RuntimeHost,
    RuntimeIdentity,
    RuntimeIntent,
    RuntimeRecord,
    RuntimeRejectedError,
    digest,
    identifier,
    integer,
    runtime_timestamp_us,
)
from speechnexus_backend.speech.domain.runtime_observations import (
    DEFAULT_READINESS_FRESHNESS_US,
    VerifiedRuntimeReadiness,
)
from speechnexus_backend.speech.infrastructure.effective_readiness import (
    READINESS_PROJECTION_INSTANCE_QUERY,
    effective_readiness_document,
    readiness_receipt_digest,
)
from speechnexus_backend.speech.infrastructure.managed_gateway_readiness import (
    READINESS_PROOF_MAX_AGE_US,
    gateway_observation_matches,
    is_managed_readiness_pool,
)
from speechnexus_backend.speech.infrastructure.postgres_pool import SpeechPool
from speechnexus_backend.speech.infrastructure.readiness_renewal_schema import (
    READINESS_RENEWAL_COLUMNS,
)
from speechnexus_backend.speech.infrastructure.runtime_codec import _json, _sha
from speechnexus_backend.speech.infrastructure.runtime_observation_codec import (
    PreparedRuntimeObservation,
    decode_observation,
    prepare_observation,
    readiness_from_document,
    readiness_to_document,
)
from speechnexus_backend.speech.infrastructure.runtime_postgres import (
    _BudgetExpiredError,
    _DeadlineCursor,
)
from speechnexus_backend.speech.infrastructure.runtime_sql import (
    Row,
    RuntimeCursor,
    _changed,
    _head,
    _host,
    _instance,
    _one,
    _record,
    _rows,
    _verify_event,
)
from speechnexus_portable_sql.vendor import PoolClosed, PoolTimeout, TooManyRequests, psycopg

# Fits the portable TEXT column, including the canonical proof and all identities.
_MAX_RENEWAL_DOCUMENT_BYTES = 60_000
_SCHEDULED_RENEWAL_LEAD_US = 12 * 60 * 1_000_000


@dataclass(frozen=True, slots=True)
class RenewalIntent:
    identity: RuntimeIdentity
    renewal_id: str
    owner_id: str
    original_request_digest: str
    previous_receipt_digest: str

    def __post_init__(self) -> None:
        identifier(self.renewal_id)
        identifier(self.owner_id)
        digest(self.original_request_digest)
        digest(self.previous_receipt_digest)

    @property
    def key(self) -> tuple[str, str, str]:
        return self.identity.target_node_id, self.identity.intent_id, self.renewal_id

    def payload(self) -> dict[str, str]:
        return {
            "target_node_id": self.identity.target_node_id,
            "initial_prepare_intent_id": self.identity.intent_id,
            "renewal_id": self.renewal_id,
            "owner_id": self.owner_id,
            "original_request_digest": self.original_request_digest,
            "previous_receipt_digest": self.previous_receipt_digest,
        }


@dataclass(frozen=True, slots=True)
class ReadinessRenewal:
    sequence: int
    receipt: VerifiedRuntimeReadiness
    request_digest: str


@dataclass(frozen=True, slots=True)
class RenewalResult:
    outcome: Literal["committed", "replayed", "absent", "rejected", "commit_unknown"]
    renewal: ReadinessRenewal | None = None
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class _Proof:
    observation: PreparedRuntimeObservation = field(repr=False)
    served_model: str = field(repr=False)
    gateway: dict[str, Any] = field(repr=False)
    verified_at_us: int
    newest_at_us: int
    request_document: str = field(repr=False)
    request_digest: str


def _prepare(intent: RenewalIntent, node_document: str, gateway_document: str) -> _Proof:
    if len(node_document.encode()) + len(gateway_document.encode()) > _MAX_RENEWAL_DOCUMENT_BYTES:
        raise ValueError("oversized readiness proof")
    node = json.loads(node_document)
    gateway = json.loads(gateway_document)
    validate_profile("runtime", "RuntimeContinuityObservationResponse", node)
    original = prepare_observation(node["observation"])
    pool_id = original.observation.binding.pool_id
    profile = {
        "asr-batch": "AsrReadinessObservation",
        "tts-batch": "TtsReadinessObservation",
    }.get(pool_id, "RealtimeReadinessObservation")
    validate_profile("execution", profile, gateway)
    if original.observation.native_runtime_evidence is None or not isinstance(gateway, dict):
        raise ValueError("invalid readiness provenance")
    node_us = runtime_timestamp_us(node["verified_at"])
    gateway_us = runtime_timestamp_us(gateway["verified_at"])
    if node_us <= original.observation.updated_at_us:
        raise ValueError("invalid readiness proof time")
    document = _json(
        {"record_version": 1, "intent": intent.payload(), "node": node, "gateway": gateway}
    )
    if len(document.encode()) > _MAX_RENEWAL_DOCUMENT_BYTES:
        raise ValueError("oversized renewal document")
    return _Proof(
        original,
        node["served_model"],
        gateway,
        min(node_us, gateway_us),
        max(node_us, gateway_us),
        document,
        _sha(document),
    )


def _existing(
    cursor: RuntimeCursor, intent: RenewalIntent, request_digest: str | None = None
) -> ReadinessRenewal | None:
    rows = _rows(
        cursor,
        "SELECT renewal_seq, verified_at_us, request_digest, request_document, receipt_document "
        "FROM engine_readiness_renewals WHERE target_node_id = ? "
        "AND initial_prepare_intent_id = ? AND renewal_id = ?",
        intent.key,
    )
    if not rows:
        return None
    row = rows[0]
    raw = row["request_document"]
    if len(rows) != 1 or _sha(raw) != row["request_digest"]:
        raise RuntimeRejectedError("reconciliation_required")
    if json.loads(raw)["intent"] != intent.payload() or (
        request_digest is not None and row["request_digest"] != request_digest
    ):
        raise RuntimeRejectedError("intent_conflict")
    receipt = readiness_from_document(row["receipt_document"])
    if (
        receipt.verified_at_us != row["verified_at_us"]
        or receipt.evidence_digest != row["request_digest"]
    ):
        raise RuntimeRejectedError("reconciliation_required")
    integer(row["renewal_seq"], minimum=1)
    if readiness_to_document(receipt) != row["receipt_document"]:
        raise RuntimeRejectedError("reconciliation_required")
    return ReadinessRenewal(row["renewal_seq"], receipt, row["request_digest"])


def _prepare_record(
    cursor: RuntimeCursor,
    identity: RuntimeIdentity,
    *,
    lock: bool,
    expected_digest: str | None = None,
) -> RuntimeRecord:
    result = _record(
        _one(
            cursor,
            "SELECT * FROM runtime_instance_intents WHERE target_node_id = ? AND intent_id = ?"
            + (" FOR UPDATE" if lock else ""),
            (identity.target_node_id, identity.intent_id),
        )
    )
    if expected_digest is not None and result.request_digest != expected_digest:
        raise RuntimeRejectedError("intent_conflict")
    if (
        not is_managed_readiness_pool(result.request.binding.pool_id)
        or result.request.action != "prepare"
        or result.intent_state != "succeeded"
        or result.observation_document is None
        or result.readiness_document is None
    ):
        raise RuntimeRejectedError("reconciliation_required")
    return result


def _verify_proof(record: RuntimeRecord, proof: _Proof) -> None:
    request = record.request
    assert record.observation_document is not None
    original = decode_observation(record.observation_document)
    if original.semantic_document != proof.observation.semantic_document:
        raise RuntimeRejectedError("intent_conflict")
    if not gateway_observation_matches(request, proof.served_model, proof.gateway):
        raise RuntimeRejectedError("reconciliation_required")


@dataclass(frozen=True, slots=True)
class _RenewalTarget:
    pool: Row
    host: RuntimeHost
    head: RuntimeHead
    instance: Row


def _target(cursor: RuntimeCursor, request: RuntimeIntent, *, lock: bool) -> _RenewalTarget:
    binding = request.binding
    suffix = " FOR UPDATE" if lock else ""
    pool = _one(
        cursor, "SELECT * FROM resource_pools WHERE pool_id = ?" + suffix, (binding.pool_id,)
    )
    # Every other writer uses the same pool → host → generation head → instance → intent order.
    host = _host(
        _one(
            cursor,
            "SELECT * FROM host_nodes WHERE host_node_id = ?" + suffix,
            (binding.target_node_id,),
        )
    )
    head = _head(
        _one(
            cursor,
            "SELECT * FROM runtime_instance_heads WHERE instance_id = ?" + suffix,
            (request.instance_id,),
        )
    )
    instance = _one(
        cursor,
        "SELECT * FROM engine_instances WHERE instance_id = ? AND instance_generation = ?" + suffix,
        (request.instance_id, request.instance_generation),
    )
    return _RenewalTarget(pool, host, head, instance)


def _current_receipt(
    cursor: RuntimeCursor, record: RuntimeRecord
) -> tuple[Row, VerifiedRuntimeReadiness]:
    request = record.request
    current = _one(
        cursor,
        READINESS_PROJECTION_INSTANCE_QUERY,
        (request.instance_id, request.instance_generation),
    )
    current_document, _ = effective_readiness_document(current, request, record.approved_plan)
    if current_document is None:
        raise RuntimeRejectedError("reconciliation_required")
    return current, readiness_from_document(current_document)


def _require_current_authority(
    target: _RenewalTarget, record: RuntimeRecord, current: Row, *, owner_id: str, now: int
) -> int:
    request = record.request
    pool, host, head = target.pool, target.host, target.head
    instance = _instance(target.instance, record)
    if (
        pool["pool_state"] != "active"
        or pool["owner_state"] != "active"
        or pool["owner_id"] != owner_id
        or pool["fencing_token"] != request.fencing_token
        or pool["owner_expires_at_us"] <= now
    ):
        raise RuntimeRejectedError("stale_fencing_token")
    if (
        head.current_generation != request.instance_generation
        or head.prepare_intent_id != request.intent_id
        or head.stop_intent_id is not None
        or instance.last_fencing_token != request.fencing_token
        or host.node_state != "active"
        or host.topology_digest != record.approved_plan.topology_digest
        or instance.instance_state != "ready"
        or instance.base_budget_kind != "steady"
        or instance.stopped_at_us is not None
        or current["readiness_voided_at_us"] is not None
        or instance.ready_at_us is None
    ):
        raise RuntimeRejectedError("reconciliation_required")
    return instance.ready_at_us


def _renew(
    cursor: RuntimeCursor, intent: RenewalIntent, proof: _Proof, clock: Callable[[], int]
) -> RenewalResult:
    original = _prepare_record(
        cursor, intent.identity, lock=False, expected_digest=intent.original_request_digest
    )
    request = original.request
    target = _target(cursor, request, lock=True)
    record = _prepare_record(
        cursor, intent.identity, lock=True, expected_digest=intent.original_request_digest
    )
    # A concurrent identical command can win while we wait on the authority locks.
    replay = _existing(cursor, intent, proof.request_digest)
    if replay is not None:
        return RenewalResult("replayed", replay)
    _verify_event(cursor, record)
    _verify_proof(record, proof)
    current, previous = _current_receipt(cursor, record)
    if readiness_receipt_digest(previous) != intent.previous_receipt_digest:
        raise RuntimeRejectedError("version_conflict")
    now = clock()
    ready_at_us = _require_current_authority(
        target, record, current, owner_id=intent.owner_id, now=now
    )
    expires_at_us = proof.verified_at_us + DEFAULT_READINESS_FRESHNESS_US
    if not (
        max(previous.verified_at_us, ready_at_us)
        < proof.verified_at_us
        <= proof.newest_at_us
        <= now
        and now - proof.verified_at_us <= READINESS_PROOF_MAX_AGE_US
        and expires_at_us > previous.expires_at_us
    ):
        raise RuntimeRejectedError("reconciliation_required")
    receipt = replace(
        previous,
        verified_at_us=proof.verified_at_us,
        expires_at_us=expires_at_us,
        evidence_digest=proof.request_digest,
    )
    sequence = (current["renewal_seq"] or 0) + 1
    integer(sequence, minimum=1)
    values = {
        "target_node_id": intent.identity.target_node_id,
        "initial_prepare_intent_id": intent.identity.intent_id,
        "renewal_id": intent.renewal_id,
        "instance_id": request.instance_id,
        "instance_generation": request.instance_generation,
        "renewal_seq": sequence,
        "previous_receipt_digest": intent.previous_receipt_digest,
        "request_digest": proof.request_digest,
        "request_document": proof.request_document,
        "receipt_document": readiness_to_document(receipt),
        "verified_at_us": receipt.verified_at_us,
    }
    # The insert consumes the migration's column order, including when the
    # deployment grants the dedicated writer INSERT on those columns only.
    _changed(
        cursor,
        "INSERT INTO engine_readiness_renewals VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        tuple(values[name] for name in READINESS_RENEWAL_COLUMNS),
    )
    after_insert = clock()
    if after_insert >= target.pool["owner_expires_at_us"]:
        raise RuntimeRejectedError("stale_fencing_token")
    if after_insert < now or after_insert - proof.verified_at_us > READINESS_PROOF_MAX_AGE_US:
        raise RuntimeRejectedError("reconciliation_required")
    return RenewalResult("committed", ReadinessRenewal(sequence, receipt, proof.request_digest))


class PostgresReadinessRenewals:
    """Use a distinct app-side role and recover by the immutable renewal identity."""

    def __init__(self, pool: SpeechPool, *, timeout_seconds: float = 3) -> None:
        if not 0 < timeout_seconds <= 30:
            raise ValueError("Readiness renewal requires a bounded transaction")
        self._pool = pool
        self._timeout = timeout_seconds

    def scheduled_intent(
        self, *, target_node_id: str, instance_id: str, pool_id: str
    ) -> tuple[RenewalIntent | None, VerifiedRuntimeReadiness]:
        """Read one consistent tip before probing. The append rechecks it under locks."""
        identifier(target_node_id)
        identifier(instance_id)
        if not is_managed_readiness_pool(pool_id):
            raise ValueError("The scheduled lane has no managed readiness proof")
        deadline = time.monotonic() + self._timeout
        try:
            with self._pool.connection(timeout=self._timeout) as connection:
                connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                with connection.cursor() as raw:
                    cursor = _DeadlineCursor(cast(RuntimeCursor, raw), deadline)
                    head = _head(
                        _one(
                            cursor,
                            "SELECT * FROM runtime_instance_heads WHERE instance_id = ?",
                            (instance_id,),
                        )
                    )
                    if head.prepare_intent_id is None or head.stop_intent_id is not None:
                        raise RuntimeRejectedError("reconciliation_required")
                    identity = RuntimeIdentity(target_node_id, head.prepare_intent_id)
                    record = _prepare_record(cursor, identity, lock=False)
                    request = record.request
                    if request.instance_id != instance_id or request.binding.pool_id != pool_id:
                        raise RuntimeRejectedError("reconciliation_required")
                    target = _target(cursor, request, lock=False)
                    _verify_event(cursor, record)
                    current, previous = _current_receipt(cursor, record)
                    now = cursor.clock()
                    owner_id = target.pool["owner_id"]
                    _require_current_authority(target, record, current, owner_id=owner_id, now=now)
                    identifier(owner_id)
                    if previous.verified_at_us > now or time.monotonic() >= deadline:
                        raise RuntimeRejectedError("reconciliation_required")
        except _BudgetExpiredError, ValueError, TypeError, KeyError:
            raise RuntimeRejectedError("reconciliation_required") from None
        if previous.expires_at_us > now + _SCHEDULED_RENEWAL_LEAD_US:
            return None, previous
        predecessor = readiness_receipt_digest(previous)
        return (
            RenewalIntent(
                identity,
                "scheduled-" + predecessor.removeprefix("sha256:"),
                owner_id,
                record.request_digest,
                predecessor,
            ),
            previous,
        )

    def query(self, intent: RenewalIntent, *, request_digest: str | None = None) -> RenewalResult:
        if request_digest is not None:
            digest(request_digest)
        return self._run(intent, None, request_digest)

    def commit(
        self, intent: RenewalIntent, *, node_document: str, gateway_document: str
    ) -> RenewalResult:
        try:
            proof = _prepare(intent, node_document, gateway_document)
        except ValueError, TypeError, KeyError, RecursionError:
            return RenewalResult("rejected", error_code="invalid_runtime_request")
        result = self._run(intent, proof, proof.request_digest)
        if result.outcome == "commit_unknown":
            recovered = self.query(intent, request_digest=proof.request_digest)
            # A currently absent row does not prove an unacknowledged commit rolled back.
            if recovered.outcome == "replayed" or recovered.error_code == "intent_conflict":
                return recovered
        return result

    def _run(
        self, intent: RenewalIntent, proof: _Proof | None, request_digest: str | None
    ) -> RenewalResult:
        deadline = time.monotonic() + self._timeout
        try:
            with self._pool.connection(timeout=self._timeout) as connection:
                if proof is None:
                    connection.execute("SET TRANSACTION READ ONLY")
                with connection.cursor() as raw:
                    cursor = _DeadlineCursor(cast(RuntimeCursor, raw), deadline)
                    current = _existing(cursor, intent, request_digest)
                    if current is not None:
                        result = RenewalResult("replayed", current)
                    elif proof is None:
                        result = RenewalResult("absent")
                    else:
                        result = _renew(cursor, intent, proof, cursor.clock)
                    if time.monotonic() >= deadline:
                        raise _BudgetExpiredError
            return result
        except RuntimeRejectedError as error:
            return RenewalResult("rejected", error_code=error.code)
        except psycopg.errors.UniqueViolation:
            return RenewalResult("commit_unknown", error_code="reconciliation_required")
        except psycopg.OperationalError, psycopg.InterfaceError:
            return RenewalResult("commit_unknown", error_code="reconciliation_required")
        except (
            PoolClosed,
            PoolTimeout,
            TooManyRequests,
            _BudgetExpiredError,
            psycopg.Error,
            ValueError,
            TypeError,
            KeyError,
        ):
            return RenewalResult("rejected", error_code="reconciliation_required")

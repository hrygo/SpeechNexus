"""A bounded, audited amendment of an already running single-slot generation."""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass
from typing import Literal, cast

from speechnexus_backend.speech.domain.capacity import CapacityExceededError, reserve_resources
from speechnexus_backend.speech.domain.owners import MAX_VERSION
from speechnexus_backend.speech.domain.runtime_intents import (
    RuntimeCapacityBudget,
    RuntimeIdentity,
    RuntimeRejectedError,
    digest,
    identifier,
    integer,
)
from speechnexus_backend.speech.infrastructure.managed_gateway_readiness import (
    READINESS_PROOF_MAX_AGE_US,
)
from speechnexus_backend.speech.infrastructure.postgres_pool import SpeechPool
from speechnexus_backend.speech.infrastructure.readiness_renewal import (
    _current_receipt,
    _prepare_record,
    _require_current_authority,
    _target,
)
from speechnexus_backend.speech.infrastructure.readiness_renewal_grants import (
    readiness_renewal_reader_grant,
)
from speechnexus_backend.speech.infrastructure.readiness_void_schema import READINESS_VOID_TABLE
from speechnexus_backend.speech.infrastructure.runtime_codec import _json, _sha
from speechnexus_backend.speech.infrastructure.runtime_observation_codec import decode_observation
from speechnexus_backend.speech.infrastructure.runtime_postgres import (
    _BudgetExpiredError,
    _DeadlineCursor,
)
from speechnexus_backend.speech.infrastructure.runtime_sql import (
    RuntimeCursor,
    _changed,
    _instance,
    _rows,
    _verify_event,
    runtime_intent_read_grants,
)
from speechnexus_backend.speech.infrastructure.statement_privileges import (
    assigned_columns,
    column_privilege,
    inserted_columns,
)
from speechnexus_portable_sql.vendor import PoolClosed, PoolTimeout, TooManyRequests, psycopg

_INSERT = (
    "INSERT INTO runtime_budget_revisions (revision_id, instance_id, instance_generation, "
    "target_node_id, prepare_intent_id, previous_revision_id, "
    "steady_unified_physical_memory_bytes, steady_cpu_decode_millicores, "
    "per_slot_unified_physical_memory_bytes, per_slot_cpu_decode_millicores, "
    "request_digest, request_document, previous_budget_document) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_UPDATE_HOST = (
    "UPDATE host_nodes SET held_unified_physical_memory_bytes = ?, "
    "held_cpu_decode_millicores = ?, version = version + 1 WHERE host_node_id = ? AND version = ?"
)
_UPDATE_INSTANCE = (
    "UPDATE engine_instances SET steady_unified_physical_memory_bytes = ?, "
    "steady_cpu_decode_millicores = ?, per_slot_unified_physical_memory_bytes = ?, "
    "per_slot_cpu_decode_millicores = ?, budget_revision_id = ?, version = version + 1 "
    "WHERE instance_id = ? AND instance_generation = ? AND version = ?"
)


def runtime_budget_amendment_grants(schema: str, role: str) -> tuple[str, ...]:
    return (
        *runtime_intent_read_grants(schema, role),
        readiness_renewal_reader_grant(schema, role),
        column_privilege(
            schema,
            role,
            "SELECT",
            READINESS_VOID_TABLE,
            ("instance_id", "instance_generation", "voided_at_us"),
        ),
        column_privilege(schema, role, "UPDATE", "resource_pools", ("version",)),
        column_privilege(schema, role, "UPDATE", "runtime_instance_heads", ("version",)),
        column_privilege(schema, role, "UPDATE", "runtime_instance_intents", ("version",)),
        column_privilege(schema, role, "UPDATE", "host_nodes", assigned_columns(_UPDATE_HOST)),
        column_privilege(
            schema, role, "UPDATE", "engine_instances", assigned_columns(_UPDATE_INSTANCE)
        ),
        column_privilege(
            schema,
            role,
            "SELECT",
            "runtime_budget_revisions",
            ("revision_id", "request_digest", "request_document"),
        ),
        column_privilege(
            schema,
            role,
            "INSERT",
            "runtime_budget_revisions",
            inserted_columns(_INSERT),
        ),
    )


@dataclass(frozen=True, slots=True)
class BudgetAmendment:
    revision_id: str
    identity: RuntimeIdentity
    original_request_digest: str
    owner_id: str
    expected_instance_version: int
    budget: RuntimeCapacityBudget

    def __post_init__(self) -> None:
        identifier(self.revision_id)
        identifier(self.owner_id)
        digest(self.original_request_digest)
        integer(self.expected_instance_version, minimum=1, maximum=MAX_VERSION)


@dataclass(frozen=True, slots=True)
class BudgetProcessIdentity:
    pod_uid: str
    container_id: str
    started_at_us: int

    def __post_init__(self) -> None:
        identifier(self.pod_uid)
        if not isinstance(self.container_id, str) or not 1 <= len(self.container_id) <= 144:
            raise ValueError("The original container ID is required")
        integer(self.started_at_us, minimum=1)


@dataclass(frozen=True, slots=True)
class NativeBudgetObservation:
    original_observation_digest: str
    expected: BudgetProcessIdentity
    observed: BudgetProcessIdentity
    memory_max_bytes: int
    cpu_max_millicores: int
    verified_at_us: int

    def __post_init__(self) -> None:
        digest(self.original_observation_digest)
        integer(self.memory_max_bytes, minimum=1)
        integer(self.cpu_max_millicores, minimum=1)
        integer(self.verified_at_us, minimum=self.observed.started_at_us)


@dataclass(frozen=True, slots=True)
class BudgetAmendmentResult:
    outcome: Literal["committed", "replayed", "rejected", "absent", "commit_unknown"]
    error_code: str | None = None


def _existing(cursor: RuntimeCursor, revision_id: str, request_digest: str) -> bool:
    entries = _rows(
        cursor,
        "SELECT request_digest, request_document FROM runtime_budget_revisions "
        "WHERE revision_id = ?",
        (revision_id,),
    )
    if not entries:
        return False
    (row,) = entries
    if _sha(row["request_document"]) != row["request_digest"]:
        raise RuntimeRejectedError("reconciliation_required")
    if row["request_digest"] != request_digest:
        raise RuntimeRejectedError("intent_conflict")
    return True


def _amend(
    cursor: _DeadlineCursor,
    amendment: BudgetAmendment,
    observation: NativeBudgetObservation,
    document: str,
    request_digest: str,
) -> BudgetAmendmentResult:
    original = _prepare_record(
        cursor, amendment.identity, lock=False, expected_digest=amendment.original_request_digest
    )
    target = _target(cursor, original.request, lock=True)
    record = _prepare_record(
        cursor, amendment.identity, lock=True, expected_digest=amendment.original_request_digest
    )
    if _existing(cursor, amendment.revision_id, request_digest):
        return BudgetAmendmentResult("replayed")
    _verify_event(cursor, record)
    current, receipt = _current_receipt(cursor, record)
    now = cursor.clock()
    _require_current_authority(target, record, current, owner_id=amendment.owner_id, now=now)
    instance = _instance(target.instance, record)
    if instance.version != amendment.expected_instance_version:
        raise RuntimeRejectedError("version_conflict")
    assert record.observation_document is not None
    original_observation = decode_observation(record.observation_document)
    native = original_observation.observation.native_runtime_evidence
    if (
        native is None
        or observation.expected != observation.observed
        or observation.original_observation_digest != _sha(original_observation.semantic_document)
        or observation.expected.started_at_us > native.observed_at_us
        or not native.observed_at_us <= observation.verified_at_us <= now < receipt.expires_at_us
        or now - observation.verified_at_us > READINESS_PROOF_MAX_AGE_US
        or instance.quarantined_slots
    ):
        raise RuntimeRejectedError("reconciliation_required")
    previous, budget = instance.capacity_budget, amendment.budget
    budget.require_within(instance.plan)
    limit = budget.steady.add(budget.per_slot)
    if (
        observation.memory_max_bytes > limit.unified_physical_memory_bytes
        or observation.cpu_max_millicores > limit.cpu_decode_millicores
    ):
        raise RuntimeRejectedError("capacity_exhausted")
    host = target.host
    held = reserve_resources(
        capacity=host.capacity,
        held=host.held.subtract(previous.steady),
        quarantined=host.quarantined,
        requested=budget.steady,
    )
    integer(host.version + 1, minimum=1, maximum=MAX_VERSION)
    integer(instance.version + 1, minimum=1, maximum=MAX_VERSION)
    resources = (
        budget.steady.unified_physical_memory_bytes,
        budget.steady.cpu_decode_millicores,
        budget.per_slot.unified_physical_memory_bytes,
        budget.per_slot.cpu_decode_millicores,
    )
    _changed(
        cursor,
        _INSERT,
        (
            amendment.revision_id,
            instance.instance_id,
            instance.instance_generation,
            record.identity.target_node_id,
            record.identity.intent_id,
            target.instance["budget_revision_id"],
            *resources,
            request_digest,
            document,
            _json(asdict(previous)),
        ),
    )
    _changed(
        cursor,
        _UPDATE_HOST,
        (
            held.unified_physical_memory_bytes,
            held.cpu_decode_millicores,
            host.node_id,
            host.version,
        ),
    )
    _changed(
        cursor,
        _UPDATE_INSTANCE,
        (
            *resources,
            amendment.revision_id,
            instance.instance_id,
            instance.instance_generation,
            instance.version,
        ),
    )
    after = cursor.clock()
    if after >= target.pool["owner_expires_at_us"]:
        raise RuntimeRejectedError("stale_fencing_token")
    if (
        after >= receipt.expires_at_us
        or after - observation.verified_at_us > READINESS_PROOF_MAX_AGE_US
    ):
        raise RuntimeRejectedError("reconciliation_required")
    return BudgetAmendmentResult("committed")


class PostgresRuntimeBudgetAmendments:
    def __init__(self, pool: SpeechPool) -> None:
        self._pool = pool

    def commit(
        self, amendment: BudgetAmendment, observation: NativeBudgetObservation
    ) -> BudgetAmendmentResult:
        result = self._run(amendment, observation, query_only=False)
        if result.outcome == "commit_unknown":
            known = self.query(amendment, observation)
            if known.outcome == "replayed" or known.error_code == "intent_conflict":
                return known
        return result

    def query(
        self, amendment: BudgetAmendment, observation: NativeBudgetObservation
    ) -> BudgetAmendmentResult:
        return self._run(amendment, observation, query_only=True)

    def _run(
        self, amendment: BudgetAmendment, observation: NativeBudgetObservation, *, query_only: bool
    ) -> BudgetAmendmentResult:
        document = _json(
            {"amendment": asdict(amendment), "native_observation": asdict(observation)}
        )
        request_digest = _sha(document)
        deadline = time.monotonic() + 3
        try:
            with self._pool.connection(timeout=3) as connection:
                if query_only:
                    connection.execute("SET TRANSACTION READ ONLY")
                with connection.cursor() as raw:
                    cursor = _DeadlineCursor(cast(RuntimeCursor, raw), deadline)
                    if _existing(cursor, amendment.revision_id, request_digest):
                        result = BudgetAmendmentResult("replayed")
                    elif query_only:
                        result = BudgetAmendmentResult("absent")
                    else:
                        result = _amend(cursor, amendment, observation, document, request_digest)
            return result
        except RuntimeRejectedError as error:
            return BudgetAmendmentResult("rejected", error.code)
        except CapacityExceededError:
            return BudgetAmendmentResult("rejected", "capacity_exhausted")
        except psycopg.OperationalError, psycopg.InterfaceError, psycopg.errors.UniqueViolation:
            return BudgetAmendmentResult("commit_unknown", "reconciliation_required")
        except (
            PoolClosed,
            PoolTimeout,
            TooManyRequests,
            _BudgetExpiredError,
            psycopg.Error,
            ValueError,
        ):
            return BudgetAmendmentResult("rejected", "reconciliation_required")

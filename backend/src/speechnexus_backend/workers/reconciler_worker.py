"""Two-replica fenced reconciler daemon backed by ``speech.reconciler_leases`` (WS-4 S2.4).

Replaces the six application-plane CronJobs (``engine-readiness-renew``,
``engine-readiness``, ``lease-reconciler``, ``job-cancellation``, ``runtime-check``,
and the retired ``endpoint-generation-check``) with a 2-replica long-running daemon
elected via ``reconciler_leases`` (Level 0 lock) and fenced before ``COMMIT`` by the
dedicated ADR 0016 §7.1 time-and-authority probe connection.

Global lock hierarchy:
``Level 0: speech.reconciler_leases`` (touched only by ``speechnexus-reconciler``) ->
``Level 1: speech.coordination_keyed_locks`` (ascending ``bucket_no``) ->
``Level 2: business lease / readiness / cancellation rows``.

Four-step fenced write protocol on the leader replica:
1. Pre-reserve the dedicated 1:1 probe slot on ``time_probe_pool`` (``max_size=1``,
   paired ``1:1`` with ``write_mux`` ``max_size=1``) before opening any write
   transaction; fail immediately with ``ProbeUnavailableError`` if unavailable.
2. Open the Level 0 write transaction (``statement_timeout = 10000ms``) as
   ``sn_reconciler_lease`` and acquire
   ``SELECT owner_id, lease_until, fencing_token, version FROM reconciler_leases
   WHERE lease_key = 'reconciler_leader' FOR UPDATE``, asserting
   ``owner_id == self.owner_id`` and ``fencing_token == self.fencing_token``.
3. Execute all Level 1 / Level 2 lock-waiting DML without committing yet.
4. After all lock-waiting DML completes and before ``COMMIT``, execute the full
   ADR 0016 §7.1 ``AuthorityProbe.read()`` on the dedicated probe connection to read
   post-lock ``(CURRENT_TIMESTAMP, schema_rev, schema_fingerprint, authority_epoch)``.
   Assert ``lease_until > t_probe`` and baseline ``schema_rev`` / ``schema_fingerprint``
   / ``authority_epoch`` parity. On expiry, epoch/fingerprint drift, or probe failure,
   actively ``ROLLBACK`` all uncommitted DML and step down to standby. On
   ``CommitUnknownError``, never retry blindly; step down immediately and re-observe.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import socket
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final, TextIO, cast

from pydantic import AnyHttpUrl, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from speechnexus_backend.runtimes.batch_privilege_verifier import load_role_grants_manifest
from speechnexus_backend.runtimes.environment import (
    PLANES,
    refuse_unrecognised_prefixed_environment,
)
from speechnexus_backend.runtimes.job_cancellation_runtime import (
    JobCancellationRuntime,
    JobCancellationSettings,
)
from speechnexus_backend.runtimes.quarantine_release_runtime import verify_quarantine_release_role
from speechnexus_backend.speech.application.lease_reconciliation import DEFAULT_SWEEP, MAX_SWEEP
from speechnexus_backend.speech.application.runtime_invariants import (
    ControllerConsultationError,
    ControllerEndpoint,
    EngineProbe,
    RegistrationError,
    check_engine_reachability,
    check_generation_agreement,
    evaluate_abandoned_judgments,
    evaluate_quarantine,
    evaluate_unsettled_leases,
    generation_disagreement,
    probe_engine,
    probe_evidence_document,
    read_head,
)
from speechnexus_backend.speech.domain.gateway_origin import require_safe_gateway_origin
from speechnexus_backend.speech.domain.lease_release import ReleaseLease
from speechnexus_backend.speech.domain.leases import LeaseRejectedError
from speechnexus_backend.speech.domain.runtime_observations import VerifiedRuntimeReadiness
from speechnexus_backend.speech.infrastructure.effective_readiness import (
    READINESS_PROJECTION_QUERY,
)
from speechnexus_backend.speech.infrastructure.job_cancellation_reconciliation_postgres import (
    abandoned_judgments,
)
from speechnexus_backend.speech.infrastructure.lease_reconciliation_sql import candidate_rows
from speechnexus_backend.speech.infrastructure.lease_release_sql import release_in_transaction
from speechnexus_backend.speech.infrastructure.leases_sql import LeaseCursor
from speechnexus_backend.speech.infrastructure.postgres_pool import speech_pool
from speechnexus_backend.speech.infrastructure.quarantine_release_postgres import (
    quarantined_attempt_count,
    quarantined_leases,
)
from speechnexus_backend.speech.infrastructure.readiness_inspection import (
    generation_agreement_rows,
    readiness_report,
)
from speechnexus_backend.speech.infrastructure.readiness_void_schema import (
    READINESS_VOID_REASON_GENERATION_MISMATCH,
    READINESS_VOID_SOURCE_RENEWAL,
)
from speechnexus_backend.speech.infrastructure.reconciler_lease_schema import (
    RECONCILER_LEADER_LEASE_KEY,
)
from speechnexus_backend.speech.infrastructure.runtime_codec import decode_record
from speechnexus_backend.speech.infrastructure.runtime_observation_codec import (
    decode_observation,
    readiness_from_document,
    readiness_to_document,
    validate_stored_readiness,
)
from speechnexus_portable_sql import (
    CommitUnknownError,
    PortableSqlError,
    PsycopgRoleScopedPool,
    RoleScopedTransaction,
    create_role_scoped_pool,
)
from speechnexus_portable_sql.clock import ClockReader
from speechnexus_portable_sql.clock import now_us as now_us_for
from speechnexus_portable_sql.psycopg_driver import PortableConnection
from speechnexus_portable_sql.psycopg_driver import connect as portable_connect
from speechnexus_portable_sql.schema import (
    AuthorityMismatchError,
    AuthorityProbe,
    AuthoritySnapshot,
    ProbeUnavailableError,
    require_authority,
)
from speechnexus_portable_sql.transaction import insert_if_absent
from speechnexus_portable_sql.vendor import dict_row

_LOG = logging.getLogger(__name__)

RECONCILER_LEASE_ROLE: Final = "sn_reconciler_lease"
DEFAULT_SCHEMA: Final = "speech"
DEFAULT_PORT: Final = 8081
DEFAULT_LEASE_TTL_SECONDS: Final = 30.0
DEFAULT_RENEW_INTERVAL_SECONDS: Final = 10.0
DEFAULT_STATEMENT_TIMEOUT_MS: Final = 10_000
DEFAULT_READINESS_TTL_SECONDS: Final = 86_400

LOOP_READINESS_RENEW: Final = "readiness_renew"
LOOP_LEASE_RECONCILE: Final = "lease_reconcile"
LOOP_CANCELLATION_RECONCILE: Final = "cancellation_reconcile"
LOOP_RUNTIME_AUDIT: Final = "runtime_audit"

_SELECT_LEADER_FOR_UPDATE_SQL: Final = (
    "SELECT owner_id, lease_until, fencing_token, version "
    "FROM reconciler_leases WHERE lease_key = ? FOR UPDATE"
)
_INSERT_LEADER_LEASE_SQL: Final = (
    "INSERT INTO reconciler_leases "
    "(lease_key, owner_id, lease_until, fencing_token, version) "
    "VALUES (?, ?, ?, ?, ?)"
)
_RENEW_LEADER_LEASE_SQL: Final = (
    "UPDATE reconciler_leases "
    "SET lease_until = ?, version = version + 1 "
    "WHERE lease_key = ? AND owner_id = ? AND fencing_token = ? AND version = ?"
)
_TAKEOVER_LEADER_LEASE_SQL: Final = (
    "UPDATE reconciler_leases "
    "SET owner_id = ?, lease_until = ?, fencing_token = ?, version = version + 1 "
    "WHERE lease_key = ? AND version = ?"
)

_READY_INSTANCES_FOR_RENEWAL_SQL: Final = (
    "SELECT e.instance_id, e.instance_generation, e.host_node_id, e.pool_id, "
    "h.current_prepare_intent_id, i.request_document, i.observation_document, "
    "i.readiness_document, p.fencing_token AS pool_fencing_token "
    "FROM engine_instances AS e "
    "JOIN runtime_instance_heads AS h "
    "ON h.instance_id = e.instance_id AND h.current_generation = e.instance_generation "
    "JOIN runtime_instance_intents AS i "
    "ON i.target_node_id = e.host_node_id AND i.intent_id = h.current_prepare_intent_id "
    "JOIN resource_pools AS p ON p.pool_id = e.pool_id "
    "WHERE e.instance_state = 'ready' "
    "AND h.current_stop_intent_id IS NULL "
    "AND i.intent_state = 'succeeded' "
    "ORDER BY e.instance_id"
)
_LOCK_HEAD_FOR_RENEWAL_SQL: Final = (
    "SELECT current_generation, current_prepare_intent_id, current_stop_intent_id "
    "FROM runtime_instance_heads WHERE instance_id = ? FOR UPDATE"
)
_LOCK_INSTANCE_FOR_RENEWAL_SQL: Final = (
    "SELECT instance_id, instance_generation, host_node_id, pool_id, instance_state, "
    "last_fencing_token, version "
    "FROM engine_instances WHERE instance_id = ? AND instance_generation = ? FOR UPDATE"
)
_LOCK_INTENT_FOR_RENEWAL_SQL: Final = (
    "SELECT request_document, observation_document, readiness_document, intent_state, version "
    "FROM runtime_instance_intents WHERE target_node_id = ? AND intent_id = ? FOR UPDATE"
)
_LOCK_POOL_FOR_RENEWAL_SQL: Final = (
    "SELECT fencing_token FROM resource_pools WHERE pool_id = ? FOR UPDATE"
)
_UPDATE_INTENT_READINESS_SQL: Final = (
    "UPDATE runtime_instance_intents "
    "SET readiness_document = ?, updated_at_us = ?, version = version + 1 "
    "WHERE target_node_id = ? AND intent_id = ? AND version = ?"
)
_UPDATE_INSTANCE_READY_AT_SQL: Final = (
    "UPDATE engine_instances "
    "SET ready_at_us = ?, version = version + 1 "
    "WHERE instance_id = ? AND instance_generation = ? AND version = ?"
)
_INSERT_READINESS_VOID_SQL: Final = (
    "INSERT INTO runtime_readiness_voids "
    "(instance_id, instance_generation, observed_generation, reason_code, "
    "source, voided_at_us, detail) "
    "VALUES (?, ?, ?, ?, ?, ?, ?)"
)
_AUDIT_READINESS_QUERY_SQL: Final = (
    READINESS_PROJECTION_QUERY
    + " WHERE e.instance_state = 'ready' ORDER BY e.instance_id, e.instance_generation"
)


class FencedWriteAbortedError(RuntimeError):
    """A fenced write rolled back and stepped down before COMMIT."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


class ReconcilerLeaseExpiredError(FencedWriteAbortedError):
    """Post-lock §7.1 time probe detected ``lease_until <= t_probe`` before COMMIT."""

    def __init__(self, message: str) -> None:
        super().__init__("lease_expired_before_commit", message)


def _as_utc(instant: datetime) -> datetime:
    return instant.replace(tzinfo=UTC) if instant.tzinfo is None else instant.astimezone(UTC)


def _default_owner_id() -> str:
    host = os.environ.get("HOSTNAME") or socket.gethostname() or "reconciler"
    cleaned = "".join(ch if ch.isalnum() or ch in "-_." else "-" for ch in host)[:80]
    return f"{cleaned}-{uuid.uuid4().hex[:8]}"


class ReconcilerWorkerSettings(BaseSettings):
    """Configuration surface for the 2-replica ``speechnexus-reconciler`` daemon."""

    model_config = SettingsConfigDict(
        env_file=None,
        extra="ignore",
        populate_by_name=True,
        hide_input_in_errors=True,
        frozen=True,
    )

    mux_database_url: SecretStr = Field(
        validation_alias="SPEECHNEXUS_RECONCILER_MUX_DATABASE_URL",
        min_length=1,
        repr=False,
    )
    time_probe_database_url: SecretStr | None = Field(
        default=None,
        validation_alias="SPEECHNEXUS_RECONCILER_TIME_PROBE_DATABASE_URL",
        repr=False,
    )
    database_schema: str = Field(
        default=DEFAULT_SCHEMA,
        validation_alias="SPEECHNEXUS_DATABASE_SCHEMA",
        pattern=r"^[a-z][a-z0-9_]{2,62}$",
    )
    owner_id: str = Field(
        default_factory=_default_owner_id,
        validation_alias="SPEECHNEXUS_RECONCILER_OWNER_ID",
        min_length=1,
        max_length=128,
    )
    host: str = Field(
        default="0.0.0.0",
        validation_alias="SPEECHNEXUS_RECONCILER_HOST",
        min_length=1,
    )
    port: int = Field(
        default=DEFAULT_PORT,
        validation_alias="SPEECHNEXUS_RECONCILER_PORT",
        ge=0,
        le=65535,
    )
    lease_ttl_seconds: float = Field(
        default=DEFAULT_LEASE_TTL_SECONDS,
        validation_alias="SPEECHNEXUS_RECONCILER_LEASE_TTL_SECONDS",
        gt=1.0,
        le=300.0,
        allow_inf_nan=False,
    )
    renew_interval_seconds: float = Field(
        default=DEFAULT_RENEW_INTERVAL_SECONDS,
        validation_alias="SPEECHNEXUS_RECONCILER_RENEW_INTERVAL_SECONDS",
        gt=0.2,
        le=120.0,
        allow_inf_nan=False,
    )
    statement_timeout_ms: int = Field(
        default=DEFAULT_STATEMENT_TIMEOUT_MS,
        validation_alias="SPEECHNEXUS_RECONCILER_STATEMENT_TIMEOUT_MS",
        ge=500,
        le=60_000,
    )
    readiness_renew_enabled: bool = Field(
        default=True,
        validation_alias="SPEECHNEXUS_RECONCILER_READINESS_RENEW_ENABLED",
    )
    readiness_renew_interval_seconds: float = Field(
        default=60.0,
        validation_alias="SPEECHNEXUS_RECONCILER_READINESS_RENEW_INTERVAL_SECONDS",
        gt=0.5,
        le=600.0,
        allow_inf_nan=False,
    )
    readiness_ttl_seconds: int = Field(
        default=DEFAULT_READINESS_TTL_SECONDS,
        validation_alias="SPEECHNEXUS_RECONCILER_READINESS_TTL_SECONDS",
        ge=60,
        le=31_536_000,
    )
    readiness_warn_within_seconds: int = Field(
        default=21_600,
        validation_alias="SPEECHNEXUS_RECONCILER_READINESS_WARN_WITHIN_SECONDS",
        ge=0,
        le=31_536_000,
    )
    registration_database_url: SecretStr | None = Field(
        default=None,
        validation_alias="SPEECHNEXUS_RECONCILER_REGISTRATION_DATABASE_URL",
        repr=False,
    )
    engine_health_url: str | None = Field(
        default=None,
        validation_alias="SPEECHNEXUS_ENGINE_HEALTH_URL",
    )
    engine_health_urls_json: str | None = Field(
        default=None,
        validation_alias="SPEECHNEXUS_RECONCILER_ENGINE_HEALTH_URLS_JSON",
    )
    controller_api_url: str | None = Field(
        default=None,
        validation_alias="SPEECHNEXUS_RECONCILER_CONTROLLER_API_URL",
    )
    controller_api_token: SecretStr | None = Field(
        default=None,
        validation_alias="SPEECHNEXUS_RECONCILER_CONTROLLER_API_TOKEN",
        repr=False,
    )
    lease_sweep_enabled: bool = Field(
        default=True,
        validation_alias="SPEECHNEXUS_RECONCILER_LEASE_SWEEP_ENABLED",
    )
    lease_sweep_interval_seconds: float = Field(
        default=15.0,
        validation_alias="SPEECHNEXUS_RECONCILER_LEASE_SWEEP_INTERVAL_SECONDS",
        gt=0.5,
        le=600.0,
        allow_inf_nan=False,
    )
    lease_sweep_limit: int = Field(
        default=DEFAULT_SWEEP,
        validation_alias="SPEECHNEXUS_RECONCILER_LEASE_SWEEP_LIMIT",
        ge=1,
        le=MAX_SWEEP,
    )
    quarantine_release_database_url: SecretStr | None = Field(
        default=None,
        validation_alias="SPEECHNEXUS_QUARANTINE_RELEASE_DATABASE_URL",
        repr=False,
    )
    cancellation_enabled: bool = Field(
        default=True,
        validation_alias="SPEECHNEXUS_RECONCILER_CANCELLATION_ENABLED",
    )
    cancellation_interval_seconds: float = Field(
        default=15.0,
        validation_alias="SPEECHNEXUS_RECONCILER_CANCELLATION_INTERVAL_SECONDS",
        gt=0.5,
        le=300.0,
        allow_inf_nan=False,
    )
    cancellation_batch_size: int = Field(
        default=16,
        validation_alias="SPEECHNEXUS_RECONCILER_CANCELLATION_BATCH_SIZE",
        ge=1,
        le=128,
    )
    cancellation_max_attempts: int = Field(
        default=8,
        validation_alias="SPEECHNEXUS_RECONCILER_CANCELLATION_MAX_ATTEMPTS",
        ge=1,
        le=32,
    )
    cancellation_min_age_seconds: float = Field(
        default=5.0,
        validation_alias="SPEECHNEXUS_RECONCILER_CANCELLATION_MIN_AGE_SECONDS",
        ge=0.0,
        le=3600.0,
        allow_inf_nan=False,
    )
    cancellation_confirm_timeout_seconds: float = Field(
        default=300.0,
        validation_alias="SPEECHNEXUS_RECONCILER_CANCELLATION_CONFIRM_TIMEOUT_SECONDS",
        gt=0.0,
        le=3600.0,
        allow_inf_nan=False,
    )
    cancellation_lease_seconds: float = Field(
        default=30.0,
        validation_alias="SPEECHNEXUS_RECONCILER_CANCELLATION_LEASE_SECONDS",
        gt=0.0,
        le=600.0,
        allow_inf_nan=False,
    )
    dispatch_database_url: SecretStr | None = Field(
        default=None,
        validation_alias="SPEECHNEXUS_RECONCILER_DISPATCH_DATABASE_URL",
        repr=False,
    )
    gateway_base_url: AnyHttpUrl | None = Field(
        default=None,
        validation_alias="SPEECHNEXUS_EXECUTION_GATEWAY_BASE_URL",
        repr=False,
    )
    allow_plaintext_origin: str = Field(
        default="",
        validation_alias="SPEECHNEXUS_EXECUTION_GATEWAY_ALLOW_PLAINTEXT_ORIGIN",
    )
    gateway_credential: SecretStr | None = Field(
        default=None,
        validation_alias="SPEECHNEXUS_EXECUTION_GATEWAY_COMPONENT_CREDENTIAL",
        repr=False,
    )
    gateway_timeout_seconds: float = Field(
        default=10.0,
        validation_alias="SPEECHNEXUS_EXECUTION_GATEWAY_TIMEOUT_SECONDS",
        gt=0.0,
        le=60.0,
        allow_inf_nan=False,
    )
    runtime_audit_enabled: bool = Field(
        default=True,
        validation_alias="SPEECHNEXUS_RECONCILER_RUNTIME_AUDIT_ENABLED",
    )
    runtime_audit_interval_seconds: float = Field(
        default=120.0,
        validation_alias="SPEECHNEXUS_RECONCILER_RUNTIME_AUDIT_INTERVAL_SECONDS",
        gt=0.5,
        le=3600.0,
        allow_inf_nan=False,
    )
    runtime_audit_lease_limit: int = Field(
        default=256,
        validation_alias="SPEECHNEXUS_RECONCILER_RUNTIME_AUDIT_LEASE_LIMIT",
        ge=1,
        le=4096,
    )
    readiness_cancellation_dsn: SecretStr | None = Field(
        default=None,
        validation_alias="SPEECHNEXUS_READINESS_CANCELLATION_DSN",
        repr=False,
    )

    @model_validator(mode="after")
    def validate_bounds_and_gateway_origin(self) -> ReconcilerWorkerSettings:
        if self.renew_interval_seconds >= self.lease_ttl_seconds:
            raise ValueError(
                "SPEECHNEXUS_RECONCILER_RENEW_INTERVAL_SECONDS must be strictly less than "
                "SPEECHNEXUS_RECONCILER_LEASE_TTL_SECONDS"
            )
        if (self.gateway_base_url is None) != (self.gateway_credential is None):
            raise ValueError(
                "Configure SPEECHNEXUS_EXECUTION_GATEWAY_BASE_URL and "
                "SPEECHNEXUS_EXECUTION_GATEWAY_COMPONENT_CREDENTIAL together"
            )
        if self.gateway_base_url is not None:
            require_safe_gateway_origin(
                str(self.gateway_base_url),
                allow_plaintext_origin=self.allow_plaintext_origin,
                label="Reconciler execution gateway",
            )
        if (self.controller_api_url is None) != (self.controller_api_token is None):
            raise ValueError(
                "Configure SPEECHNEXUS_RECONCILER_CONTROLLER_API_URL and "
                "SPEECHNEXUS_RECONCILER_CONTROLLER_API_TOKEN together"
            )
        if self.engine_health_urls_json is not None:
            parsed = json.loads(self.engine_health_urls_json)
            if not isinstance(parsed, dict) or not all(
                isinstance(k, str) and isinstance(v, str) and k and v for k, v in parsed.items()
            ):
                raise ValueError(
                    "SPEECHNEXUS_RECONCILER_ENGINE_HEALTH_URLS_JSON must be a JSON object "
                    "mapping instance_id -> health_url"
                )
        return self

    def engine_health_urls(self) -> dict[str, str]:
        if not self.engine_health_urls_json:
            return {}
        return cast(dict[str, str], json.loads(self.engine_health_urls_json))

    def controller_endpoint(self) -> ControllerEndpoint | None:
        if self.controller_api_url is None or self.controller_api_token is None:
            return None
        return ControllerEndpoint(
            url=self.controller_api_url.rstrip("/"),
            token=self.controller_api_token.get_secret_value(),
        )


class _ProbeSlotGate:
    """1:1 non-blocking reservation gate for ``time_probe_pool`` (ADR 0016 §7.1 Step 1).

    Reserves the dedicated probe connection slot *before* any write transaction opens,
    while deferring ``BEGIN READ ONLY`` until Step 4 so PostgreSQL's
    ``CURRENT_TIMESTAMP`` reflects the true post-lock-wait database clock.
    """

    def __init__(self, *, capacity: int = 1) -> None:
        self._capacity = capacity
        self._in_use = 0
        self._lock = threading.Lock()

    def acquire(self) -> None:
        with self._lock:
            if self._in_use >= self._capacity:
                raise ProbeUnavailableError(
                    f"all {self._capacity} time-probe slots are in use; refusing to open "
                    "a write transaction before reserving a dedicated probe slot"
                )
            self._in_use += 1

    def release(self) -> None:
        with self._lock:
            self._in_use = max(0, self._in_use - 1)


@dataclass(slots=True)
class ReconcilerMetrics:
    """Prometheus gauge snapshot served on ``GET /metrics``."""

    invariant_violations: dict[str, int] = field(default_factory=dict)
    readiness_ttl_remaining_seconds: dict[tuple[str, int, str], int] = field(default_factory=dict)


type WorkCallbacks[T] = tuple[T, Callable[[], None], Callable[[], None]]


class ReconcilerDaemon:
    """Fenced 2-replica coordinator running leader election, 4 periodic loops, and HTTP probes."""

    def __init__(
        self,
        settings: ReconcilerWorkerSettings,
        *,
        probe_engine_fn: Callable[..., EngineProbe] = probe_engine,
        out: TextIO | None = None,
    ) -> None:
        self.settings = settings
        self._probe_engine = probe_engine_fn
        self._out = sys.stdout if out is None else out
        self._write_serial_lock = threading.Lock()
        self._probe_gate = _ProbeSlotGate(capacity=1)
        self._state_lock = threading.Lock()

        self._write_mux: PsycopgRoleScopedPool | None = None
        self._time_probe_pool: PsycopgRoleScopedPool | None = None
        self._release_pool: Any = None
        self._cancellation_runtime: JobCancellationRuntime | None = None
        self._http_server: asyncio.Server | None = None
        self._bound_port: int = settings.port

        self._is_leader = False
        self._fencing_token = 0
        self._lease_until: datetime | None = None
        self._authority_baseline: AuthoritySnapshot | None = None
        self._leader_since_monotonic = 0.0
        self._last_completed_monotonic: dict[str, float] = {}
        self._metrics = ReconcilerMetrics()

    @property
    def owner_id(self) -> str:
        return self.settings.owner_id

    @property
    def is_leader(self) -> bool:
        with self._state_lock:
            return self._is_leader

    @property
    def fencing_token(self) -> int:
        with self._state_lock:
            return self._fencing_token

    @property
    def bound_port(self) -> int:
        return self._bound_port

    def enabled_loop_intervals(self) -> dict[str, float]:
        intervals: dict[str, float] = {}
        s = self.settings
        if s.readiness_renew_enabled and s.registration_database_url is not None:
            intervals[LOOP_READINESS_RENEW] = s.readiness_renew_interval_seconds
        if s.lease_sweep_enabled and s.quarantine_release_database_url is not None:
            intervals[LOOP_LEASE_RECONCILE] = s.lease_sweep_interval_seconds
        if (
            s.cancellation_enabled
            and s.dispatch_database_url is not None
            and s.gateway_base_url is not None
            and s.gateway_credential is not None
        ):
            intervals[LOOP_CANCELLATION_RECONCILE] = s.cancellation_interval_seconds
        if s.runtime_audit_enabled:
            intervals[LOOP_RUNTIME_AUDIT] = s.runtime_audit_interval_seconds
        return intervals

    async def open(self) -> ReconcilerDaemon:
        manifest = load_role_grants_manifest()
        mux_roles = manifest.carrier_memberships["sn_reconciler_mux"]
        if RECONCILER_LEASE_ROLE not in mux_roles:
            raise ValueError(f"{RECONCILER_LEASE_ROLE} is missing from sn_reconciler_mux manifest")

        mux_dsn = self.settings.mux_database_url.get_secret_value()
        probe_dsn = (
            self.settings.time_probe_database_url.get_secret_value()
            if self.settings.time_probe_database_url is not None
            else mux_dsn
        )
        suffix = uuid.uuid4().hex[:8]
        write_mux = create_role_scoped_pool(
            mux_dsn,
            allowed_roles=mux_roles,
            schema=self.settings.database_schema,
            max_size=1,
            max_waiting=8,
            name=f"reconciler-write-{suffix}",
            timeout=max(3.0, self.settings.statement_timeout_ms / 1000.0 + 1.0),
            row_factory=dict_row,
        )
        time_probe_pool = create_role_scoped_pool(
            probe_dsn,
            allowed_roles=(RECONCILER_LEASE_ROLE,),
            schema=self.settings.database_schema,
            max_size=1,
            max_waiting=4,
            name=f"reconciler-probe-{suffix}",
            timeout=3.0,
            row_factory=None,
        )
        write_mux.open()
        time_probe_pool.open()
        self._write_mux = write_mux
        self._time_probe_pool = time_probe_pool
        try:
            # Warm the dedicated probe physical connection and verify schema_meta anchor.
            baseline = await asyncio.to_thread(self._read_authority_probe)
            with self._state_lock:
                self._authority_baseline = baseline

            if (
                self.settings.lease_sweep_enabled
                and self.settings.quarantine_release_database_url is not None
            ):
                release_pool = speech_pool(
                    self.settings.quarantine_release_database_url.get_secret_value(),
                    schema=self.settings.database_schema,
                    max_size=1,
                    name=f"reconciler-release-{suffix}",
                )
                release_pool.open()
                self._release_pool = release_pool
                await asyncio.to_thread(
                    verify_quarantine_release_role,
                    release_pool,
                    self.settings.database_schema,
                )

            if (
                self.settings.cancellation_enabled
                and self.settings.dispatch_database_url is not None
                and self.settings.gateway_base_url is not None
                and self.settings.gateway_credential is not None
            ):
                cancel_settings = JobCancellationSettings(
                    enabled=True,
                    interval_seconds=self.settings.cancellation_interval_seconds,
                    batch_size=self.settings.cancellation_batch_size,
                    max_attempts=self.settings.cancellation_max_attempts,
                    min_age_seconds=self.settings.cancellation_min_age_seconds,
                    confirm_timeout_seconds=self.settings.cancellation_confirm_timeout_seconds,
                    lease_seconds=self.settings.cancellation_lease_seconds,
                    transaction_timeout_seconds=min(
                        30.0, self.settings.statement_timeout_ms / 1000.0
                    ),
                    database_url=self.settings.dispatch_database_url,
                    database_schema=self.settings.database_schema,
                    gateway_base_url=self.settings.gateway_base_url,
                    allow_plaintext_origin=self.settings.allow_plaintext_origin,
                    gateway_credential=self.settings.gateway_credential,
                    gateway_timeout_seconds=self.settings.gateway_timeout_seconds,
                )
                cancel_rt = JobCancellationRuntime(cancel_settings)
                await cancel_rt.open()
                self._cancellation_runtime = cancel_rt

            self._http_server = await asyncio.start_server(
                self._handle_http_client,
                host=self.settings.host,
                port=self.settings.port,
            )
            sockets = self._http_server.sockets or ()
            if sockets:
                self._bound_port = int(sockets[0].getsockname()[1])
        except BaseException:
            await self.close()
            raise
        return self

    async def close(self) -> None:
        if self._http_server is not None:
            self._http_server.close()
            with suppress(Exception):
                await self._http_server.wait_closed()
            self._http_server = None
        if self._cancellation_runtime is not None:
            with suppress(Exception):
                await self._cancellation_runtime.close()
            self._cancellation_runtime = None
        if self._release_pool is not None:
            with suppress(Exception):
                await asyncio.to_thread(self._release_pool.close)
            self._release_pool = None
        if self._time_probe_pool is not None:
            with suppress(Exception):
                await asyncio.to_thread(self._time_probe_pool.close)
            self._time_probe_pool = None
        if self._write_mux is not None:
            with suppress(Exception):
                await asyncio.to_thread(self._write_mux.close)
            self._write_mux = None
        self._step_down(reason="closed")

    def _emit(self, payload: Mapping[str, Any]) -> None:
        print(
            json.dumps(dict(payload), sort_keys=True, separators=(",", ":"), default=str),
            file=self._out,
            flush=True,
        )

    def _read_authority_probe(self) -> AuthoritySnapshot:
        if self._time_probe_pool is None:
            raise ProbeUnavailableError("time_probe_pool is not open")
        with self._time_probe_pool.transaction_as_role(
            RECONCILER_LEASE_ROLE,
            read_only=True,
            statement_timeout_ms=min(3000, self.settings.statement_timeout_ms),
            timeout=2.0,
        ) as probe_tx:
            return AuthorityProbe(probe_tx.as_connection()).read()

    def _promote_leader(
        self, *, token: int, lease_until: datetime, baseline: AuthoritySnapshot
    ) -> None:
        now_mono = time.monotonic()
        with self._state_lock:
            was_leader = self._is_leader and self._fencing_token == token
            self._is_leader = True
            self._fencing_token = token
            self._lease_until = lease_until
            self._authority_baseline = baseline
            if not was_leader:
                self._leader_since_monotonic = now_mono
                self._last_completed_monotonic = dict.fromkeys(
                    self.enabled_loop_intervals(), now_mono
                )

    def _step_down(self, *, reason: str) -> None:
        stepped_down = False
        prev_token = 0
        with self._state_lock:
            if self._is_leader:
                stepped_down = True
                prev_token = self._fencing_token
            self._is_leader = False
            self._lease_until = None
        if stepped_down:
            self._emit(
                {
                    "event": "reconciler_leader_step_down",
                    "owner_id": self.owner_id,
                    "previous_fencing_token": prev_token,
                    "reason": reason,
                }
            )

    def mark_loop_completed(
        self, loop_name: str, *, completed_monotonic: float | None = None
    ) -> None:
        stamp = time.monotonic() if completed_monotonic is None else completed_monotonic
        with self._state_lock:
            self._last_completed_monotonic[loop_name] = stamp

    def readiness_status(self, *, now_monotonic: float | None = None) -> tuple[int, dict[str, Any]]:
        """Return 503 on /readyz if any enabled leader loop lags > 3 * interval."""
        now_mono = time.monotonic() if now_monotonic is None else now_monotonic
        intervals = self.enabled_loop_intervals()
        with self._state_lock:
            is_leader = self._is_leader
            token = self._fencing_token
            leader_since = self._leader_since_monotonic
            watermarks = dict(self._last_completed_monotonic)
        if not is_leader:
            return 200, {
                "ready": True,
                "role": "standby",
                "owner_id": self.owner_id,
                "fencing_token": token,
            }
        lagging: list[dict[str, Any]] = []
        for loop_name, interval in intervals.items():
            anchor = watermarks.get(loop_name, leader_since)
            lag_seconds = max(0.0, now_mono - anchor)
            threshold = 3.0 * interval
            if lag_seconds > threshold:
                lagging.append(
                    {
                        "loop": loop_name,
                        "lag_seconds": round(lag_seconds, 3),
                        "threshold_seconds": round(threshold, 3),
                    }
                )
        if lagging:
            return 503, {
                "ready": False,
                "role": "leader",
                "owner_id": self.owner_id,
                "fencing_token": token,
                "lagging_loops": lagging,
            }
        return 200, {
            "ready": True,
            "role": "leader",
            "owner_id": self.owner_id,
            "fencing_token": token,
            "lagging_loops": [],
        }

    def render_prometheus_metrics(self) -> str:
        with self._state_lock:
            is_leader = 1 if self._is_leader else 0
            token = self._fencing_token
            violations = dict(self._metrics.invariant_violations)
            ttls = dict(self._metrics.readiness_ttl_remaining_seconds)
        lines = [
            "# HELP sn_reconciler_is_leader Whether this replica holds reconciler_leader.",
            "# TYPE sn_reconciler_is_leader gauge",
            f'sn_reconciler_is_leader{{owner_id="{self.owner_id}"}} {is_leader}',
            "# HELP sn_reconciler_fencing_token Monotonic fencing token observed by this replica.",
            "# TYPE sn_reconciler_fencing_token gauge",
            f'sn_reconciler_fencing_token{{owner_id="{self.owner_id}"}} {token}',
            "# HELP sn_runtime_invariant_violations Problem count reported by runtime_audit_loop.",
            "# TYPE sn_runtime_invariant_violations gauge",
        ]
        for check_name, count in sorted(violations.items()):
            lines.append(f'sn_runtime_invariant_violations{{check="{check_name}"}} {count}')
        lines.extend(
            (
                "# HELP sn_readiness_ttl_remaining_seconds Remaining readiness window in seconds.",
                "# TYPE sn_readiness_ttl_remaining_seconds gauge",
            )
        )
        for (instance_id, generation, state), remaining in sorted(ttls.items()):
            lines.append(
                f'sn_readiness_ttl_remaining_seconds{{instance_id="{instance_id}",'
                f'instance_generation="{generation}",readiness_state="{state}"}} {remaining}'
            )
        return "\n".join(lines) + "\n"

    # --- Leader Election & 4-Step Fenced Write Protocol -----------------------

    def acquire_or_renew_lease_sync(self) -> bool:
        """Run one leader election / renewal transaction on ``reconciler_leases``."""
        if self._write_mux is None or self._time_probe_pool is None:
            raise RuntimeError("Reconciler pools are not open")
        with self._write_serial_lock:
            self._probe_gate.acquire()
            try:
                with self._write_mux.transaction_as_role(
                    RECONCILER_LEASE_ROLE,
                    read_only=False,
                    statement_timeout_ms=self.settings.statement_timeout_ms,
                ) as tx:
                    row = tx.execute(
                        _SELECT_LEADER_FOR_UPDATE_SQL,
                        (RECONCILER_LEADER_LEASE_KEY,),
                    ).fetchone()
                    if row is None:
                        snapshot = self._read_authority_probe()
                        lease_until = snapshot.at + timedelta(
                            seconds=self.settings.lease_ttl_seconds
                        )
                        inserted = insert_if_absent(
                            tx.cursor,
                            _INSERT_LEADER_LEASE_SQL,
                            (
                                RECONCILER_LEADER_LEASE_KEY,
                                self.owner_id,
                                lease_until,
                                1,
                                1,
                            ),
                        )
                        if inserted:
                            tx.commit()
                            self._promote_leader(
                                token=1, lease_until=lease_until, baseline=snapshot
                            )
                            self._emit(
                                {
                                    "event": "reconciler_leader_elected",
                                    "owner_id": self.owner_id,
                                    "fencing_token": 1,
                                    "lease_until": lease_until.isoformat(),
                                }
                            )
                            return True
                        row = tx.execute(
                            _SELECT_LEADER_FOR_UPDATE_SQL,
                            (RECONCILER_LEADER_LEASE_KEY,),
                        ).fetchone()
                        if row is None:
                            tx.rollback()
                            self._step_down(reason="leader_row_vanished")
                            return False

                    row_owner = str(row["owner_id"])
                    row_until = _as_utc(cast(datetime, row["lease_until"]))
                    row_token = int(row["fencing_token"])
                    row_version = int(row["version"])
                    snapshot = self._read_authority_probe()

                    with self._state_lock:
                        held_leader = self._is_leader
                        held_token = self._fencing_token
                        held_baseline = self._authority_baseline

                    if (
                        held_leader
                        and row_owner == self.owner_id
                        and row_token == held_token
                        and row_until > snapshot.at
                    ):
                        if held_baseline is not None:
                            require_authority(
                                snapshot,
                                schema_rev=held_baseline.schema_rev,
                                schema_fingerprint=held_baseline.schema_fingerprint,
                                authority_epoch=held_baseline.authority_epoch,
                            )
                        new_until = snapshot.at + timedelta(seconds=self.settings.lease_ttl_seconds)
                        cur = tx.execute(
                            _RENEW_LEADER_LEASE_SQL,
                            (
                                new_until,
                                RECONCILER_LEADER_LEASE_KEY,
                                self.owner_id,
                                held_token,
                                row_version,
                            ),
                        )
                        if cur.rowcount != 1:
                            tx.rollback()
                            self._step_down(reason="renew_cas_conflict")
                            return False
                        tx.commit()
                        self._promote_leader(
                            token=held_token,
                            lease_until=new_until,
                            baseline=held_baseline or snapshot,
                        )
                        return True

                    if row_until <= snapshot.at:
                        new_token = row_token + 1
                        new_until = snapshot.at + timedelta(seconds=self.settings.lease_ttl_seconds)
                        cur = tx.execute(
                            _TAKEOVER_LEADER_LEASE_SQL,
                            (
                                self.owner_id,
                                new_until,
                                new_token,
                                RECONCILER_LEADER_LEASE_KEY,
                                row_version,
                            ),
                        )
                        if cur.rowcount != 1:
                            tx.rollback()
                            self._step_down(reason="takeover_cas_conflict")
                            return False
                        tx.commit()
                        self._promote_leader(
                            token=new_token, lease_until=new_until, baseline=snapshot
                        )
                        self._emit(
                            {
                                "event": "reconciler_leader_takeover",
                                "owner_id": self.owner_id,
                                "previous_owner_id": row_owner,
                                "fencing_token": new_token,
                                "lease_until": new_until.isoformat(),
                            }
                        )
                        return True

                    tx.rollback()
                    self._step_down(reason="lease_owned_by_peer")
                    return False
            except AuthorityMismatchError:
                self._step_down(reason="authority_mismatch")
                return False
            except CommitUnknownError:
                self._step_down(reason="commit_unknown")
                return False
            except PortableSqlError:
                self._step_down(reason="lease_transaction_error")
                return False
            finally:
                self._probe_gate.release()

    def execute_fenced_write[T](
        self,
        work_fn: Callable[[RoleScopedTransaction], WorkCallbacks[T]],
    ) -> T:
        """Execute one coordinator mutation under the 4-step Level 0 + §7.1 fence."""
        if self._write_mux is None or self._time_probe_pool is None:
            raise RuntimeError("Reconciler pools are not open")

        with self._state_lock:
            if not self._is_leader:
                raise FencedWriteAbortedError("not_leader", "replica is not the active leader")
            expected_token = self._fencing_token
            baseline = self._authority_baseline

        if baseline is None:
            self._step_down(reason="missing_authority_baseline")
            raise FencedWriteAbortedError("missing_authority_baseline", "no authority baseline")

        with self._write_serial_lock:
            # Step 1: Pre-reserve the dedicated 1:1 probe slot before opening any write tx.
            self._probe_gate.acquire()
            commit_work: Callable[[], None] | None = None
            rollback_work: Callable[[], None] | None = None
            work_committed = False
            try:
                # Step 2: Open Level 0 transaction and lock reconciler_leases FOR UPDATE.
                with self._write_mux.transaction_as_role(
                    RECONCILER_LEASE_ROLE,
                    read_only=False,
                    statement_timeout_ms=self.settings.statement_timeout_ms,
                ) as lease_tx:
                    row = lease_tx.execute(
                        _SELECT_LEADER_FOR_UPDATE_SQL,
                        (RECONCILER_LEADER_LEASE_KEY,),
                    ).fetchone()
                    if row is None:
                        lease_tx.rollback()
                        self._step_down(reason="leader_lease_missing")
                        raise FencedWriteAbortedError(
                            "leader_lease_missing", "reconciler_leader row is absent"
                        )
                    row_owner = str(row["owner_id"])
                    row_token = int(row["fencing_token"])
                    lease_until = _as_utc(cast(datetime, row["lease_until"]))
                    if row_owner != self.owner_id or row_token != expected_token:
                        lease_tx.rollback()
                        self._step_down(reason="fencing_token_superseded")
                        raise FencedWriteAbortedError(
                            "fencing_token_superseded",
                            f"expected ({self.owner_id}, {expected_token}), "
                            f"found ({row_owner}, {row_token})",
                        )

                    # Step 3: Execute Level 1 / Level 2 lock-waiting DML without committing.
                    try:
                        outcome, commit_work, rollback_work = work_fn(lease_tx)
                    except BaseException:
                        lease_tx.rollback()
                        raise

                    # Step 4: Post-lock §7.1 AuthorityProbe on dedicated probe connection.
                    try:
                        snapshot = self._read_authority_probe()
                        require_authority(
                            snapshot,
                            schema_rev=baseline.schema_rev,
                            schema_fingerprint=baseline.schema_fingerprint,
                            authority_epoch=baseline.authority_epoch,
                        )
                        if lease_until <= snapshot.at:
                            raise ReconcilerLeaseExpiredError(
                                f"leader lease expired during DML wait "
                                f"(lease_until={lease_until.isoformat()} <= "
                                f"t_probe={snapshot.at.isoformat()})"
                            )
                    except AuthorityMismatchError as mismatch:
                        with suppress(Exception):
                            rollback_work()
                        lease_tx.rollback()
                        self._step_down(reason="authority_mismatch_before_commit")
                        raise FencedWriteAbortedError(
                            "authority_mismatch", str(mismatch)
                        ) from mismatch
                    except ReconcilerLeaseExpiredError:
                        with suppress(Exception):
                            rollback_work()
                        lease_tx.rollback()
                        self._step_down(reason="lease_expired_before_commit")
                        raise
                    except BaseException as probe_error:
                        with suppress(Exception):
                            rollback_work()
                        lease_tx.rollback()
                        self._step_down(reason="time_probe_failed")
                        raise FencedWriteAbortedError(
                            "time_probe_failed", str(probe_error)
                        ) from probe_error

                    # Authority & lease freshness verified post-DML: commit atomically.
                    try:
                        commit_work()
                        work_committed = True
                        lease_tx.commit()
                    except CommitUnknownError:
                        self._step_down(reason="commit_unknown")
                        raise
                    except BaseException:
                        if not work_committed and rollback_work is not None:
                            with suppress(Exception):
                                rollback_work()
                        if not lease_tx.closed:
                            with suppress(Exception):
                                lease_tx.rollback()
                        self._step_down(reason="commit_failed")
                        raise
                    return outcome
            finally:
                self._probe_gate.release()

    # --- Loop 1: Dynamic Multi-Instance Readiness Renewal (60s) ---------------

    def _open_work_connection(self, dsn: str) -> PortableConnection:
        conn = portable_connect(
            dsn,
            row_factory=dict_row,
            connect_timeout=max(1, min(10, self.settings.statement_timeout_ms // 1000)),
        )
        with conn.cursor() as cur:
            cur.execute(
                "SELECT set_config('search_path', ?, false)",
                (f"{self.settings.database_schema},pg_catalog",),
            )
            cur.execute("SELECT set_config('TimeZone', 'UTC', false)")
        conn.commit()
        return conn

    def run_readiness_renew_once_sync(self) -> list[dict[str, Any]]:
        """Discover all ``ready`` instances from the ledger and renew their readiness receipts."""
        if self.settings.registration_database_url is None:
            return []
        reg_dsn = self.settings.registration_database_url.get_secret_value()
        read_conn = self._open_work_connection(reg_dsn)
        try:
            read_conn.read_only = True
            with read_conn.cursor() as cur:
                cur.execute(
                    "SELECT set_config('statement_timeout', ?, true)",
                    (f"{self.settings.statement_timeout_ms}ms",),
                )
                cur.execute(_READY_INSTANCES_FOR_RENEWAL_SQL)
                candidates = [dict(row) for row in cur.fetchall()]
            read_conn.rollback()
        finally:
            read_conn.close()

        url_map = self.settings.engine_health_urls()
        default_url = (self.settings.engine_health_url or "").strip()
        controller_ep = self.settings.controller_endpoint()
        readiness_ttl_us = self.settings.readiness_ttl_seconds * 1_000_000
        results: list[dict[str, Any]] = []

        for item in candidates:
            if not self.is_leader:
                break
            instance_id = str(item["instance_id"])
            generation = int(item["instance_generation"])
            node_id = str(item["host_node_id"])

            if isinstance(item.get("observation_document"), str):
                with suppress(ValueError, TypeError, KeyError):
                    obs = decode_observation(item["observation_document"]).observation
                    if obs.native_runtime_evidence is not None:
                        continue

            if controller_ep is not None:
                try:
                    head = read_head(
                        controller_ep,
                        node_id=node_id,
                        instance_id=instance_id,
                        timeout_seconds=5.0,
                    )
                except ControllerConsultationError as error:
                    results.append(
                        {
                            "instance_id": instance_id,
                            "instance_generation": generation,
                            "outcome": "controller_unavailable",
                            "error_code": error.code,
                        }
                    )
                    continue
                disagreement = generation_disagreement(generation, head, node_id=node_id)
                if disagreement is not None and head.current_generation is not None:
                    observed_gen = int(head.current_generation)
                    self._record_fenced_generation_void(
                        reg_dsn=reg_dsn,
                        instance_id=instance_id,
                        generation=generation,
                        observed_generation=observed_gen,
                        disagreement=disagreement,
                    )
                    results.append(
                        {
                            "instance_id": instance_id,
                            "instance_generation": generation,
                            "outcome": "voided_generation_mismatch",
                            "observed_generation": observed_gen,
                        }
                    )
                    continue

            health_url = url_map.get(instance_id, default_url)
            if not health_url:
                results.append(
                    {
                        "instance_id": instance_id,
                        "instance_generation": generation,
                        "outcome": "skipped_no_health_url",
                    }
                )
                continue
            try:
                probe = self._probe_engine(health_url, timeout_seconds=5.0)
            except RegistrationError as probe_err:
                results.append(
                    {
                        "instance_id": instance_id,
                        "instance_generation": generation,
                        "outcome": "probe_failed",
                        "error_code": probe_err.code,
                    }
                )
                continue

            renewed_entry = self._renew_single_instance_fenced(
                reg_dsn=reg_dsn,
                instance_id=instance_id,
                generation=generation,
                probe=probe,
                readiness_ttl_us=readiness_ttl_us,
            )
            results.append(renewed_entry)

        self._emit(
            {
                "event": "reconciler_readiness_renew_pass",
                "owner_id": self.owner_id,
                "fencing_token": self.fencing_token,
                "discovered_ready_instances": len(candidates),
                "processed": len(results),
            }
        )
        return results

    def _record_fenced_generation_void(
        self,
        *,
        reg_dsn: str,
        instance_id: str,
        generation: int,
        observed_generation: int,
        disagreement: str,
    ) -> None:
        def work(_lease_tx: RoleScopedTransaction) -> WorkCallbacks[None]:
            conn = self._open_work_connection(reg_dsn)
            cur = conn.cursor()
            try:
                cur.execute(
                    "SELECT set_config('statement_timeout', ?, true)",
                    (f"{self.settings.statement_timeout_ms}ms",),
                )
                cur.execute(
                    _LOCK_INSTANCE_FOR_RENEWAL_SQL,
                    (instance_id, generation),
                )
                now_us = now_us_for(cast(ClockReader, cur))
                insert_if_absent(
                    cur,
                    _INSERT_READINESS_VOID_SQL,
                    (
                        instance_id,
                        generation,
                        observed_generation,
                        READINESS_VOID_REASON_GENERATION_MISMATCH,
                        READINESS_VOID_SOURCE_RENEWAL,
                        now_us,
                        disagreement,
                    ),
                )
            except BaseException:
                cur.close()
                conn.rollback()
                conn.close()
                raise

            def commit_cb() -> None:
                try:
                    cur.close()
                    conn.commit()
                finally:
                    conn.close()

            def rollback_cb() -> None:
                try:
                    cur.close()
                    conn.rollback()
                finally:
                    conn.close()

            return None, commit_cb, rollback_cb

        self.execute_fenced_write(work)

    def _renew_single_instance_fenced(
        self,
        *,
        reg_dsn: str,
        instance_id: str,
        generation: int,
        probe: EngineProbe,
        readiness_ttl_us: int,
    ) -> dict[str, Any]:
        def work(_lease_tx: RoleScopedTransaction) -> WorkCallbacks[dict[str, Any]]:
            conn = self._open_work_connection(reg_dsn)
            cur = conn.cursor()
            try:
                cur.execute(
                    "SELECT set_config('statement_timeout', ?, true)",
                    (f"{self.settings.statement_timeout_ms}ms",),
                )
                cur.execute(_LOCK_HEAD_FOR_RENEWAL_SQL, (instance_id,))
                head = cur.fetchone()
                if (
                    head is None
                    or int(head["current_generation"]) != generation
                    or head["current_stop_intent_id"] is not None
                    or head["current_prepare_intent_id"] is None
                ):
                    cur.close()
                    conn.rollback()
                    conn.close()
                    return (
                        {
                            "instance_id": instance_id,
                            "instance_generation": generation,
                            "outcome": "skipped_head_changed",
                        },
                        lambda: None,
                        lambda: None,
                    )
                cur.execute(_LOCK_INSTANCE_FOR_RENEWAL_SQL, (instance_id, generation))
                inst = cur.fetchone()
                if inst is None or inst["instance_state"] != "ready":
                    cur.close()
                    conn.rollback()
                    conn.close()
                    return (
                        {
                            "instance_id": instance_id,
                            "instance_generation": generation,
                            "outcome": "skipped_not_ready",
                        },
                        lambda: None,
                        lambda: None,
                    )
                cur.execute(_LOCK_POOL_FOR_RENEWAL_SQL, (inst["pool_id"],))
                pool_row = cur.fetchone()
                prepare_id = str(head["current_prepare_intent_id"])
                cur.execute(
                    _LOCK_INTENT_FOR_RENEWAL_SQL,
                    (inst["host_node_id"], prepare_id),
                )
                intent = cur.fetchone()
                if (
                    pool_row is None
                    or intent is None
                    or intent["intent_state"] != "succeeded"
                    or not isinstance(intent["request_document"], str)
                    or not isinstance(intent["readiness_document"], str)
                ):
                    cur.close()
                    conn.rollback()
                    conn.close()
                    return (
                        {
                            "instance_id": instance_id,
                            "instance_generation": generation,
                            "outcome": "reconciliation_required",
                        },
                        lambda: None,
                        lambda: None,
                    )

                prepared_stored, stored_plan, _creator = decode_record(intent["request_document"])
                stored_request = prepared_stored.request
                if int(stored_request.fencing_token) != int(pool_row["fencing_token"]):
                    cur.close()
                    conn.rollback()
                    conn.close()
                    return (
                        {
                            "instance_id": instance_id,
                            "instance_generation": generation,
                            "outcome": "stale_fencing_token",
                        },
                        lambda: None,
                        lambda: None,
                    )
                previous_receipt = readiness_from_document(intent["readiness_document"])
                now_us = now_us_for(cast(ClockReader, cur))
                prior_state = previous_receipt.expiry_state(
                    now_us, warning_us=readiness_ttl_us // 4
                )
                evidence_digest, _doc = probe_evidence_document(
                    kind="reconciler_engine_health_probe_v1",
                    instance_id=instance_id,
                    instance_generation=generation,
                    binding=stored_request.binding,
                    probe=probe,
                    model_id=None,
                )
                refreshed = VerifiedRuntimeReadiness(
                    stored_request.binding,
                    stored_request.instance_id,
                    stored_request.instance_generation,
                    stored_request.fencing_token,
                    stored_plan.topology_digest,
                    stored_plan.qualification_digest,
                    evidence_digest,
                    now_us,
                    now_us + readiness_ttl_us,
                )
                encoded = readiness_to_document(refreshed)
                validate_stored_readiness(encoded, stored_request, stored_plan)

                cur.execute(
                    _UPDATE_INTENT_READINESS_SQL,
                    (
                        encoded,
                        now_us,
                        inst["host_node_id"],
                        prepare_id,
                        intent["version"],
                    ),
                )
                if cur.rowcount != 1:
                    raise RuntimeError("prepare intent version changed during readiness renewal")
                cur.execute(
                    _UPDATE_INSTANCE_READY_AT_SQL,
                    (
                        now_us,
                        instance_id,
                        generation,
                        inst["version"],
                    ),
                )
                if cur.rowcount != 1:
                    raise RuntimeError("engine_instances version changed during readiness renewal")

                summary = {
                    "instance_id": instance_id,
                    "instance_generation": generation,
                    "outcome": "renewed",
                    "prior_state": prior_state,
                    "verified_at_us": refreshed.verified_at_us,
                    "expires_at_us": refreshed.expires_at_us,
                }
            except BaseException:
                cur.close()
                conn.rollback()
                conn.close()
                raise

            def commit_cb() -> None:
                try:
                    cur.close()
                    conn.commit()
                finally:
                    conn.close()

            def rollback_cb() -> None:
                try:
                    cur.close()
                    conn.rollback()
                finally:
                    conn.close()

            return summary, commit_cb, rollback_cb

        return self.execute_fenced_write(work)

    # --- Loop 2: Fenced Lease Reconciliation (15s) ----------------------------

    def run_lease_reconcile_once_sync(self) -> dict[str, int]:
        """Sweep expired reserved admission leases under the Level 0 + §7.1 fence."""
        if self.settings.quarantine_release_database_url is None:
            return {"candidates": 0, "released": 0, "replayed": 0, "refused": 0}
        release_dsn = self.settings.quarantine_release_database_url.get_secret_value()
        read_conn = self._open_work_connection(release_dsn)
        try:
            read_conn.read_only = True
            with read_conn.cursor() as cur:
                cur.execute(
                    "SELECT set_config('statement_timeout', ?, true)",
                    (f"{self.settings.statement_timeout_ms}ms",),
                )
                now_us = now_us_for(cast(ClockReader, cur))
                rows = candidate_rows(
                    cur,
                    now_us=now_us,
                    limit=self.settings.lease_sweep_limit,
                )
            read_conn.rollback()
        finally:
            read_conn.close()

        released = 0
        replayed = 0
        refused = 0
        for candidate in rows:
            if not self.is_leader:
                break
            lease_id = str(candidate["lease_id"])
            expected_version = int(candidate["version"])
            decision = self._release_single_lease_fenced(
                release_dsn=release_dsn,
                lease_id=lease_id,
                expected_version=expected_version,
            )
            if decision == "committed":
                released += 1
            elif decision == "replayed":
                replayed += 1
            else:
                refused += 1

        summary = {
            "candidates": len(rows),
            "released": released,
            "replayed": replayed,
            "refused": refused,
        }
        self._emit(
            {
                "event": "reconciler_lease_sweep_pass",
                "owner_id": self.owner_id,
                "fencing_token": self.fencing_token,
                **summary,
            }
        )
        return summary

    def _release_single_lease_fenced(
        self,
        *,
        release_dsn: str,
        lease_id: str,
        expected_version: int,
    ) -> str:
        def work(_lease_tx: RoleScopedTransaction) -> WorkCallbacks[str]:
            conn = self._open_work_connection(release_dsn)
            cur = conn.cursor()
            try:
                cur.execute(
                    "SELECT set_config('statement_timeout', ?, true)",
                    (f"{self.settings.statement_timeout_ms}ms",),
                )
                try:
                    res = release_in_transaction(
                        cast(LeaseCursor, cur),
                        ReleaseLease(lease_id, expected_version),
                        clock=lambda: now_us_for(cast(ClockReader, cur)),
                    )
                    outcome = res.outcome
                except LeaseRejectedError:
                    cur.close()
                    conn.rollback()
                    conn.close()
                    return "refused", lambda: None, lambda: None
            except BaseException:
                cur.close()
                conn.rollback()
                conn.close()
                raise

            def commit_cb() -> None:
                try:
                    cur.close()
                    conn.commit()
                finally:
                    conn.close()

            def rollback_cb() -> None:
                try:
                    cur.close()
                    conn.rollback()
                finally:
                    conn.close()

            return outcome, commit_cb, rollback_cb

        return self.execute_fenced_write(work)

    # --- Loop 3: Cancellation Reconciliation (15s) ----------------------------

    async def run_cancellation_reconcile_once(self) -> dict[str, int]:
        if self._cancellation_runtime is None or not self.is_leader:
            return {"claimed": 0, "settled": 0}
        # Verify Level 0 leadership & post-probe authority before running the batch.
        await asyncio.to_thread(
            self.execute_fenced_write,
            lambda _tx: (True, lambda: None, lambda: None),
        )
        batch = await self._cancellation_runtime.run_once()
        summary = {
            "claimed": batch.claimed,
            "settled": batch.settled,
        }
        self._emit(
            {
                "event": "reconciler_cancellation_pass",
                "owner_id": self.owner_id,
                "fencing_token": self.fencing_token,
                **summary,
            }
        )
        return summary

    # --- Loop 4: Runtime Audit & Readiness TTL Metrics (120s) -----------------

    def run_runtime_audit_once_sync(self) -> dict[str, Any]:
        """Evaluate runtime invariants and refresh Prometheus violation & TTL gauges."""
        violations: dict[str, int] = {}
        ttls: dict[tuple[str, int, str], int] = {}

        if self.settings.quarantine_release_database_url is not None:
            rel_conn = self._open_work_connection(
                self.settings.quarantine_release_database_url.get_secret_value()
            )
            try:
                rel_conn.read_only = True
                with rel_conn.cursor() as cur:
                    now_us = now_us_for(cast(ClockReader, cur))
                    q_res = evaluate_quarantine(
                        cur,
                        read_leases=quarantined_leases,
                        count_attempts=quarantined_attempt_count,
                    )
                    u_res = evaluate_unsettled_leases(
                        cur,
                        now_us=now_us,
                        limit=self.settings.runtime_audit_lease_limit,
                        read_candidates=candidate_rows,
                    )
                    violations[q_res.check] = len(q_res.problems)
                    violations[u_res.check] = len(u_res.problems)
                rel_conn.rollback()
            finally:
                rel_conn.close()

        if self.settings.readiness_cancellation_dsn is not None:
            cancel_conn = self._open_work_connection(
                self.settings.readiness_cancellation_dsn.get_secret_value()
            )
            try:
                cancel_conn.read_only = True
                with cancel_conn.cursor() as cur:
                    a_res = evaluate_abandoned_judgments(
                        cur,
                        read_ledger=abandoned_judgments,
                    )
                    violations[a_res.check] = len(a_res.problems)
                cancel_conn.rollback()
            finally:
                cancel_conn.close()

        if self.settings.registration_database_url is not None:
            reg_dsn = self.settings.registration_database_url.get_secret_value()
            g_rows = generation_agreement_rows(reg_dsn, self.settings.database_schema)
            g_res = check_generation_agreement(g_rows)
            violations[g_res.check] = len(g_res.problems)

            rd_conn = self._open_work_connection(reg_dsn)
            try:
                rd_conn.read_only = True
                with rd_conn.cursor() as cur:
                    cur.execute(_AUDIT_READINESS_QUERY_SQL)
                    projection_rows = [dict(row) for row in cur.fetchall()]
                    now_us = now_us_for(cast(ClockReader, cur))
                rd_conn.rollback()
            finally:
                rd_conn.close()

            entries = readiness_report(
                projection_rows,
                now_us=now_us,
                warn_within_us=self.settings.readiness_warn_within_seconds * 1_000_000,
            )
            for entry in entries:
                rem = entry.get("remaining_seconds")
                ttls[
                    (
                        str(entry["instance_id"]),
                        int(entry["instance_generation"]),
                        str(entry["readiness_state"]),
                    )
                ] = 0 if rem is None else int(rem)

        if self.settings.engine_health_url:
            e_res = check_engine_reachability(self.settings.engine_health_url)
            violations[e_res.check] = len(e_res.problems)

        with self._state_lock:
            self._metrics.invariant_violations = violations
            self._metrics.readiness_ttl_remaining_seconds = ttls

        total_violations = sum(violations.values())
        self._emit(
            {
                "event": "reconciler_runtime_audit_pass",
                "owner_id": self.owner_id,
                "fencing_token": self.fencing_token,
                "total_violations": total_violations,
                "violations": violations,
                "ready_instances": len(ttls),
            }
        )
        return {"total_violations": total_violations, "violations": violations}

    # --- Asyncio Orchestration & HTTP 8081 Server -----------------------------

    async def _sleep_until_or_stop(self, stop: asyncio.Event, delay: float) -> None:
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=max(0.05, delay))

    async def _leader_lease_loop(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await asyncio.to_thread(self.acquire_or_renew_lease_sync)
            except Exception as exc:
                _LOG.warning("Leader lease tick failed: %s", type(exc).__name__)
                self._step_down(reason="lease_loop_exception")
            await self._sleep_until_or_stop(stop, self.settings.renew_interval_seconds)

    async def _periodic_leader_loop(
        self,
        stop: asyncio.Event,
        *,
        loop_name: str,
        interval_seconds: float,
        runner: Callable[[], Any],
        is_coro: bool = False,
    ) -> None:
        while not stop.is_set():
            if self.is_leader:
                try:
                    if is_coro:
                        await runner()
                    else:
                        await asyncio.to_thread(runner)
                    self.mark_loop_completed(loop_name)
                except FencedWriteAbortedError:
                    pass
                except Exception as exc:
                    _LOG.warning("Reconciler loop %s failed: %s", loop_name, type(exc).__name__)
            await self._sleep_until_or_stop(stop, interval_seconds)

    async def run(self, stop: asyncio.Event) -> None:
        tasks: list[asyncio.Task[None]] = [
            asyncio.create_task(self._leader_lease_loop(stop), name="reconciler-lease"),
        ]
        intervals = self.enabled_loop_intervals()
        if LOOP_READINESS_RENEW in intervals:
            tasks.append(
                asyncio.create_task(
                    self._periodic_leader_loop(
                        stop,
                        loop_name=LOOP_READINESS_RENEW,
                        interval_seconds=intervals[LOOP_READINESS_RENEW],
                        runner=self.run_readiness_renew_once_sync,
                    ),
                    name=LOOP_READINESS_RENEW,
                )
            )
        if LOOP_LEASE_RECONCILE in intervals:
            tasks.append(
                asyncio.create_task(
                    self._periodic_leader_loop(
                        stop,
                        loop_name=LOOP_LEASE_RECONCILE,
                        interval_seconds=intervals[LOOP_LEASE_RECONCILE],
                        runner=self.run_lease_reconcile_once_sync,
                    ),
                    name=LOOP_LEASE_RECONCILE,
                )
            )
        if LOOP_CANCELLATION_RECONCILE in intervals:
            tasks.append(
                asyncio.create_task(
                    self._periodic_leader_loop(
                        stop,
                        loop_name=LOOP_CANCELLATION_RECONCILE,
                        interval_seconds=intervals[LOOP_CANCELLATION_RECONCILE],
                        runner=self.run_cancellation_reconcile_once,
                        is_coro=True,
                    ),
                    name=LOOP_CANCELLATION_RECONCILE,
                )
            )
        if LOOP_RUNTIME_AUDIT in intervals:
            tasks.append(
                asyncio.create_task(
                    self._periodic_leader_loop(
                        stop,
                        loop_name=LOOP_RUNTIME_AUDIT,
                        interval_seconds=intervals[LOOP_RUNTIME_AUDIT],
                        runner=self.run_runtime_audit_once_sync,
                    ),
                    name=LOOP_RUNTIME_AUDIT,
                )
            )
        try:
            await stop.wait()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _handle_http_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            raw_line = await asyncio.wait_for(reader.readline(), timeout=2.0)
            while True:
                hdr = await asyncio.wait_for(reader.readline(), timeout=2.0)
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            parts = raw_line.decode("latin-1", errors="replace").strip().split()
            method = parts[0] if len(parts) >= 1 else "GET"
            path = parts[1].split("?", 1)[0] if len(parts) >= 2 else "/"

            if method not in ("GET", "HEAD"):
                status, content_type, body = (
                    405,
                    "application/json",
                    b'{"error":"method_not_allowed"}',
                )
            elif path == "/livez":
                payload = {
                    "alive": True,
                    "owner_id": self.owner_id,
                    "is_leader": self.is_leader,
                    "fencing_token": self.fencing_token,
                }
                status, content_type, body = (
                    200,
                    "application/json",
                    json.dumps(payload, separators=(",", ":")).encode("utf-8"),
                )
            elif path == "/readyz":
                status, ready_payload = self.readiness_status()
                content_type = "application/json"
                body = json.dumps(ready_payload, separators=(",", ":")).encode("utf-8")
            elif path == "/metrics":
                status = 200
                content_type = "text/plain; version=0.0.4; charset=utf-8"
                body = self.render_prometheus_metrics().encode("utf-8")
            else:
                status, content_type, body = 404, "application/json", b'{"error":"not_found"}'

            reason = {
                200: "OK",
                404: "Not Found",
                405: "Method Not Allowed",
                503: "Service Unavailable",
            }.get(status, "OK")
            response_head = (
                f"HTTP/1.1 {status} {reason}\r\n"
                f"Content-Type: {content_type}\r\n"
                f"Content-Length: {len(body)}\r\n"
                "Connection: close\r\n\r\n"
            ).encode("ascii")
            writer.write(response_head if method == "HEAD" else response_head + body)
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()
            with suppress(Exception):
                await writer.wait_closed()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="speechnexus-reconciler",
        description=(
            "Run the 2-replica leader-elected SpeechNexus reconciler daemon fenced by "
            "speech.reconciler_leases and ADR 0016 §7.1 post-lock authority probes."
        ),
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Acquire leadership and run one pass of every enabled loop, then exit.",
    )
    return parser


async def _serve(settings: ReconcilerWorkerSettings, *, once: bool) -> int:
    daemon = ReconcilerDaemon(settings)
    await daemon.open()
    try:
        if once:
            elected = await asyncio.to_thread(daemon.acquire_or_renew_lease_sync)
            if not elected:
                return 0
            intervals = daemon.enabled_loop_intervals()
            if LOOP_READINESS_RENEW in intervals:
                await asyncio.to_thread(daemon.run_readiness_renew_once_sync)
                daemon.mark_loop_completed(LOOP_READINESS_RENEW)
            if LOOP_LEASE_RECONCILE in intervals:
                await asyncio.to_thread(daemon.run_lease_reconcile_once_sync)
                daemon.mark_loop_completed(LOOP_LEASE_RECONCILE)
            if LOOP_CANCELLATION_RECONCILE in intervals:
                await daemon.run_cancellation_reconcile_once()
                daemon.mark_loop_completed(LOOP_CANCELLATION_RECONCILE)
            if LOOP_RUNTIME_AUDIT in intervals:
                await asyncio.to_thread(daemon.run_runtime_audit_once_sync)
                daemon.mark_loop_completed(LOOP_RUNTIME_AUDIT)
            return 0

        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with suppress(NotImplementedError):
                loop.add_signal_handler(sig, stop.set)
        await daemon.run(stop)
        return 0
    finally:
        await daemon.close()


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    refuse_unrecognised_prefixed_environment(
        ReconcilerWorkerSettings,
        "speechnexus-reconciler",
        planes=PLANES,
    )
    settings = ReconcilerWorkerSettings()
    return asyncio.run(_serve(settings, once=args.once))


if __name__ == "__main__":
    raise SystemExit(main())

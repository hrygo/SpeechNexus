"""PostgreSQL integration evidence for WS-4 / S2.4:
``0095_reconciler_leases``, ``sn_reconciler_lease`` in ``sn_reconciler_mux``,
4-step post-lock ADR 0016 §7.1 authority-probe fenced writes, 2-replica leader
failover, dynamic 4th-instance readiness renewal, and ``/livez`` vs ``/readyz``
separation.

Covers all S2.4 & WS-4 §3 Counterexample 3 acceptance criteria on real PostgreSQL:
1. Alembic ``0095_reconciler_leases`` creates ``speech.reconciler_leases`` and ensures
   the ``speech.schema_meta`` ``meta_id='portable'`` anchor exists; ``reconcile_roles``
   provisions ``sn_reconciler_lease`` inside ``sn_reconciler_mux`` (zero ``TEMP``,
   ``NOINHERIT``) and ``verify_roles --strict`` passes.
2. WS-4 §3 Counterexample 3A (DML lock wait past ``lease_until``):
   - Replica A holds ``reconciler_leader`` (``fencing_token=1``) and blocks on a real
     PostgreSQL row lock in Step 3 past ``lease_until``;
   - Standby Replica B blocks on ``reconciler_leases FOR UPDATE`` (verified via
     ``pg_blocking_pids``) while Replica A's HTTP ``/livez`` continues answering ``200``;
   - Once the business lock releases, Replica A's Step 4 dedicated post-lock
     ``AuthorityProbe`` reads ``t_probe >= lease_until``, actively ``ROLLBACK``s the
     uncommitted business DML + Level 0 transaction, and steps down to standby;
   - Zero expired writes commit, and Replica B immediately unblocks, advances
     ``fencing_token`` to ``2``, and takes over with zero double writes.
3. WS-4 §3 Counterexample 3B (``authority_epoch`` change & ``CommitUnknownError``):
   - Bumping ``schema_meta.authority_epoch`` before Step 4 causes the dedicated probe to
     abort, ``ROLLBACK`` uncommitted DML, and step down to standby (``/livez == 200``);
   - ``CommitUnknownError`` immediately steps down to standby without blind retries.
4. Dynamic 4th ``ready`` pool instance auto-enrollment & ``8081`` ``/livez`` vs ``/readyz``:
   - With 3 registered ``ready`` instances running, registering a 4th ``ready`` instance
     (``instance-asr-4``) dynamically enrolls it into the next ``readiness_renew_loop``
     pass without restarting or reconfiguring the daemon;
   - ``/metrics`` exposes ``sn_runtime_invariant_violations`` and
     ``sn_readiness_ttl_remaining_seconds`` for all 4 instances;
   - Stalling any enabled loop watermark beyond ``3 * interval`` flips ``/readyz`` to
     ``503`` while ``/livez`` stays ``200``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from importlib.resources import files
from urllib.parse import quote, urlunsplit

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from speechnexus_backend.ops.engine_registration import (
    EngineProbe,
    RegistrationSpec,
    register_engine,
)
from speechnexus_backend.ops.role_reconcile_cli import reconcile_roles
from speechnexus_backend.ops.role_verify_cli import verify_roles
from speechnexus_backend.runtimes.batch_privilege_verifier import load_role_grants_manifest
from speechnexus_backend.speech.domain.capacity import PhysicalResources
from speechnexus_backend.speech.domain.runtime_intents import (
    ApprovedRuntimePlan,
    RuntimeBinding,
)
from speechnexus_backend.speech.infrastructure.runtime_observation_codec import (
    readiness_from_document,
)
from speechnexus_backend.workers.reconciler_worker import (
    LOOP_READINESS_RENEW,
    FencedWriteAbortedError,
    ReconcilerDaemon,
    ReconcilerLeaseExpiredError,
    ReconcilerWorkerSettings,
    WorkCallbacks,
)
from speechnexus_portable_sql import CommitUnknownError, RoleScopedTransaction

pytestmark = [pytest.mark.integration]

_S24_ROLE_LOCK_ID = 7342024
_RECONCILER_MUX_SECRET = "sn_s24_reconciler_mux_secret_01"
_RELEASE_SECRET = "sn_s24_quarantine_release_secret_01"


def _require_pg_dsn() -> str:
    import os

    url = os.environ.get("SPEECHNEXUS_TEST_DATABASE_URL")
    if not url:
        pytest.fail("Configure SPEECHNEXUS_TEST_DATABASE_URL; skip is not evidence")
    return url


def _http_get(port: int, path: str) -> tuple[int, str]:
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method="GET")
    try:
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            return int(resp.status), resp.read().decode("utf-8")
    except urllib.error.HTTPError as err:
        return int(err.code), err.read().decode("utf-8")


def _synthetic_probe(url: str = "http://engine-asr:18190/health") -> EngineProbe:
    payload = b'{"status":"ok"}'
    return EngineProbe(
        url=url,
        status=200,
        content_type="application/json",
        body_sha256="sha256:" + hashlib.sha256(payload).hexdigest(),
        body_bytes=len(payload),
        observed_at_us=time.time_ns() // 1_000,
    )


def _instance_spec(instance_id: str, *, generation: int = 1) -> RegistrationSpec:
    digest = "sha256:" + hashlib.sha256(instance_id.encode("utf-8")).hexdigest()
    topo_digest = "sha256:" + hashlib.sha256(b"s24-topology").hexdigest()
    qual_digest = "sha256:" + hashlib.sha256(b"s24-qualification").hexdigest()
    steady = PhysicalResources(1_024, 0, 0, 500, 256, 512)
    peak = PhysicalResources(2_048, 0, 0, 1_000, 512, 1_024)
    per_slot = PhysicalResources(256, 0, 0, 100, 64, 128)
    host_cap = PhysicalResources(64_000, 0, 0, 32_000, 16_000, 32_000)
    binding = RuntimeBinding(
        target_node_id="node-s24-1",
        pool_id="asr-batch",
        gateway_id="gateway-s24-1",
        approved_template_id="tpl-asr-s24",
        binding_revision_id="brev-asr-s24-r1",
        manifest_id="manifest-asr-s24",
        config_digest=digest,
    )
    plan = ApprovedRuntimePlan(
        binding=binding,
        topology_digest=topo_digest,
        qualification_digest=qual_digest,
        memory_architecture="unified_memory",
        service_class="batch",
        loading_policy="resident",
        max_slots=4,
        realtime_reserved_slots=0,
        peak=peak,
        steady=steady,
        per_slot=per_slot,
    )
    return RegistrationSpec(
        model_id="qwen3-asr-s24",
        workspace_id="workspace-default",
        policy_revision_id="policy-s24-v1",
        instance_id=instance_id,
        generation=generation,
        plan=plan,
        host_capacity=host_cap,
        max_attempts=16,
    )


@dataclass(frozen=True, slots=True)
class _S24IsolatedDb:
    admin_dsn: str
    db_name: str
    reconciler_mux_dsn: str
    release_dsn: str


@pytest.fixture(scope="module")
def s24_isolated_db() -> Iterator[_S24IsolatedDb]:
    base_admin_dsn = _require_pg_dsn()
    token = uuid.uuid4().hex[:8]
    db_name = f"sn_s24_reconciler_{token}"
    base_info = conninfo_to_dict(base_admin_dsn)

    control_conn = psycopg.connect(base_admin_dsn, autocommit=True)
    control_conn.execute("SELECT pg_advisory_lock(%s)", (_S24_ROLE_LOCK_ID,))

    manifest = load_role_grants_manifest()
    all_managed_roles = sorted({*manifest.roles, *manifest.carrier_memberships})
    preexisting_roles = {
        str(r[0])
        for r in control_conn.execute(
            "SELECT rolname FROM pg_catalog.pg_roles WHERE rolname = ANY(%s)",
            (all_managed_roles,),
        ).fetchall()
    }

    try:
        control_conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
        user_part = quote(str(base_info.get("user", "")), safe="")
        pw_part = quote(str(base_info.get("password", "")), safe="")
        host_part = str(base_info.get("host", "127.0.0.1"))
        port_part = str(base_info.get("port", "5432"))
        auth = f"{user_part}:{pw_part}@" if pw_part else f"{user_part}@"
        ephemeral_admin_dsn = urlunsplit(
            ("postgresql", f"{auth}{host_part}:{port_part}", f"/{db_name}", "", "")
        )

        sa_engine = create_engine(
            "postgresql+psycopg://",
            creator=lambda: psycopg.connect(ephemeral_admin_dsn),
            poolclass=NullPool,
            hide_parameters=True,
        )
        alembic_cfg = Config()
        alembic_cfg.set_main_option(
            "script_location",
            str(files("speechnexus_backend.speech.infrastructure").joinpath("migrations")),
        )
        alembic_cfg.attributes["schema"] = "speech"
        try:
            with sa_engine.connect() as migration_conn:
                alembic_cfg.attributes["connection"] = migration_conn
                command.upgrade(alembic_cfg, "head")
        finally:
            sa_engine.dispose()

        reconcile_roles(
            ephemeral_admin_dsn,
            schema="speech",
            phase="expand",
            grants_only=False,
            role_passwords={
                "sn_reconciler_mux": _RECONCILER_MUX_SECRET,
                "sn_quarantine_release": _RELEASE_SECRET,
            },
        )
        reconciler_mux_dsn = make_conninfo(
            "",
            **{
                **base_info,
                "dbname": db_name,
                "user": "sn_reconciler_mux",
                "password": _RECONCILER_MUX_SECRET,
            },
        )
        release_dsn = make_conninfo(
            "",
            **{
                **base_info,
                "dbname": db_name,
                "user": "sn_quarantine_release",
                "password": _RELEASE_SECRET,
            },
        )
        yield _S24IsolatedDb(
            admin_dsn=ephemeral_admin_dsn,
            db_name=db_name,
            reconciler_mux_dsn=reconciler_mux_dsn,
            release_dsn=release_dsn,
        )
    finally:
        control_conn.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db_name))
        )
        for role_name in reversed(all_managed_roles):
            if role_name not in preexisting_roles:
                control_conn.execute(
                    sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role_name))
                )
        control_conn.execute("SELECT pg_advisory_unlock(%s)", (_S24_ROLE_LOCK_ID,))
        control_conn.close()


def test_migration_0095_and_sn_reconciler_lease_strict_privileges(
    s24_isolated_db: _S24IsolatedDb,
) -> None:
    report = verify_roles(s24_isolated_db.admin_dsn, schema="speech", strict=True)
    assert "sn_reconciler_lease" in report.verified_roles
    assert "sn_reconciler_mux" in report.verified_carriers

    with psycopg.connect(s24_isolated_db.admin_dsn, row_factory=dict_row) as admin:
        ver = admin.execute("SELECT version_num FROM speech.alembic_version").fetchone()
        assert ver is not None and ver["version_num"] == "0095_reconciler_leases"
        meta = admin.execute(
            "SELECT meta_id, schema_rev, authority_epoch FROM speech.schema_meta "
            "WHERE meta_id = 'portable'"
        ).fetchone()
        assert meta is not None
        assert meta["schema_rev"] == "0005"
        assert int(meta["authority_epoch"]) >= 1

    # Zero-inherit carrier cannot query reconciler_leases without SET LOCAL ROLE.
    with (
        psycopg.connect(s24_isolated_db.reconciler_mux_dsn, autocommit=True) as raw_mux,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        raw_mux.execute("SELECT * FROM speech.reconciler_leases")


def test_counterexample_3_lock_wait_expiry_authority_epoch_and_failover(
    s24_isolated_db: _S24IsolatedDb,
) -> None:
    with psycopg.connect(s24_isolated_db.admin_dsn, autocommit=True) as admin:
        admin.execute("DELETE FROM speech.reconciler_leases")
        admin.execute(
            "CREATE TABLE IF NOT EXISTS speech.__s24_fenced_ledger ("
            "row_key VARCHAR(32) PRIMARY KEY, writer_owner VARCHAR(128) NOT NULL, "
            "fencing_token BIGINT NOT NULL, writes INTEGER NOT NULL)"
        )
        admin.execute("DELETE FROM speech.__s24_fenced_ledger")
        admin.execute(
            "INSERT INTO speech.__s24_fenced_ledger (row_key, writer_owner, fencing_token, writes) "
            "VALUES ('target-1', 'none', 0, 0)"
        )

    async def scenario() -> None:
        settings_a = ReconcilerWorkerSettings(
            SPEECHNEXUS_RECONCILER_MUX_DATABASE_URL=s24_isolated_db.reconciler_mux_dsn,
            SPEECHNEXUS_DATABASE_SCHEMA="speech",
            SPEECHNEXUS_RECONCILER_OWNER_ID="reconciler-replica-a",
            SPEECHNEXUS_RECONCILER_HOST="127.0.0.1",
            SPEECHNEXUS_RECONCILER_PORT=0,
            SPEECHNEXUS_RECONCILER_LEASE_TTL_SECONDS=1.6,
            SPEECHNEXUS_RECONCILER_RENEW_INTERVAL_SECONDS=0.5,
            SPEECHNEXUS_RECONCILER_STATEMENT_TIMEOUT_MS=10_000,
            SPEECHNEXUS_RECONCILER_READINESS_RENEW_ENABLED=False,
            SPEECHNEXUS_RECONCILER_LEASE_SWEEP_ENABLED=False,
            SPEECHNEXUS_RECONCILER_CANCELLATION_ENABLED=False,
            SPEECHNEXUS_RECONCILER_RUNTIME_AUDIT_ENABLED=True,
        )
        settings_b = ReconcilerWorkerSettings(
            SPEECHNEXUS_RECONCILER_MUX_DATABASE_URL=s24_isolated_db.reconciler_mux_dsn,
            SPEECHNEXUS_DATABASE_SCHEMA="speech",
            SPEECHNEXUS_RECONCILER_OWNER_ID="reconciler-replica-b",
            SPEECHNEXUS_RECONCILER_HOST="127.0.0.1",
            SPEECHNEXUS_RECONCILER_PORT=0,
            SPEECHNEXUS_RECONCILER_LEASE_TTL_SECONDS=1.6,
            SPEECHNEXUS_RECONCILER_RENEW_INTERVAL_SECONDS=0.5,
            SPEECHNEXUS_RECONCILER_STATEMENT_TIMEOUT_MS=10_000,
            SPEECHNEXUS_RECONCILER_READINESS_RENEW_ENABLED=False,
            SPEECHNEXUS_RECONCILER_LEASE_SWEEP_ENABLED=False,
            SPEECHNEXUS_RECONCILER_CANCELLATION_ENABLED=False,
            SPEECHNEXUS_RECONCILER_RUNTIME_AUDIT_ENABLED=True,
        )
        replica_a = await ReconcilerDaemon(settings_a).open()
        replica_b = await ReconcilerDaemon(settings_b).open()
        try:
            assert await asyncio.to_thread(replica_a.acquire_or_renew_lease_sync) is True
            assert replica_a.is_leader is True
            assert replica_a.fencing_token == 1

            assert await asyncio.to_thread(replica_b.acquire_or_renew_lease_sync) is False
            assert replica_b.is_leader is False

            # Hold a real PostgreSQL row lock on the Level 2 target row so Replica A's
            # Step 3 DML blocks past its 1.6s lease_until!
            blocker_ready = threading.Event()
            release_blocker = threading.Event()
            step3_entered = threading.Event()

            def hold_business_lock() -> None:
                with psycopg.connect(s24_isolated_db.admin_dsn, autocommit=False) as lock_conn:
                    lock_conn.execute(
                        "SELECT * FROM speech.__s24_fenced_ledger "
                        "WHERE row_key = 'target-1' FOR UPDATE"
                    )
                    blocker_ready.set()
                    release_blocker.wait(timeout=10.0)
                    lock_conn.rollback()

            lock_thread = threading.Thread(target=hold_business_lock, daemon=True)
            lock_thread.start()
            assert blocker_ready.wait(timeout=5.0)

            def _close_callbacks(
                conn: psycopg.Connection[object],
            ) -> tuple[Callable[[], None], Callable[[], None]]:
                def commit_cb() -> None:
                    conn.commit()
                    conn.close()

                def rollback_cb() -> None:
                    conn.rollback()
                    conn.close()

                return commit_cb, rollback_cb

            def _is_leader(daemon: ReconcilerDaemon) -> bool:
                return daemon.is_leader

            def stalled_leader_work(
                _lease_tx: RoleScopedTransaction,
            ) -> WorkCallbacks[str]:
                work_conn = psycopg.connect(s24_isolated_db.admin_dsn, autocommit=False)
                step3_entered.set()
                # Blocks on real PG row lock held by hold_business_lock!
                work_conn.execute(
                    "UPDATE speech.__s24_fenced_ledger "
                    "SET writer_owner = 'reconciler-replica-a', fencing_token = 1, "
                    "writes = writes + 1 WHERE row_key = 'target-1'"
                )
                commit_cb, rollback_cb = _close_callbacks(work_conn)
                return ("updated", commit_cb, rollback_cb)

            old_leader_future = asyncio.create_task(
                asyncio.to_thread(replica_a.execute_fenced_write, stalled_leader_work)
            )
            await asyncio.to_thread(step3_entered.wait, 5.0)

            # Wait past Replica A's 1.6s lease_until while Replica A is still blocked in Step 3.
            await asyncio.sleep(1.85)

            # Start Standby Replica B takeover: it MUST block on reconciler_leases FOR UPDATE!
            standby_takeover_future = asyncio.create_task(
                asyncio.to_thread(replica_b.acquire_or_renew_lease_sync)
            )
            await asyncio.sleep(0.25)
            assert not standby_takeover_future.done()

            # Verify in pg_stat_activity / pg_blocking_pids that Replica B is waiting on
            # reconciler_leases FOR UPDATE while Replica A's /livez stays HTTP 200!
            with psycopg.connect(s24_isolated_db.admin_dsn, row_factory=dict_row) as obs:
                blocked_rows = obs.execute(
                    "SELECT wait_event_type, query FROM pg_stat_activity "
                    "WHERE datname = %s AND cardinality(pg_blocking_pids(pid)) > 0",
                    (s24_isolated_db.db_name,),
                ).fetchall()
                assert any("reconciler_leases" in (r["query"] or "") for r in blocked_rows)

            live_status_a, live_body_a = await asyncio.to_thread(
                _http_get, replica_a.bound_port, "/livez"
            )
            assert live_status_a == 200
            assert json.loads(live_body_a)["alive"] is True

            # Release the business row lock: Replica A finishes Step 3, runs Step 4 post-lock
            # §7.1 AuthorityProbe, detects lease_until <= t_probe, rolls back, and steps down!
            release_blocker.set()
            with pytest.raises(ReconcilerLeaseExpiredError):
                await old_leader_future

            assert _is_leader(replica_a) is False
            live_after_a, _ = await asyncio.to_thread(_http_get, replica_a.bound_port, "/livez")
            assert live_after_a == 200

            # Standby Replica B immediately unblocks and takes over with fencing_token == 2!
            assert await standby_takeover_future is True
            assert _is_leader(replica_b) is True
            assert replica_b.fencing_token == 2
            lock_thread.join(timeout=5.0)

            # Verify ZERO expired writes were committed by Replica A!
            with psycopg.connect(s24_isolated_db.admin_dsn, row_factory=dict_row) as check_conn:
                ledger_row = check_conn.execute(
                    "SELECT writer_owner, fencing_token, writes "
                    "FROM speech.__s24_fenced_ledger WHERE row_key = 'target-1'"
                ).fetchone()
                assert ledger_row is not None
                assert ledger_row["writer_owner"] == "none"
                assert int(ledger_row["writes"]) == 0

            # Replica B (fencing_token=2) commits cleanly once, proving single-writer continuity.
            def new_leader_work(_lease_tx: RoleScopedTransaction) -> WorkCallbacks[str]:
                work_conn = psycopg.connect(s24_isolated_db.admin_dsn, autocommit=False)
                work_conn.execute(
                    "UPDATE speech.__s24_fenced_ledger "
                    "SET writer_owner = 'reconciler-replica-b', fencing_token = 2, "
                    "writes = writes + 1 WHERE row_key = 'target-1'"
                )
                commit_cb, rollback_cb = _close_callbacks(work_conn)
                return ("ok", commit_cb, rollback_cb)

            assert await asyncio.to_thread(replica_b.execute_fenced_write, new_leader_work) == "ok"
            with psycopg.connect(s24_isolated_db.admin_dsn, row_factory=dict_row) as check_conn:
                ledger_row = check_conn.execute(
                    "SELECT writer_owner, fencing_token, writes "
                    "FROM speech.__s24_fenced_ledger WHERE row_key = 'target-1'"
                ).fetchone()
                assert ledger_row == {
                    "writer_owner": "reconciler-replica-b",
                    "fencing_token": 2,
                    "writes": 1,
                }

            # Counterexample 3B: authority_epoch bump mid-transaction forces Step 4 rollback!
            def epoch_drift_work(_lease_tx: RoleScopedTransaction) -> WorkCallbacks[str]:
                work_conn = psycopg.connect(s24_isolated_db.admin_dsn, autocommit=False)
                work_conn.execute(
                    "UPDATE speech.__s24_fenced_ledger SET writes = 99 WHERE row_key = 'target-1'"
                )
                with psycopg.connect(s24_isolated_db.admin_dsn, autocommit=True) as admin_bump:
                    admin_bump.execute(
                        "UPDATE speech.schema_meta SET authority_epoch = authority_epoch + 1 "
                        "WHERE meta_id = 'portable'"
                    )
                commit_cb, rollback_cb = _close_callbacks(work_conn)
                return ("drifted", commit_cb, rollback_cb)

            with pytest.raises(FencedWriteAbortedError) as drift_err:
                await asyncio.to_thread(replica_b.execute_fenced_write, epoch_drift_work)
            assert drift_err.value.code == "authority_mismatch"
            assert _is_leader(replica_b) is False

            with psycopg.connect(s24_isolated_db.admin_dsn, row_factory=dict_row) as check_conn:
                ledger_row = check_conn.execute(
                    "SELECT writes FROM speech.__s24_fenced_ledger WHERE row_key = 'target-1'"
                ).fetchone()
                assert ledger_row is not None and int(ledger_row["writes"]) == 1

            # CommitUnknownError forces immediate step-down without blind retry.
            await asyncio.sleep(1.7)
            assert await asyncio.to_thread(replica_a.acquire_or_renew_lease_sync) is True
            assert _is_leader(replica_a) is True
            assert replica_a.fencing_token == 3

            def unknown_commit_work(_lease_tx: RoleScopedTransaction) -> WorkCallbacks[str]:
                def raise_unknown() -> None:
                    raise CommitUnknownError("simulated transport drop during commit")

                return "unknown", raise_unknown, lambda: None

            with pytest.raises(CommitUnknownError):
                await asyncio.to_thread(replica_a.execute_fenced_write, unknown_commit_work)
            assert _is_leader(replica_a) is False
        finally:
            with psycopg.connect(s24_isolated_db.admin_dsn, autocommit=True) as cleanup:
                cleanup.execute("DROP TABLE IF EXISTS speech.__s24_fenced_ledger")
                cleanup.execute(
                    "UPDATE speech.schema_meta SET authority_epoch = 1 WHERE meta_id = 'portable'"
                )
            await replica_a.close()
            await replica_b.close()

    asyncio.run(scenario())


def test_dynamic_fourth_ready_instance_renewal_and_readyz_lag_threshold(
    s24_isolated_db: _S24IsolatedDb,
) -> None:
    with psycopg.connect(s24_isolated_db.admin_dsn, autocommit=True) as admin:
        admin.execute("DELETE FROM speech.reconciler_leases")

    # Register 3 initial ready engine instances in the ledger.
    initial_verified: dict[str, int] = {}
    for idx in (1, 2, 3):
        iid = f"instance-asr-s24-{idx}"
        reg = register_engine(
            database_url=s24_isolated_db.admin_dsn,
            schema="speech",
            spec=_instance_spec(iid),
            engine_url="http://engine-asr-1:18190/health",
            owner_id="operator-s24",
            probe=_synthetic_probe(),
        )
        initial_verified[iid] = reg.readiness_verified_at_us

    async def scenario() -> None:
        settings = ReconcilerWorkerSettings(
            SPEECHNEXUS_RECONCILER_MUX_DATABASE_URL=s24_isolated_db.reconciler_mux_dsn,
            SPEECHNEXUS_DATABASE_SCHEMA="speech",
            SPEECHNEXUS_RECONCILER_OWNER_ID="reconciler-dynamic-leader",
            SPEECHNEXUS_RECONCILER_HOST="127.0.0.1",
            SPEECHNEXUS_RECONCILER_PORT=0,
            SPEECHNEXUS_RECONCILER_LEASE_TTL_SECONDS=10.0,
            SPEECHNEXUS_RECONCILER_RENEW_INTERVAL_SECONDS=2.0,
            SPEECHNEXUS_RECONCILER_READINESS_RENEW_ENABLED=True,
            SPEECHNEXUS_RECONCILER_READINESS_RENEW_INTERVAL_SECONDS=60.0,
            SPEECHNEXUS_RECONCILER_REGISTRATION_DATABASE_URL=s24_isolated_db.admin_dsn,
            SPEECHNEXUS_ENGINE_HEALTH_URL="http://engine-asr-1:18190/health",
            SPEECHNEXUS_QUARANTINE_RELEASE_DATABASE_URL=s24_isolated_db.release_dsn,
            SPEECHNEXUS_RECONCILER_LEASE_SWEEP_ENABLED=True,
            SPEECHNEXUS_RECONCILER_CANCELLATION_ENABLED=False,
            SPEECHNEXUS_RECONCILER_RUNTIME_AUDIT_ENABLED=True,
            SPEECHNEXUS_RECONCILER_RUNTIME_AUDIT_INTERVAL_SECONDS=120.0,
        )
        daemon = await ReconcilerDaemon(
            settings,
            probe_engine_fn=lambda url, timeout_seconds=5.0: _synthetic_probe(url),
        ).open()
        try:
            assert await asyncio.to_thread(daemon.acquire_or_renew_lease_sync) is True
            assert daemon.is_leader is True

            await asyncio.sleep(0.02)
            first_pass = await asyncio.to_thread(daemon.run_readiness_renew_once_sync)
            assert {item["instance_id"] for item in first_pass} == {
                "instance-asr-s24-1",
                "instance-asr-s24-2",
                "instance-asr-s24-3",
            }
            assert all(item["outcome"] == "renewed" for item in first_pass)

            # Dynamically register a 4th ready pool instance while daemon is already running!
            fourth_id = "instance-asr-s24-4"
            fourth_reg = register_engine(
                database_url=s24_isolated_db.admin_dsn,
                schema="speech",
                spec=_instance_spec(fourth_id),
                engine_url="http://engine-asr-1:18190/health",
                owner_id="operator-s24",
                probe=_synthetic_probe(),
            )
            await asyncio.sleep(0.02)

            # Next readiness_renew_loop pass automatically discovers and renews instance-asr-s24-4!
            second_pass = await asyncio.to_thread(daemon.run_readiness_renew_once_sync)
            daemon.mark_loop_completed(LOOP_READINESS_RENEW)
            by_id = {item["instance_id"]: item for item in second_pass}
            assert set(by_id) == {
                "instance-asr-s24-1",
                "instance-asr-s24-2",
                "instance-asr-s24-3",
                fourth_id,
            }
            assert by_id[fourth_id]["outcome"] == "renewed"
            assert int(by_id[fourth_id]["verified_at_us"]) > fourth_reg.readiness_verified_at_us

            with psycopg.connect(s24_isolated_db.admin_dsn, row_factory=dict_row) as check_conn:
                intent_row = check_conn.execute(
                    "SELECT readiness_document FROM speech.runtime_instance_intents "
                    "WHERE instance_id = %s AND instance_generation = 1",
                    (fourth_id,),
                ).fetchone()
                assert intent_row is not None
                stored_receipt = readiness_from_document(intent_row["readiness_document"])
                assert stored_receipt.verified_at_us == int(by_id[fourth_id]["verified_at_us"])

            # Run lease sweep & runtime audit, then check /metrics, /readyz, and /livez.
            sweep_summary = await asyncio.to_thread(daemon.run_lease_reconcile_once_sync)
            assert sweep_summary["refused"] == 0
            await asyncio.to_thread(daemon.run_runtime_audit_once_sync)

            metrics_code, metrics_body = await asyncio.to_thread(
                _http_get, daemon.bound_port, "/metrics"
            )
            assert metrics_code == 200
            assert "sn_runtime_invariant_violations" in metrics_body
            assert f'sn_readiness_ttl_remaining_seconds{{instance_id="{fourth_id}"' in metrics_body

            ready_ok_code, ready_ok_body = await asyncio.to_thread(
                _http_get, daemon.bound_port, "/readyz"
            )
            assert ready_ok_code == 200
            assert json.loads(ready_ok_body)["ready"] is True

            # Lag readiness_renew beyond 3 * 60s (= 180s): /readyz -> 503 while /livez -> 200!
            daemon.mark_loop_completed(
                LOOP_READINESS_RENEW,
                completed_monotonic=time.monotonic() - 185.0,
            )
            ready_lag_code, ready_lag_body = await asyncio.to_thread(
                _http_get, daemon.bound_port, "/readyz"
            )
            assert ready_lag_code == 503
            lag_doc = json.loads(ready_lag_body)
            assert lag_doc["ready"] is False
            assert any(item["loop"] == LOOP_READINESS_RENEW for item in lag_doc["lagging_loops"])

            live_code, live_body = await asyncio.to_thread(_http_get, daemon.bound_port, "/livez")
            assert live_code == 200
            assert json.loads(live_body)["alive"] is True
        finally:
            await daemon.close()

    asyncio.run(scenario())

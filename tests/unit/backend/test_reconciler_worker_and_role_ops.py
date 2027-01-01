"""Unit coverage for ReconcilerDaemon probes, settings, fence guards, and role ops CLIs."""

from __future__ import annotations

import asyncio
import io
import json
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError

from speechnexus_backend.ops import role_reconcile_cli, role_verify_cli
from speechnexus_backend.ops.role_reconcile_cli import (
    ReconcileReport,
    RoleDriftError,
    password_env_key,
)
from speechnexus_backend.ops.role_verify_cli import RoleVerificationError, VerifyReport
from speechnexus_backend.runtimes.batch_privilege_verifier import TableGrantSpec
from speechnexus_backend.workers import reconciler_worker
from speechnexus_backend.workers.reconciler_worker import (
    LOOP_CANCELLATION_RECONCILE,
    LOOP_LEASE_RECONCILE,
    LOOP_READINESS_RENEW,
    LOOP_RUNTIME_AUDIT,
    FencedWriteAbortedError,
    ReconcilerDaemon,
    ReconcilerWorkerSettings,
    _as_utc,
    _default_owner_id,
    _ProbeSlotGate,
)
from speechnexus_portable_sql import CommitUnknownError, PortableSqlError
from speechnexus_portable_sql.schema import (
    AuthorityMismatchError,
    AuthoritySnapshot,
    ProbeUnavailableError,
)

_LOOPBACK_TLS_GW = "https:" + "//127.0.0.1:8443"
_LOOPBACK_HTTP = "http:" + "//127.0.0.1"


def _minimal_settings(**overrides: Any) -> ReconcilerWorkerSettings:
    base: dict[str, Any] = {
        "SPEECHNEXUS_RECONCILER_MUX_DATABASE_URL": "postgresql://mux:pw@127.0.0.1:5432/sn",
        "SPEECHNEXUS_RECONCILER_OWNER_ID": "reconciler-unit-1",
        "SPEECHNEXUS_RECONCILER_HOST": "127.0.0.1",
        "SPEECHNEXUS_RECONCILER_PORT": 0,
        "SPEECHNEXUS_RECONCILER_LEASE_TTL_SECONDS": 10.0,
        "SPEECHNEXUS_RECONCILER_RENEW_INTERVAL_SECONDS": 2.0,
    }
    base.update(overrides)
    return ReconcilerWorkerSettings(**base)


def _snapshot(
    *,
    at: datetime | None = None,
    epoch: int = 1,
) -> AuthoritySnapshot:
    now = datetime(2026, 12, 31, 12, 0, 0, tzinfo=UTC) if at is None else at
    return AuthoritySnapshot(
        at=now,
        schema_rev="0005",
        schema_fingerprint="d99bfdf39af6",
        authority_epoch=Decimal(epoch),
    )


class _FakeCursor:
    def __init__(self, rows: list[dict[str, Any]], *, rowcount: int = 1) -> None:
        self._rows = list(rows)
        self.rowcount = rowcount

    def fetchone(self) -> dict[str, Any] | None:
        return self._rows.pop(0) if self._rows else None


class _FakeTx:
    def __init__(
        self,
        rows: list[dict[str, Any] | None],
        *,
        rowcount: int = 1,
        commit_exc: BaseException | None = None,
    ) -> None:
        self._rows = list(rows)
        self._rowcount = rowcount
        self._commit_exc = commit_exc
        self.closed = False
        self.committed = False
        self.rolled_back = False
        self.cursor = MagicMock()

    def execute(self, _sql: str, _params: tuple[object, ...] = ()) -> _FakeCursor:
        head = self._rows.pop(0) if self._rows else None
        return _FakeCursor([] if head is None else [head], rowcount=self._rowcount)

    def commit(self) -> None:
        if self._commit_exc is not None:
            raise self._commit_exc
        self.committed = True
        self.closed = True

    def rollback(self) -> None:
        self.rolled_back = True
        self.closed = True


class _FakeMuxPool:
    def __init__(self, tx_or_exc: _FakeTx | BaseException) -> None:
        self._tx_or_exc = tx_or_exc

    @contextmanager
    def transaction_as_role(self, *_args: object, **_kwargs: object) -> Iterator[_FakeTx]:
        if isinstance(self._tx_or_exc, BaseException):
            raise self._tx_or_exc
        yield self._tx_or_exc


def test_reconciler_settings_validation_and_helpers() -> None:
    naive = datetime(2026, 12, 31, 8, 30, 0)
    assert _as_utc(naive).tzinfo is UTC
    assert "-" in _default_owner_id()

    with pytest.raises(ValidationError, match="RENEW_INTERVAL_SECONDS"):
        _minimal_settings(
            SPEECHNEXUS_RECONCILER_LEASE_TTL_SECONDS=5.0,
            SPEECHNEXUS_RECONCILER_RENEW_INTERVAL_SECONDS=5.0,
        )

    with pytest.raises(ValidationError, match="EXECUTION_GATEWAY"):
        _minimal_settings(SPEECHNEXUS_EXECUTION_GATEWAY_BASE_URL=_LOOPBACK_TLS_GW)

    with pytest.raises(ValidationError, match="CONTROLLER_API"):
        _minimal_settings(SPEECHNEXUS_RECONCILER_CONTROLLER_API_URL=f"{_LOOPBACK_HTTP}:8090")

    with pytest.raises(ValidationError, match="ENGINE_HEALTH_URLS_JSON"):
        _minimal_settings(SPEECHNEXUS_RECONCILER_ENGINE_HEALTH_URLS_JSON='["not-a-dict"]')

    health_url = f"{_LOOPBACK_HTTP}:18190/health"
    full = _minimal_settings(
        SPEECHNEXUS_RECONCILER_REGISTRATION_DATABASE_URL="postgresql://reg:pw@127.0.0.1:5432/sn",
        SPEECHNEXUS_QUARANTINE_RELEASE_DATABASE_URL="postgresql://rel:pw@127.0.0.1:5432/sn",
        SPEECHNEXUS_RECONCILER_DISPATCH_DATABASE_URL="postgresql://dsp:pw@127.0.0.1:5432/sn",
        SPEECHNEXUS_EXECUTION_GATEWAY_BASE_URL=_LOOPBACK_TLS_GW,
        SPEECHNEXUS_EXECUTION_GATEWAY_COMPONENT_CREDENTIAL="cred-1",
        SPEECHNEXUS_RECONCILER_CONTROLLER_API_URL=f"{_LOOPBACK_HTTP}:8090/",
        SPEECHNEXUS_RECONCILER_CONTROLLER_API_TOKEN="ctrl-tok",
        SPEECHNEXUS_RECONCILER_ENGINE_HEALTH_URLS_JSON=json.dumps({"asr-1": health_url}),
    )
    assert full.engine_health_urls() == {"asr-1": health_url}
    ep = full.controller_endpoint()
    assert ep is not None and ep.url == f"{_LOOPBACK_HTTP}:8090"

    daemon = ReconcilerDaemon(full, out=io.StringIO())
    assert set(daemon.enabled_loop_intervals()) == {
        LOOP_READINESS_RENEW,
        LOOP_LEASE_RECONCILE,
        LOOP_CANCELLATION_RECONCILE,
        LOOP_RUNTIME_AUDIT,
    }


def test_probe_slot_gate_enforces_one_to_one_capacity() -> None:
    gate = _ProbeSlotGate(capacity=1)
    gate.acquire()
    with pytest.raises(ProbeUnavailableError, match="time-probe slots"):
        gate.acquire()
    gate.release()
    gate.acquire()
    gate.release()


def test_http_endpoints_metrics_and_loop_orchestration() -> None:
    out = io.StringIO()
    settings = _minimal_settings(
        SPEECHNEXUS_RECONCILER_READINESS_RENEW_ENABLED=False,
        SPEECHNEXUS_RECONCILER_LEASE_SWEEP_ENABLED=False,
        SPEECHNEXUS_RECONCILER_CANCELLATION_ENABLED=False,
        SPEECHNEXUS_RECONCILER_RUNTIME_AUDIT_ENABLED=True,
        SPEECHNEXUS_RECONCILER_RUNTIME_AUDIT_INTERVAL_SECONDS=10.0,
    )
    daemon = ReconcilerDaemon(settings, out=out)

    with pytest.raises(RuntimeError, match="not open"):
        daemon.acquire_or_renew_lease_sync()
    with pytest.raises(RuntimeError, match="not open"):
        daemon.execute_fenced_write(lambda _tx: ("x", lambda: None, lambda: None))

    code, standby_doc = daemon.readiness_status(now_monotonic=100.0)
    assert code == 200 and standby_doc["role"] == "standby"

    daemon._promote_leader(
        token=4,
        lease_until=datetime(2026, 12, 31, 12, 1, 0, tzinfo=UTC),
        baseline=_snapshot(),
    )
    daemon._metrics.invariant_violations = {"quarantine": 0, "unsettled_leases": 2}
    daemon._metrics.readiness_ttl_remaining_seconds = {("inst-1", 1, "valid"): 3600}
    metrics_txt = daemon.render_prometheus_metrics()
    assert 'sn_reconciler_is_leader{owner_id="reconciler-unit-1"} 1' in metrics_txt
    assert 'sn_runtime_invariant_violations{check="unsettled_leases"} 2' in metrics_txt
    assert 'sn_readiness_ttl_remaining_seconds{instance_id="inst-1"' in metrics_txt

    assert daemon.run_readiness_renew_once_sync() == []
    assert daemon.run_lease_reconcile_once_sync() == {
        "candidates": 0,
        "released": 0,
        "replayed": 0,
        "refused": 0,
    }
    assert daemon.run_runtime_audit_once_sync() == {"total_violations": 0, "violations": {}}

    async def exercise_http() -> None:
        server = await asyncio.start_server(daemon._handle_http_client, host="127.0.0.1", port=0)
        port = int(server.sockets[0].getsockname()[1])
        try:

            def _req(path: str, method: str = "GET") -> tuple[int, bytes]:
                r = urllib.request.Request(f"{_LOOPBACK_HTTP}:{port}{path}", method=method)
                try:
                    with urllib.request.urlopen(r, timeout=2.0) as resp:
                        return int(resp.status), resp.read()
                except urllib.error.HTTPError as err:
                    return int(err.code), err.read()

            status_live, body_live = await asyncio.to_thread(_req, "/livez")
            assert status_live == 200 and json.loads(body_live)["alive"] is True

            status_head, body_head = await asyncio.to_thread(_req, "/livez", "HEAD")
            assert status_head == 200 and body_head == b""

            status_ready, _ = await asyncio.to_thread(_req, "/readyz")
            assert status_ready == 200

            status_metrics, body_metrics = await asyncio.to_thread(_req, "/metrics")
            assert status_metrics == 200 and b"sn_reconciler_fencing_token" in body_metrics

            status_404, _ = await asyncio.to_thread(_req, "/unknown")
            assert status_404 == 404

            status_405, _ = await asyncio.to_thread(_req, "/livez", "POST")
            assert status_405 == 405

            assert await daemon.run_cancellation_reconcile_once() == {
                "claimed": 0,
                "settled": 0,
            }
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(exercise_http())


def test_fenced_write_and_lease_error_branches() -> None:
    out = io.StringIO()
    daemon = ReconcilerDaemon(_minimal_settings(), out=out)
    snap = _snapshot()
    future_until = snap.at + timedelta(seconds=10)

    daemon._write_mux = _FakeMuxPool(_FakeTx([None]))  # type: ignore[assignment]
    daemon._time_probe_pool = MagicMock()
    with pytest.raises(FencedWriteAbortedError) as not_leader:
        daemon.execute_fenced_write(lambda _tx: ("x", lambda: None, lambda: None))
    assert not_leader.value.code == "not_leader"

    daemon._is_leader = True
    daemon._authority_baseline = None
    with pytest.raises(FencedWriteAbortedError) as no_base:
        daemon.execute_fenced_write(lambda _tx: ("x", lambda: None, lambda: None))
    assert no_base.value.code == "missing_authority_baseline"

    daemon._promote_leader(token=2, lease_until=future_until, baseline=snap)
    daemon._write_mux = _FakeMuxPool(_FakeTx([None]))  # type: ignore[assignment]
    with pytest.raises(FencedWriteAbortedError) as row_missing:
        daemon.execute_fenced_write(lambda _tx: ("x", lambda: None, lambda: None))
    assert row_missing.value.code == "leader_lease_missing"

    daemon._promote_leader(token=2, lease_until=future_until, baseline=snap)
    daemon._write_mux = _FakeMuxPool(  # type: ignore[assignment]
        _FakeTx(
            [
                {
                    "owner_id": "other-owner",
                    "fencing_token": 3,
                    "lease_until": future_until,
                    "version": 3,
                }
            ]
        )
    )
    with pytest.raises(FencedWriteAbortedError) as superseded:
        daemon.execute_fenced_write(lambda _tx: ("x", lambda: None, lambda: None))
    assert superseded.value.code == "fencing_token_superseded"

    rolled_back: list[bool] = []
    daemon._promote_leader(token=2, lease_until=future_until, baseline=snap)
    daemon._write_mux = _FakeMuxPool(  # type: ignore[assignment]
        _FakeTx(
            [
                {
                    "owner_id": daemon.owner_id,
                    "fencing_token": 2,
                    "lease_until": future_until,
                    "version": 2,
                }
            ]
        )
    )
    with (
        patch.object(daemon, "_read_authority_probe", side_effect=ProbeUnavailableError("down")),
        pytest.raises(FencedWriteAbortedError) as probe_err,
    ):
        daemon.execute_fenced_write(
            lambda _tx: ("x", lambda: None, lambda: rolled_back.append(True))
        )
    assert probe_err.value.code == "time_probe_failed"
    assert rolled_back == [True]

    for exc in (
        AuthorityMismatchError("epoch drift"),
        CommitUnknownError("drop"),
        PortableSqlError("sql err"),
    ):
        daemon._promote_leader(token=2, lease_until=future_until, baseline=snap)
        daemon._write_mux = _FakeMuxPool(exc)  # type: ignore[assignment]
        assert daemon.acquire_or_renew_lease_sync() is False
        assert daemon.is_leader is False


def test_reconciler_serve_once_and_role_ops_cli_edges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_daemon = MagicMock()
    fake_daemon.open = AsyncMock(return_value=fake_daemon)
    fake_daemon.close = AsyncMock(return_value=None)
    fake_daemon.acquire_or_renew_lease_sync.return_value = True
    fake_daemon.enabled_loop_intervals.return_value = {
        LOOP_READINESS_RENEW: 60.0,
        LOOP_LEASE_RECONCILE: 15.0,
        LOOP_CANCELLATION_RECONCILE: 15.0,
        LOOP_RUNTIME_AUDIT: 120.0,
    }
    fake_daemon.run_cancellation_reconcile_once = AsyncMock(
        return_value={"claimed": 0, "settled": 0}
    )
    with patch.object(reconciler_worker, "ReconcilerDaemon", return_value=fake_daemon):
        rc = asyncio.run(reconciler_worker._serve(_minimal_settings(), once=True))
    assert rc == 0
    fake_daemon.run_readiness_renew_once_sync.assert_called_once()
    fake_daemon.run_lease_reconcile_once_sync.assert_called_once()
    fake_daemon.run_cancellation_reconcile_once.assert_awaited_once()
    fake_daemon.run_runtime_audit_once_sync.assert_called_once()

    assert password_env_key("sn_reconciler_lease") == "SPEECHNEXUS_RECONCILER_LEASE_ROLE_PASSWORD"
    monkeypatch.delenv("SPEECHNEXUS_ROLE_ADMIN_DATABASE_URL", raising=False)
    monkeypatch.delenv("SN_ADMIN_DSN", raising=False)
    assert role_reconcile_cli.main(["--grants-only"]) == 1
    assert role_verify_cli.main(["--strict"]) == 1

    monkeypatch.setenv(
        "SPEECHNEXUS_ROLE_ADMIN_DATABASE_URL", "postgresql://admin:pw@127.0.0.1:1/sn"
    )
    assert role_reconcile_cli.main(["--roles", "sn_unknown_role", "--grants-only"]) == 1
    assert role_reconcile_cli.main(["--carriers", "sn_unknown_mux", "--grants-only"]) == 1
    assert role_verify_cli.main(["--roles", "sn_unknown_role"]) == 1
    assert role_verify_cli.main(["--carriers", "sn_unknown_mux"]) == 1

    drift_report = ReconcileReport(
        schema="speech",
        phase="expand",
        grants_only=True,
        check_only=True,
        created_roles=(),
        applied_statements=("GRANT SELECT ON TABLE speech.t TO sn_api",),
        revoked_statements=(),
        pending_revocations=("REVOKE UPDATE (x) ON TABLE speech.t FROM sn_api",),
    )
    assert drift_report.has_drift is True
    with patch.object(
        role_reconcile_cli,
        "reconcile_roles",
        side_effect=RoleDriftError("drift", report=drift_report),
    ):
        assert role_reconcile_cli.main(["--check", "--grants-only"]) == 2

    with patch.object(
        role_verify_cli,
        "verify_roles",
        side_effect=RoleVerificationError(["sn_api: probe failed"]),
    ):
        assert role_verify_cli.main(["--strict"]) == 1

    ok_verify = VerifyReport(
        schema="speech",
        strict=True,
        verified_roles=("sn_api",),
        verified_carriers=("sn_api_mux",),
        positive_probes=2,
        negative_probes=4,
    )
    with patch.object(role_verify_cli, "verify_roles", return_value=ok_verify):
        assert role_verify_cli.main(["--roles", "sn_api", "--carriers", "sn_api_mux"]) == 0

    spec = TableGrantSpec(select=("col_a",), insert=(), update=("col_a",), delete=False)
    rels = {"t1": ("col_a", "col_b")}
    base = {"t1"}
    assert role_verify_cli._pick_positive_select("speech", {"speech.t1": spec}, rels) is not None
    assert role_verify_cli._pick_positive_update("speech", {"speech.t1": spec}, base) is not None
    assert (
        role_verify_cli._pick_unauthorized_update("speech", {"speech.t1": spec}, rels, base)
        is not None
    )
    assert (
        role_verify_cli._pick_unauthorized_delete("speech", {"speech.t1": spec}, base) is not None
    )


def test_reconciler_async_loops_cancellation_and_cli_main(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = io.StringIO()
    settings = _minimal_settings(
        SPEECHNEXUS_RECONCILER_RENEW_INTERVAL_SECONDS=0.25,
        SPEECHNEXUS_RECONCILER_READINESS_RENEW_ENABLED=True,
        SPEECHNEXUS_RECONCILER_READINESS_RENEW_INTERVAL_SECONDS=0.6,
        SPEECHNEXUS_RECONCILER_REGISTRATION_DATABASE_URL="postgresql://reg:pw@127.0.0.1:5432/sn",
        SPEECHNEXUS_RECONCILER_LEASE_SWEEP_ENABLED=True,
        SPEECHNEXUS_RECONCILER_LEASE_SWEEP_INTERVAL_SECONDS=0.6,
        SPEECHNEXUS_QUARANTINE_RELEASE_DATABASE_URL="postgresql://rel:pw@127.0.0.1:5432/sn",
        SPEECHNEXUS_RECONCILER_CANCELLATION_ENABLED=True,
        SPEECHNEXUS_RECONCILER_CANCELLATION_INTERVAL_SECONDS=0.6,
        SPEECHNEXUS_RECONCILER_DISPATCH_DATABASE_URL="postgresql://dsp:pw@127.0.0.1:5432/sn",
        SPEECHNEXUS_EXECUTION_GATEWAY_BASE_URL=_LOOPBACK_TLS_GW,
        SPEECHNEXUS_EXECUTION_GATEWAY_COMPONENT_CREDENTIAL="cred-1",
        SPEECHNEXUS_RECONCILER_RUNTIME_AUDIT_ENABLED=True,
        SPEECHNEXUS_RECONCILER_RUNTIME_AUDIT_INTERVAL_SECONDS=0.6,
    )
    daemon = ReconcilerDaemon(settings, out=out)
    daemon._promote_leader(
        token=5,
        lease_until=datetime(2026, 12, 31, 12, 5, 0, tzinfo=UTC),
        baseline=_snapshot(),
    )

    fake_batch = MagicMock(claimed=3, settled=2)
    fake_cancel_rt = MagicMock()
    fake_cancel_rt.run_once = AsyncMock(return_value=fake_batch)
    daemon._cancellation_runtime = fake_cancel_rt

    with patch.object(daemon, "execute_fenced_write", return_value=True):
        cancel_res = asyncio.run(daemon.run_cancellation_reconcile_once())
    assert cancel_res == {"claimed": 3, "settled": 2}

    fake_read_conn = MagicMock()
    fake_read_cur = MagicMock()
    fake_read_conn.cursor.return_value.__enter__.return_value = fake_read_cur
    with (
        patch.object(daemon, "_open_work_connection", return_value=fake_read_conn),
        patch.object(reconciler_worker, "now_us_for", return_value=1_700_000_000_000_000),
        patch.object(
            reconciler_worker,
            "candidate_rows",
            return_value=[
                {"lease_id": "l-1", "version": 1},
                {"lease_id": "l-2", "version": 1},
                {"lease_id": "l-3", "version": 1},
            ],
        ),
        patch.object(
            daemon,
            "_release_single_lease_fenced",
            side_effect=["committed", "replayed", "refused"],
        ),
    ):
        sweep_res = daemon.run_lease_reconcile_once_sync()
    assert sweep_res == {"candidates": 3, "released": 1, "replayed": 1, "refused": 1}

    async def exercise_run() -> None:
        stop = asyncio.Event()
        with (
            patch.object(daemon, "acquire_or_renew_lease_sync", return_value=True),
            patch.object(daemon, "run_readiness_renew_once_sync", return_value=[]),
            patch.object(
                daemon,
                "run_lease_reconcile_once_sync",
                return_value={"candidates": 0, "released": 0, "replayed": 0, "refused": 0},
            ),
            patch.object(
                daemon,
                "run_cancellation_reconcile_once",
                new=AsyncMock(return_value={"claimed": 0, "settled": 0}),
            ),
            patch.object(
                daemon,
                "run_runtime_audit_once_sync",
                return_value={"total_violations": 0, "violations": {}},
            ),
        ):
            runner = asyncio.create_task(daemon.run(stop))
            await asyncio.sleep(0.08)
            stop.set()
            await runner

    asyncio.run(exercise_run())

    monkeypatch.setenv(
        "SPEECHNEXUS_RECONCILER_MUX_DATABASE_URL",
        "postgresql://mux:pw@127.0.0.1:5432/sn",
    )
    with patch.object(reconciler_worker, "_serve", new=AsyncMock(return_value=0)):
        assert reconciler_worker.main(["--once"]) == 0

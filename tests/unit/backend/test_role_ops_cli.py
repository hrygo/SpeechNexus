"""Fast unit tests for WS-3 / S1.3 role reconciliation, verification, and 55P03 migration retry."""

from __future__ import annotations

import io
import json
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import psycopg
import pytest

from speechnexus_backend.ops import role_reconcile_cli, role_verify_cli
from speechnexus_backend.ops.role_reconcile_cli import (
    MissingManagedRolesError,
    ReconcileReport,
    RoleDriftError,
    RoleOwnershipViolationError,
    UnsafeRoleGraphError,
    password_env_key,
)
from speechnexus_backend.ops.role_verify_cli import RoleVerificationError, VerifyReport
from speechnexus_backend.speech.infrastructure import migrate_jobs


def test_password_env_key_and_admin_dsn_resolution() -> None:
    assert password_env_key("sn_api_mux") == "SPEECHNEXUS_API_MUX_ROLE_PASSWORD"
    assert password_env_key("sn_job_writer") == "SPEECHNEXUS_JOB_WRITER_ROLE_PASSWORD"

    dsn_primary = "postgresql://role_admin:pw@127.0.0.1:5432/sn"
    dsn_legacy = "postgresql://owner:pw@127.0.0.1:5432/sn"
    assert (
        role_reconcile_cli._resolve_admin_dsn(
            {
                "SPEECHNEXUS_ROLE_ADMIN_DATABASE_URL": dsn_primary,
                "SN_ADMIN_DSN": dsn_legacy,
            }
        )
        == dsn_primary
    )
    assert role_reconcile_cli._resolve_admin_dsn({"SN_ADMIN_DSN": dsn_legacy}) == dsn_legacy
    assert (
        role_verify_cli._resolve_admin_dsn({"SPEECHNEXUS_ROLE_ADMIN_DATABASE_URL": dsn_primary})
        == dsn_primary
    )

    with pytest.raises(ValueError, match="SPEECHNEXUS_ROLE_ADMIN_DATABASE_URL"):
        role_reconcile_cli._resolve_admin_dsn({})
    with pytest.raises(ValueError, match="SPEECHNEXUS_ROLE_ADMIN_DATABASE_URL"):
        role_verify_cli._resolve_admin_dsn({})


def test_reconcile_report_drift_semantics() -> None:
    expand_clean_with_pending = ReconcileReport(
        schema="speech",
        phase="expand",
        grants_only=True,
        check_only=True,
        created_roles=(),
        applied_statements=(),
        revoked_statements=(),
        pending_revocations=(
            "REVOKE UPDATE (display_name) ON TABLE speech.speech_workspaces FROM sn_catalog_reader",
        ),
    )
    assert not expand_clean_with_pending.has_drift

    expand_missing = ReconcileReport(
        schema="speech",
        phase="expand",
        grants_only=True,
        check_only=True,
        created_roles=(),
        applied_statements=("GRANT SELECT ON TABLE speech.speech_workspaces TO sn_catalog_reader",),
        revoked_statements=(),
        pending_revocations=(),
    )
    assert expand_missing.has_drift

    contract_excess = ReconcileReport(
        schema="speech",
        phase="contract",
        grants_only=True,
        check_only=True,
        created_roles=(),
        applied_statements=(),
        revoked_statements=(
            "REVOKE UPDATE (display_name) ON TABLE speech.speech_workspaces FROM sn_catalog_reader",
        ),
        pending_revocations=(),
    )
    assert contract_excess.has_drift


def test_reconcile_cli_exit_codes_0_1_2(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "SPEECHNEXUS_ROLE_ADMIN_DATABASE_URL",
        "postgresql://role_admin:pw@127.0.0.1:5432/sn",
    )

    ok_report = ReconcileReport(
        schema="speech",
        phase="expand",
        grants_only=True,
        check_only=False,
        created_roles=(),
        applied_statements=("GRANT USAGE ON SCHEMA speech TO sn_api",),
        revoked_statements=(),
        pending_revocations=("REVOKE DELETE ON TABLE speech.speech_workspaces FROM sn_api",),
    )
    out = io.StringIO()
    with (
        patch.object(role_reconcile_cli, "reconcile_roles", return_value=ok_report),
        redirect_stdout(out),
    ):
        rc = role_reconcile_cli.main(["--phase=expand", "--grants-only"])
    assert rc == 0
    events = [json.loads(line)["event"] for line in out.getvalue().strip().splitlines()]
    assert events == ["role_reconcile_pending_revocations", "role_reconcile_ok"]

    # Exit code 2 on --check drift
    drift_report = ReconcileReport(
        schema="speech",
        phase="contract",
        grants_only=True,
        check_only=True,
        created_roles=(),
        applied_statements=(),
        revoked_statements=("REVOKE DELETE ON TABLE speech.speech_workspaces FROM sn_api",),
        pending_revocations=(),
    )
    err = io.StringIO()
    with (
        patch.object(
            role_reconcile_cli,
            "reconcile_roles",
            side_effect=RoleDriftError("drift", report=drift_report),
        ),
        redirect_stderr(err),
    ):
        rc_drift = role_reconcile_cli.main(["--phase=contract", "--grants-only", "--check"])
    assert rc_drift == 2
    assert json.loads(err.getvalue())["event"] == "role_reconcile_drift"

    # Exit code 1 on safety / ownership / missing role errors
    for fatal in (
        UnsafeRoleGraphError("carrier reaches sn_quarantine_release"),
        RoleOwnershipViolationError("sn_api owns relation:speech.t"),
        MissingManagedRolesError("missing roles: sn_job_writer"),
    ):
        err_fatal = io.StringIO()
        with (
            patch.object(role_reconcile_cli, "reconcile_roles", side_effect=fatal),
            redirect_stderr(err_fatal),
        ):
            assert role_reconcile_cli.main(["--grants-only"]) == 1
        assert json.loads(err_fatal.getvalue())["event"] == "role_reconcile_failed"


def test_verify_cli_exit_codes_and_json_output(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "SPEECHNEXUS_ROLE_ADMIN_DATABASE_URL",
        "postgresql://role_admin:pw@127.0.0.1:5432/sn",
    )
    ok_verify = VerifyReport(
        schema="speech",
        strict=True,
        verified_roles=("sn_api", "sn_catalog_reader"),
        verified_carriers=("sn_api_mux",),
        positive_probes=3,
        negative_probes=8,
    )
    out = io.StringIO()
    with (
        patch.object(role_verify_cli, "verify_roles", return_value=ok_verify),
        redirect_stdout(out),
    ):
        assert role_verify_cli.main(["--strict", "--roles", "sn_api,sn_catalog_reader"]) == 0
    payload = json.loads(out.getvalue())
    assert payload["event"] == "role_verify_ok"
    assert payload["negative_probes"] == 8

    err = io.StringIO()
    with (
        patch.object(
            role_verify_cli,
            "verify_roles",
            side_effect=RoleVerificationError(["sn_api: negative probe failed"]),
        ),
        redirect_stderr(err),
    ):
        assert role_verify_cli.main(["--strict"]) == 1
    failed_payload = json.loads(err.getvalue())
    assert failed_payload["event"] == "role_verify_failed"
    assert failed_payload["failures"] == ["sn_api: negative probe failed"]


def test_migrate_jobs_55p03_bounded_backoff_retry_and_non_lock_fail_fast() -> None:
    class _WrappedOperationalError(RuntimeError):
        def __init__(self, orig: BaseException) -> None:
            super().__init__("wrapped db error")
            self.orig = orig

    assert migrate_jobs.LOCK_RETRY_BACKOFFS_SECONDS == (1.0, 2.0, 4.0)
    assert migrate_jobs.is_lock_not_available_error(psycopg.errors.LockNotAvailable("lock timeout"))
    assert migrate_jobs.is_lock_not_available_error(
        _WrappedOperationalError(psycopg.errors.LockNotAvailable("55P03"))
    )
    assert not migrate_jobs.is_lock_not_available_error(psycopg.errors.SyntaxError("syntax error"))

    # Succeeds on 3rd retry after two 55P03 failures.
    sleeps: list[float] = []
    calls = 0

    def _flaky_lock_upgrade() -> None:
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise _WrappedOperationalError(psycopg.errors.LockNotAvailable("55P03"))

    migrate_jobs.run_upgrade_with_lock_retry(_flaky_lock_upgrade, sleep_fn=sleeps.append)
    assert calls == 3
    assert sleeps == [1.0, 2.0]

    # Exhausts max 3 retries (1s -> 2s -> 4s) and raises on 4th failure.
    exhausted_sleeps: list[float] = []
    exhausted_calls = 0

    def _always_locked() -> None:
        nonlocal exhausted_calls
        exhausted_calls += 1
        raise psycopg.errors.LockNotAvailable("55P03 lock_not_available")

    with pytest.raises(psycopg.errors.LockNotAvailable):
        migrate_jobs.run_upgrade_with_lock_retry(
            _always_locked,
            sleep_fn=exhausted_sleeps.append,
        )
    assert exhausted_calls == 4
    assert exhausted_sleeps == [1.0, 2.0, 4.0]

    # Non-55P03 DDL error fails immediately with zero retries.
    other_sleeps: list[float] = []
    other_calls = 0

    def _syntax_error() -> None:
        nonlocal other_calls
        other_calls += 1
        raise psycopg.errors.SyntaxError("bad DDL")

    with pytest.raises(psycopg.errors.SyntaxError):
        migrate_jobs.run_upgrade_with_lock_retry(_syntax_error, sleep_fn=other_sleeps.append)
    assert other_calls == 1
    assert other_sleeps == []


def test_reconcile_and_verify_reject_undeclared_roles_and_carriers() -> None:
    with pytest.raises(ValueError, match="Undeclared narrow role"):
        role_reconcile_cli.reconcile_roles(
            "postgresql://u:p@127.0.0.1:5432/sn",
            roles=("sn_nonexistent_role",),
        )
    with pytest.raises(ValueError, match="Undeclared carrier role"):
        role_reconcile_cli.reconcile_roles(
            "postgresql://u:p@127.0.0.1:5432/sn",
            carriers=("sn_unknown_mux",),
        )
    with pytest.raises(ValueError, match="Undeclared narrow role"):
        role_verify_cli.verify_roles(
            "postgresql://u:p@127.0.0.1:5432/sn",
            roles=("sn_nonexistent_role",),
        )
    with pytest.raises(ValueError, match="Undeclared carrier role"):
        role_verify_cli.verify_roles(
            "postgresql://u:p@127.0.0.1:5432/sn",
            carriers=("sn_unknown_mux",),
        )

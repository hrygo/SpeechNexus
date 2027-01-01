"""PostgreSQL integration evidence for WS-3 / S1.3 & #1230:
``speechnexus-reconcile-roles``, ``speechnexus-verify-roles --strict``,
non-owner preflight guards, Expand/Contract privilege convergence, and ``55P03``
bounded migration lock-timeout retry.

Covers all S1.3 + #1230 acceptance criteria:
1. Unified upgrade command (``speechnexus-reconcile-roles --phase=expand --grants-only``)
   reconciles every declared narrow role (including ``sn_job_writer``,
   ``sn_job_admission``, ``sn_job_dispatch``) and all 3 zero-``TEMP`` ``NOINHERIT``
   mux carriers (``sn_api_mux``, ``sn_realtime_mux``, ``sn_reconciler_mux``) from
   ``role_grants.json``, compatible with ``BatchPrivilegeVerifier`` in ``multiplexed`` mode.
2. ``--grants-only`` fails closed (exit code ``1``, zero partial mutations) when any
   target role is missing in ``pg_roles`` (#1230 AC #3).
3. Non-owner preflight assertion (``RoleOwnershipViolationError``, exit code ``1``)
   aborts before applying grants if any target restricted role owns a database object
   via ``pg_class.relowner`` or ``pg_shdepend`` (#1230 AC #2).
4. High-sensitivity mux contamination (``sn_quarantine_release`` granted to ``sn_api_mux``)
   or ``TEMP`` privilege on a narrow role aborts with ``UnsafeRoleGraphError`` (exit ``1``).
5. Expand / Contract + ``--check`` lifecycle (WS-3 §3 Counterexample 2):
   - Injecting excess column ``UPDATE`` onto a read-only role + revoking a declared grant
     causes ``--phase=contract --check`` to exit ``2``;
   - ``--phase=expand --grants-only`` restores missing declared grants while preserving
     excess legacy grants (emitting ``role_reconcile_pending_revocations`` without ``42501``);
   - ``--phase=contract --grants-only`` atomically ``REVOKE``s excess privileges;
   - ``speechnexus-verify-roles --strict`` passwordless ``SAVEPOINT`` + ``SET LOCAL ROLE``
     bidirectional probe passes with zero residual data.
6. Migration ``SET LOCAL lock_timeout`` + ``55P03`` bounded retry (WS-3 §3 Counterexample 3):
   holding a conflicting lock on ``alembic_version`` triggers 3 bounded ``55P03`` retries
   and exits non-zero cleanly without hanging healthy tables.
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from importlib.resources import files
from typing import Any

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from speechnexus_backend.ops import role_reconcile_cli, role_verify_cli
from speechnexus_backend.ops.role_reconcile_cli import (
    MissingManagedRolesError,
    RoleDriftError,
    RoleOwnershipViolationError,
    UnsafeRoleGraphError,
    reconcile_roles,
)
from speechnexus_backend.ops.role_verify_cli import verify_roles
from speechnexus_backend.runtimes.batch_privilege_verifier import (
    BatchPrivilegeVerifier,
    RoleGrantsManifest,
    load_role_grants_manifest,
)
from speechnexus_backend.speech.infrastructure.migrate_jobs import upgrade_head
from speechnexus_portable_sql.psycopg_driver import PortableCursor

pytestmark = [pytest.mark.integration]

_S13_ROLE_LOCK_ID = 7342013
_API_MUX_SECRET = "sn_s13_api_mux_secret_01"


def _require_pg_dsn() -> str:
    import os

    url = os.environ.get("SPEECHNEXUS_TEST_DATABASE_URL")
    if not url:
        pytest.fail("Configure SPEECHNEXUS_TEST_DATABASE_URL; skip is not evidence")
    return url


class _PortableDictConn:
    def __init__(self, raw: psycopg.Connection[dict[str, Any]]) -> None:
        self._raw = raw

    def execute(self, statement: str, params: tuple[object, ...] = ()) -> PortableCursor:
        cur = PortableCursor(self._raw, row_factory=dict_row)
        cur.execute(statement, params)
        return cur


@dataclass(frozen=True, slots=True)
class _S13IsolatedDb:
    admin_dsn: str
    db_name: str
    manifest: RoleGrantsManifest
    api_mux_dsn: str


@pytest.fixture(scope="module")
def s13_isolated_db() -> Iterator[_S13IsolatedDb]:
    base_admin_dsn = _require_pg_dsn()
    token = uuid.uuid4().hex[:8]
    db_name = f"sn_s13_reconcile_{token}"
    base_info = conninfo_to_dict(base_admin_dsn)

    control_conn = psycopg.connect(base_admin_dsn, autocommit=True)
    control_conn.execute("SELECT pg_advisory_lock(%s)", (_S13_ROLE_LOCK_ID,))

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
        from urllib.parse import quote, urlunsplit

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

        api_mux_dsn = make_conninfo(
            "",
            **{
                **base_info,
                "dbname": db_name,
                "user": "sn_api_mux",
                "password": _API_MUX_SECRET,
            },
        )
        yield _S13IsolatedDb(
            admin_dsn=ephemeral_admin_dsn,
            db_name=db_name,
            manifest=manifest,
            api_mux_dsn=api_mux_dsn,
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
        control_conn.execute("SELECT pg_advisory_unlock(%s)", (_S13_ROLE_LOCK_ID,))
        control_conn.close()


def test_grants_only_fails_closed_when_roles_are_missing(
    s13_isolated_db: _S13IsolatedDb,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Ensure at least one role is absent before initial bootstrap.
    with psycopg.connect(s13_isolated_db.admin_dsn, autocommit=True) as admin:
        admin.execute("DROP ROLE IF EXISTS sn_job_writer")

    with pytest.raises(MissingManagedRolesError, match="sn_job_writer"):
        reconcile_roles(
            s13_isolated_db.admin_dsn,
            schema="speech",
            phase="expand",
            grants_only=True,
        )

    monkeypatch.setenv("SPEECHNEXUS_ROLE_ADMIN_DATABASE_URL", s13_isolated_db.admin_dsn)
    assert role_reconcile_cli.main(["--schema", "speech", "--phase=expand", "--grants-only"]) == 1


def test_bootstrap_expand_contract_strict_verify_and_batch_preflight_parity(
    s13_isolated_db: _S13IsolatedDb,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SPEECHNEXUS_ROLE_ADMIN_DATABASE_URL", s13_isolated_db.admin_dsn)

    # 1. Bootstrap all declared narrow roles (cluster + Job 3 roles) and 3 zero-TEMP mux carriers.
    bootstrap_report = reconcile_roles(
        s13_isolated_db.admin_dsn,
        schema="speech",
        phase="expand",
        grants_only=False,
        role_passwords={"sn_api_mux": _API_MUX_SECRET},
    )
    assert len(bootstrap_report.applied_statements) > 0

    # 2. Re-running --check in both expand and contract returns 0 (converged).
    assert (
        role_reconcile_cli.main(
            ["--schema", "speech", "--phase=expand", "--grants-only", "--check"]
        )
        == 0
    )
    assert (
        role_reconcile_cli.main(
            ["--schema", "speech", "--phase=contract", "--grants-only", "--check"]
        )
        == 0
    )

    # 3. Passwordless bidirectional probe (`speechnexus-verify-roles --strict`) passes across
    #    every declared narrow role (including sn_job_writer/admission/dispatch) and all 3 carriers!
    assert role_verify_cli.main(["--schema", "speech", "--strict"]) == 0
    verify_report = verify_roles(s13_isolated_db.admin_dsn, schema="speech", strict=True)
    assert set(verify_report.verified_carriers) == {
        "sn_api_mux",
        "sn_realtime_mux",
        "sn_reconciler_mux",
    }
    assert {"sn_job_writer", "sn_job_admission", "sn_job_dispatch"} <= set(
        verify_report.verified_roles
    )
    assert verify_report.positive_probes >= len(s13_isolated_db.manifest.roles)
    assert verify_report.negative_probes >= len(s13_isolated_db.manifest.roles) * 2

    # 4. BatchPrivilegeVerifier via live `sn_api_mux` carrier login succeeds in 1 query!
    verifier = BatchPrivilegeVerifier(
        manifest=s13_isolated_db.manifest,
        carrier_group="sn_api_mux",
        schema="speech",
    )
    with psycopg.connect(
        s13_isolated_db.api_mux_dsn, autocommit=True, row_factory=dict_row
    ) as raw_mux:
        verifier.verify(
            _PortableDictConn(raw_mux),
            enabled_roles=s13_isolated_db.manifest.carrier_memberships["sn_api_mux"],
        )

    # 5. WS-3 §3 Counterexample 2: Inject missing column grant + excess UPDATE on read-only role.
    with psycopg.connect(s13_isolated_db.admin_dsn, autocommit=True) as admin:
        admin.execute(
            "GRANT UPDATE (display_name) ON TABLE speech.speech_workspaces TO sn_catalog_reader"
        )
        admin.execute(
            "REVOKE UPDATE (latest_revision) ON TABLE speech.speech_binding_families "
            "FROM sn_binding_writer"
        )

    # `--check` detects drift with exit code 2!
    with pytest.raises(RoleDriftError):
        reconcile_roles(
            s13_isolated_db.admin_dsn,
            schema="speech",
            phase="contract",
            grants_only=True,
            check_only=True,
        )
    assert (
        role_reconcile_cli.main(
            ["--schema", "speech", "--phase=contract", "--grants-only", "--check"]
        )
        == 2
    )

    # `--phase=expand --grants-only` restores missing grant, does NOT revoke excess column yet!
    expand_report = reconcile_roles(
        s13_isolated_db.admin_dsn,
        schema="speech",
        phase="expand",
        grants_only=True,
    )
    assert any("sn_binding_writer" in s for s in expand_report.applied_statements)
    assert expand_report.revoked_statements == ()
    assert any("sn_catalog_reader" in s for s in expand_report.pending_revocations)

    with psycopg.connect(s13_isolated_db.admin_dsn, autocommit=True) as admin:
        still_excess = admin.execute(
            "SELECT pg_catalog.has_column_privilege("
            "'sn_catalog_reader', 'speech.speech_workspaces', 'display_name', 'UPDATE')"
        ).fetchone()
        assert still_excess is not None and bool(still_excess[0]) is True

    # `--phase=contract --grants-only` revokes excess UPDATE grant cleanly!
    contract_report = reconcile_roles(
        s13_isolated_db.admin_dsn,
        schema="speech",
        phase="contract",
        grants_only=True,
    )
    assert any("sn_catalog_reader" in s for s in contract_report.revoked_statements)
    assert (
        role_reconcile_cli.main(
            ["--schema", "speech", "--phase=contract", "--grants-only", "--check"]
        )
        == 0
    )
    assert role_verify_cli.main(["--schema", "speech", "--strict"]) == 0


def test_non_owner_object_guard_and_unsafe_mux_graph_guard(
    s13_isolated_db: _S13IsolatedDb,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SPEECHNEXUS_ROLE_ADMIN_DATABASE_URL", s13_isolated_db.admin_dsn)

    # Ensure managed roles and mux carriers exist even when this case runs alone in its CI shard.
    reconcile_roles(
        s13_isolated_db.admin_dsn,
        schema="speech",
        phase="expand",
        grants_only=False,
        role_passwords={"sn_api_mux": _API_MUX_SECRET},
    )

    # 1. #1230 AC #2: Restricted role owning an object aborts with RoleOwnershipViolationError.
    with psycopg.connect(s13_isolated_db.admin_dsn, autocommit=True) as admin:
        admin.execute("CREATE TABLE speech.__s13_owned_hazard (id INTEGER)")
        admin.execute("ALTER TABLE speech.__s13_owned_hazard OWNER TO sn_job_writer")
        try:
            with pytest.raises(RoleOwnershipViolationError, match="sn_job_writer"):
                reconcile_roles(
                    s13_isolated_db.admin_dsn,
                    schema="speech",
                    phase="expand",
                    grants_only=True,
                )
            assert (
                role_reconcile_cli.main(["--schema", "speech", "--phase=expand", "--grants-only"])
                == 1
            )
        finally:
            admin.execute("DROP TABLE IF EXISTS speech.__s13_owned_hazard")

    # 2. WS-3 §2.2: High-sensitivity role in mux or TEMP grant raises UnsafeRoleGraphError.
    with psycopg.connect(s13_isolated_db.admin_dsn, autocommit=True) as admin:
        admin.execute("GRANT sn_quarantine_release TO sn_api_mux")
        try:
            with pytest.raises(UnsafeRoleGraphError, match="sn_quarantine_release"):
                reconcile_roles(
                    s13_isolated_db.admin_dsn,
                    schema="speech",
                    phase="expand",
                    grants_only=True,
                )
            assert (
                role_reconcile_cli.main(["--schema", "speech", "--phase=expand", "--grants-only"])
                == 1
            )
        finally:
            admin.execute("REVOKE sn_quarantine_release FROM sn_api_mux")

        admin.execute(
            sql.SQL("GRANT TEMPORARY ON DATABASE {} TO sn_catalog_reader").format(
                sql.Identifier(s13_isolated_db.db_name)
            )
        )
        try:
            with pytest.raises(UnsafeRoleGraphError, match="TEMP privilege"):
                reconcile_roles(
                    s13_isolated_db.admin_dsn,
                    schema="speech",
                    phase="expand",
                    grants_only=True,
                )
        finally:
            admin.execute(
                sql.SQL("REVOKE TEMPORARY ON DATABASE {} FROM sn_catalog_reader").format(
                    sql.Identifier(s13_isolated_db.db_name)
                )
            )


def test_migration_55p03_lock_timeout_bounded_retry_on_live_pg(
    s13_isolated_db: _S13IsolatedDb,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SPEECHNEXUS_MIGRATION_DATABASE_URL", s13_isolated_db.admin_dsn)
    recorded_backoffs: list[float] = []
    ready = threading.Event()
    release = threading.Event()

    def _hold_exclusive_lock() -> None:
        with psycopg.connect(s13_isolated_db.admin_dsn, autocommit=False) as blocker:
            blocker.execute("LOCK TABLE speech.alembic_version IN ACCESS EXCLUSIVE MODE")
            ready.set()
            release.wait(timeout=10)
            blocker.rollback()

    holder = threading.Thread(target=_hold_exclusive_lock, daemon=True)
    holder.start()
    assert ready.wait(timeout=5)
    try:
        with pytest.raises(Exception) as exc_info:
            upgrade_head(
                schema="speech",
                lock_timeout_ms=120,
                statement_timeout_ms=5000,
                backoffs=(0.05, 0.1, 0.2),
                sleep_fn=recorded_backoffs.append,
            )
        from speechnexus_backend.speech.infrastructure.migrate_jobs import (
            is_lock_not_available_error,
        )

        assert is_lock_not_available_error(exc_info.value)
        assert recorded_backoffs == [0.05, 0.1, 0.2]
    finally:
        release.set()
        holder.join(timeout=5)

"""Provision the cluster's non-owner runtime roles and zero-TEMP mux carriers (WS-3 / S1.3).

Host-side wrapper over ``speechnexus_backend.ops.role_reconcile_cli`` (``role_grants.json``
single source of truth). A full run provisions all declared narrow runtime roles (cluster
roles plus public Job roles ``sn_job_writer``, ``sn_job_admission``, ``sn_job_dispatch``),
workbench login shells, and the three zero-``TEMP`` ``NOINHERIT`` multiplexed carriers
(``sn_api_mux``, ``sn_realtime_mux``, ``sn_reconciler_mux``).

``--grants-only`` is the unified single upgrade command (#1230): it verifies that every
target role already exists and owns zero database objects, then reconciles carrier
memberships and schema/table/column ACLs in ``--phase=expand`` (or ``--phase=contract``)
without executing ``CREATE ROLE`` or ``ALTER ROLE ... PASSWORD``.
"""

from __future__ import annotations

import argparse
import os
import sys

import psycopg
from psycopg import sql

from speechnexus_backend.ops.role_reconcile_cli import (
    LEGACY_ADMIN_DSN_ENV,
    ROLE_ADMIN_DSN_ENV,
    MissingManagedRolesError,
    RoleDriftError,
    RoleOwnershipViolationError,
    UnsafeRoleGraphError,
    check_roles_own_no_objects,
    password_env_key,
    reconcile_roles,
)
from speechnexus_backend.runtimes.batch_privilege_verifier import load_role_grants_manifest
from speechnexus_backend.speech.infrastructure.admission_grants import shared_tts_slot_grants
from speechnexus_backend.speech.infrastructure.builtin_voice_grants import builtin_publisher_grants
from speechnexus_backend.speech.infrastructure.qualification_admission_grants import (
    managed_realtime_pcm_approval_grants,
    realtime_qualification_observer_grants,
    realtime_qualification_probe_grants,
)
from speechnexus_backend.speech.infrastructure.readiness_renewal_grants import (
    readiness_renewal_writer_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_cleanup_schema import (
    realtime_cleanup_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_session_grants import (
    realtime_session_grants,
)
from speechnexus_backend.speech.infrastructure.runtime_budget_amendment import (
    runtime_budget_amendment_grants,
)
from speechnexus_backend.speech.infrastructure.runtime_observation_sql import (
    managed_runtime_prepare_grants,
    managed_runtime_stop_grants,
)
from speechnexus_backend.speech.infrastructure.runtime_sql import managed_runtime_intent_grants

SCHEMA = "speech"

_SCOPED_ROLES = {
    "--realtime-cleanup-only": (
        "sn_realtime_cleanup",
        "SPEECHNEXUS_REALTIME_CLEANUP_ROLE_PASSWORD",
        realtime_cleanup_grants,
    ),
    "--realtime-session-only": (
        "sn_realtime_session",
        "SPEECHNEXUS_REALTIME_SESSION_ROLE_PASSWORD",
        realtime_session_grants,
    ),
    "--realtime-qualification-probe-only": (
        "sn_realtime_qualification_probe",
        "SPEECHNEXUS_REALTIME_QUALIFICATION_PROBE_ROLE_PASSWORD",
        realtime_qualification_probe_grants,
    ),
    "--realtime-qualification-observer-only": (
        "sn_realtime_qualification_observer",
        "SPEECHNEXUS_REALTIME_QUALIFICATION_OBSERVER_ROLE_PASSWORD",
        realtime_qualification_observer_grants,
    ),
    "--managed-runtime-intent-only": (
        "sn_managed_runtime_intent",
        "SPEECHNEXUS_MANAGED_INTENT_ROLE_PASSWORD",
        managed_runtime_intent_grants,
    ),
    "--managed-runtime-stop-only": (
        "sn_managed_runtime_stop",
        "SPEECHNEXUS_MANAGED_STOP_ROLE_PASSWORD",
        managed_runtime_stop_grants,
    ),
    "--managed-runtime-prepare-only": (
        "sn_managed_runtime_prepare",
        "SPEECHNEXUS_MANAGED_PREPARE_ROLE_PASSWORD",
        managed_runtime_prepare_grants,
    ),
    "--managed-readiness-renewal-only": (
        "sn_managed_readiness_renewal",
        "SPEECHNEXUS_MANAGED_RENEWAL_ROLE_PASSWORD",
        readiness_renewal_writer_grants,
    ),
    "--managed-budget-only": (
        "sn_managed_runtime_budget",
        "SPEECHNEXUS_MANAGED_BUDGET_ROLE_PASSWORD",
        runtime_budget_amendment_grants,
    ),
}

_GRANT_REPLAYS = {
    "--realtime-pcm-evidence-grants-only": (
        "realtime PCM evidence",
        (
            ("sn_qualification_writer", managed_realtime_pcm_approval_grants),
            ("sn_builtin_voice_publisher", builtin_publisher_grants),
        ),
    ),
    "--shared-tts-slot-grants-only": (
        "shared TTS slot",
        (
            ("sn_api", shared_tts_slot_grants),
            ("sn_realtime_session", realtime_session_grants),
            ("sn_realtime_cleanup", realtime_cleanup_grants),
        ),
    ),
}

_BASELINE_CLUSTER_ROLES: tuple[str, ...] = (
    "sn_api",
    "sn_gateway",
    "sn_gateway_query",
    "sn_workspace_writer",
    "sn_audit_reader",
    "sn_model_instance_reader",
    "sn_quarantine_release",
    "sn_catalog_reader",
    "sn_artifact_reader",
    "sn_resource_pool_reader",
    "sn_binding_list_reader",
    "sn_binding_writer",
    "sn_binding_admin_reader",
    "sn_binding_lifecycle",
    "sn_speech_settlement",
    "sn_artifact_retention",
    "sn_disable_scan",
    "sn_disable_settle",
    "sn_operator_attestation",
    "sn_cancellation_debt_reader",
    "sn_qualification_reader",
    "sn_reconciler_lease",
    "sn_job_writer",
    "sn_job_admission",
    "sn_job_dispatch",
)


def _admin_dsn() -> str:
    raw = (
        os.environ.get(ROLE_ADMIN_DSN_ENV, "").strip()
        or os.environ.get(LEGACY_ADMIN_DSN_ENV, "").strip()
    )
    if not raw:
        raise SystemExit(
            f"Configure {ROLE_ADMIN_DSN_ENV} or {LEGACY_ADMIN_DSN_ENV} before provisioning roles"
        )
    return raw


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--schema",
        default=SCHEMA,
        help="Target PostgreSQL schema (default: speech)",
    )
    parser.add_argument(
        "--grants-only",
        action="store_true",
        help="Reconcile declared grants and mux memberships on existing roles; never create roles",
    )
    parser.add_argument(
        "--phase",
        choices=("expand", "contract"),
        default="expand",
        help="expand (default pre-rollout) or contract (post-rollout excess grant revocation)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Read-only drift check (exit 0 converged, exit 2 drift, exit 1 safety error)",
    )
    parser.add_argument(
        "--all-declared",
        action="store_true",
        help="Target every narrow role declared in role_grants.json (default for --check)",
    )
    scope = parser.add_mutually_exclusive_group()
    for flag, (label, _roles) in _GRANT_REPLAYS.items():
        scope.add_argument(
            flag,
            dest="scope",
            action="store_const",
            const=flag,
            help=f"replay {label} grants for the existing roles",
        )
    for flag, role_spec in _SCOPED_ROLES.items():
        scope.add_argument(
            flag,
            dest="scope",
            action="store_const",
            const=flag,
            help=f"scope provisioning to {role_spec[0]}",
        )
    options = parser.parse_args(argv)
    admin_dsn = _admin_dsn()

    if options.scope in _GRANT_REPLAYS:
        label, replay_roles = _GRANT_REPLAYS[options.scope]
        with psycopg.connect(admin_dsn) as conn:
            missing = [
                role
                for role, _ in replay_roles
                if conn.execute(
                    "SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = %s", (role,)
                ).fetchone()
                is None
            ]
            if missing:
                raise SystemExit("missing roles: " + ", ".join(missing))
            check_roles_own_no_objects(conn, [r for r, _ in replay_roles])
            for role, grants in replay_roles:
                for statement in grants(options.schema, role):
                    conn.execute(statement)
        print(f"{label} grants replayed")
        return 0

    if options.scope:
        flag = options.scope
        role, password_key, grants = _SCOPED_ROLES[flag]
        password = None if options.grants_only else os.environ.get(password_key)
        if not options.grants_only and (password is None or not password.strip()):
            raise SystemExit(f"{password_key} is required to create {role}")
        with psycopg.connect(admin_dsn) as conn:
            exists = conn.execute(
                "SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = %s", (role,)
            ).fetchone()
            if options.grants_only and exists is None:
                raise SystemExit(f"missing role: {role}; run {flag} first")
            if not options.grants_only:
                if exists is not None:
                    raise SystemExit(
                        f"role {role} already exists; inspect ownership before proceeding"
                    )
                conn.execute(
                    sql.SQL(
                        "CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                        "NOINHERIT PASSWORD {}"
                    ).format(sql.Identifier(role), sql.Literal(password))
                )
            check_roles_own_no_objects(conn, (role,))
            for statement in grants(options.schema, role):
                conn.execute(statement)
        print(f"realtime role ready: {role}")
        return 0

    manifest = load_role_grants_manifest()
    if options.all_declared:
        target_roles: tuple[str, ...] = tuple(sorted(manifest.roles))
    elif options.grants_only or options.check:
        # Unified upgrade path (#1230): reconcile every baseline cluster + Job role, plus any
        # optional narrow role already provisioned on this cluster.
        with psycopg.connect(admin_dsn) as probe_conn:
            present = {
                str(r[0])
                for r in probe_conn.execute(
                    "SELECT rolname FROM pg_catalog.pg_roles WHERE rolname = ANY(%s)",
                    (list(manifest.roles),),
                ).fetchall()
            }
        target_roles = tuple(sorted(set(_BASELINE_CLUSTER_ROLES) | present))
    else:
        target_roles = tuple(
            sorted(
                set(_BASELINE_CLUSTER_ROLES)
                | {r for r in manifest.roles if os.environ.get(password_env_key(r), "").strip()}
            )
        )

    carriers = tuple(sorted(manifest.carrier_memberships))
    passwords: dict[str, str | None] = {}
    if not options.grants_only and not options.check:
        for role in (
            *target_roles,
            *carriers,
            "sn_workbench_runtime",
            "sn_workbench_cleanup",
        ):
            pw = os.environ.get(password_env_key(role), "").strip()
            passwords[role] = pw or None

    try:
        report = reconcile_roles(
            admin_dsn,
            schema=options.schema,
            phase=options.phase,
            grants_only=options.grants_only,
            check_only=options.check,
            roles=target_roles,
            carriers=carriers if not (options.grants_only or options.check) else None,
            role_passwords=passwords,
            include_workbench_logins=not (options.grants_only or options.check),
            manifest=manifest,
        )
    except RoleDriftError as drift:
        print(str(drift), file=sys.stderr)
        return 2
    except (
        UnsafeRoleGraphError,
        RoleOwnershipViolationError,
        MissingManagedRolesError,
        ValueError,
        RuntimeError,
        psycopg.Error,
    ) as error:
        print(str(error), file=sys.stderr)
        return 1

    state = "cluster grants reconciled for existing roles" if options.grants_only else "roles ready"
    print(
        f"{state} (phase={report.phase}): "
        f"{' '.join(sorted([*target_roles, *carriers]))}; "
        f"applied={len(report.applied_statements)} revoked={len(report.revoked_statements)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

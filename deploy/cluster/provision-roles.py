"""Provision the cluster's non-owner runtime roles, or replay their grants (WS-3 / S1.3).

The first run creates every non-owner cluster runtime role and installs the declared
grant surface. A later release that declares a new table (or a new column on an
existing one) installs **only** the grants on a deployment whose roles already exist:
``--grants-only`` never creates or drops a role, refuses to run when a target role is
missing, verifies that every restricted role owns zero database objects (#1230), and
re-executes the same declared grant statements as a fresh install (plus carrier
memberships from ``role_grants.json`` whenever the multiplexed carriers exist).

For live-catalog drift checks (``--check``), post-rollout excess privilege revocation
(``--phase=contract``), or full manifest reconciliation across all declared roles and
zero-``TEMP`` multiplexed carriers (``--all-declared``), this script delegates directly
to ``speechnexus_backend.ops.role_reconcile_cli``.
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
from speechnexus_backend.speech.infrastructure.admission_grants import (
    binding_disable_admission_grants,
    shared_tts_slot_grants,
)
from speechnexus_backend.speech.infrastructure.artifact_schema import (
    artifact_reader_grants,
    artifact_retention_grants,
)
from speechnexus_backend.speech.infrastructure.asr_settlement_schema import (
    asr_settlement_writer_grants,
)
from speechnexus_backend.speech.infrastructure.asset_schema import asset_runtime_grants
from speechnexus_backend.speech.infrastructure.binding_disable_targets_schema import (
    disable_coordinator_grants,
    disable_settlement_grants,
)
from speechnexus_backend.speech.infrastructure.binding_draft_schema import binding_draft_grants
from speechnexus_backend.speech.infrastructure.binding_publication_evidence_schema import (
    binding_admin_reader_grants,
)
from speechnexus_backend.speech.infrastructure.builtin_voice_grants import (
    builtin_publisher_grants,
    operator_attestation_writer_grants,
    qualification_reader_grants,
)
from speechnexus_backend.speech.infrastructure.coordination_grants import (
    coordination_runtime_grants,
)
from speechnexus_backend.speech.infrastructure.gateway_abort_intent_schema import (
    gateway_abort_grants,
    gateway_binding_barrier_grants,
)
from speechnexus_backend.speech.infrastructure.gateway_query_grants import (
    gateway_keyed_lock_grants,
    gateway_query_grants,
    gateway_query_target_grants,
)
from speechnexus_backend.speech.infrastructure.job_cancellation_fence_schema import (
    cancellation_debt_reader_grants,
    gateway_cancellation_fence_grants,
)
from speechnexus_backend.speech.infrastructure.publication_lifecycle_schema import (
    audit_reader_grants,
    binding_lifecycle_grants,
    binding_publication_grants,
)
from speechnexus_backend.speech.infrastructure.publication_schema import (
    model_catalog_reader_grants,
)
from speechnexus_backend.speech.infrastructure.qualification_admission_grants import (
    managed_realtime_pcm_approval_grants,
    realtime_qualification_observer_grants,
    realtime_qualification_probe_grants,
)
from speechnexus_backend.speech.infrastructure.qualified_speech_facts_postgres import (
    speech_synthesis_reader_grants,
)
from speechnexus_backend.speech.infrastructure.quarantine_release_schema import (
    quarantine_release_grants,
)
from speechnexus_backend.speech.infrastructure.readiness_renewal_grants import (
    readiness_renewal_writer_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_cleanup_schema import (
    realtime_cleanup_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_session_fence_schema import (
    gateway_realtime_asr_segment_grants,
    gateway_realtime_fence_grants,
    gateway_realtime_pcm_profile_grants,
    gateway_realtime_stream_claim_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_session_grants import (
    realtime_session_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_tts_profile_schema import (
    realtime_tts_profile_grants,
    realtime_tts_qualification_profile_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_tts_text_schema import (
    gateway_realtime_tts_text_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_tts_unit_schema import (
    gateway_realtime_tts_unit_grants,
)
from speechnexus_backend.speech.infrastructure.reconciler_lease_schema import (
    reconciler_lease_grants,
)
from speechnexus_backend.speech.infrastructure.runtime_budget_amendment import (
    runtime_budget_amendment_grants,
)
from speechnexus_backend.speech.infrastructure.runtime_observation_sql import (
    managed_runtime_prepare_grants,
    managed_runtime_stop_grants,
)
from speechnexus_backend.speech.infrastructure.runtime_sql import managed_runtime_intent_grants
from speechnexus_backend.speech.infrastructure.settlement_worker_verifier import (
    settlement_worker_grants,
)
from speechnexus_backend.speech.infrastructure.telemetry_rollup_schema import (
    admin_observability_reader_grants,
    telemetry_rollup_writer_grants,
)
from speechnexus_backend.speech.infrastructure.workspace_schema import workspace_writer_grants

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

_CLUSTER_ROLE_PASSWORD_KEYS: dict[str, str] = {
    "sn_api": "SPEECHNEXUS_API_ROLE_PASSWORD",
    "sn_gateway": "SPEECHNEXUS_GATEWAY_ROLE_PASSWORD",
    "sn_gateway_query": "SPEECHNEXUS_GATEWAY_QUERY_ROLE_PASSWORD",
    "sn_workspace_writer": "SPEECHNEXUS_WORKSPACE_WRITER_ROLE_PASSWORD",
    "sn_audit_reader": "SPEECHNEXUS_AUDIT_READER_ROLE_PASSWORD",
    "sn_model_instance_reader": "SPEECHNEXUS_MODEL_INSTANCE_READER_ROLE_PASSWORD",
    "sn_quarantine_release": "SPEECHNEXUS_QUARANTINE_RELEASE_ROLE_PASSWORD",
    "sn_catalog_reader": "SPEECHNEXUS_CATALOG_READER_ROLE_PASSWORD",
    "sn_artifact_reader": "SPEECHNEXUS_ARTIFACT_READER_ROLE_PASSWORD",
    "sn_resource_pool_reader": "SPEECHNEXUS_RESOURCE_POOL_READER_ROLE_PASSWORD",
    "sn_binding_list_reader": "SPEECHNEXUS_BINDING_LIST_READER_ROLE_PASSWORD",
    "sn_binding_writer": "SPEECHNEXUS_BINDING_WRITER_ROLE_PASSWORD",
    "sn_binding_admin_reader": "SPEECHNEXUS_BINDING_ADMIN_READER_ROLE_PASSWORD",
    "sn_binding_lifecycle": "SPEECHNEXUS_BINDING_LIFECYCLE_ROLE_PASSWORD",
    "sn_speech_settlement": "SPEECHNEXUS_SPEECH_SETTLEMENT_ROLE_PASSWORD",
    "sn_workbench_runtime": "SPEECHNEXUS_WORKBENCH_RUNTIME_ROLE_PASSWORD",
    "sn_workbench_cleanup": "SPEECHNEXUS_WORKBENCH_CLEANUP_ROLE_PASSWORD",
    "sn_artifact_retention": "SPEECHNEXUS_ARTIFACT_RETENTION_ROLE_PASSWORD",
    "sn_disable_scan": "SPEECHNEXUS_DISABLE_SCAN_ROLE_PASSWORD",
    "sn_disable_settle": "SPEECHNEXUS_DISABLE_SETTLE_ROLE_PASSWORD",
    "sn_operator_attestation": "SPEECHNEXUS_OPERATOR_ATTESTATION_ROLE_PASSWORD",
    "sn_cancellation_debt_reader": "SPEECHNEXUS_CANCELLATION_DEBT_READER_ROLE_PASSWORD",
    "sn_qualification_reader": "SPEECHNEXUS_QUALIFICATION_READER_ROLE_PASSWORD",
    "sn_reconciler_lease": "SPEECHNEXUS_RECONCILER_LEASE_ROLE_PASSWORD",
    "sn_admin_observability_reader": "SPEECHNEXUS_ADMIN_OBSERVABILITY_READER_ROLE_PASSWORD",
    "sn_telemetry_writer": "SPEECHNEXUS_TELEMETRY_WRITER_ROLE_PASSWORD",
}
_CLUSTER_ROLE_NAMES: tuple[str, ...] = tuple(_CLUSTER_ROLE_PASSWORD_KEYS)


def _required_cluster_role_passwords() -> dict[str, str]:
    values = (
        os.environ["SPEECHNEXUS_API_ROLE_PASSWORD"],
        os.environ["SPEECHNEXUS_GATEWAY_ROLE_PASSWORD"],
        os.environ["SPEECHNEXUS_GATEWAY_QUERY_ROLE_PASSWORD"],
        os.environ["SPEECHNEXUS_WORKSPACE_WRITER_ROLE_PASSWORD"],
        os.environ["SPEECHNEXUS_AUDIT_READER_ROLE_PASSWORD"],
        os.environ["SPEECHNEXUS_MODEL_INSTANCE_READER_ROLE_PASSWORD"],
        os.environ["SPEECHNEXUS_QUARANTINE_RELEASE_ROLE_PASSWORD"],
        os.environ["SPEECHNEXUS_CATALOG_READER_ROLE_PASSWORD"],
        os.environ["SPEECHNEXUS_ARTIFACT_READER_ROLE_PASSWORD"],
        os.environ["SPEECHNEXUS_RESOURCE_POOL_READER_ROLE_PASSWORD"],
        os.environ["SPEECHNEXUS_BINDING_LIST_READER_ROLE_PASSWORD"],
        os.environ["SPEECHNEXUS_BINDING_WRITER_ROLE_PASSWORD"],
        os.environ["SPEECHNEXUS_BINDING_ADMIN_READER_ROLE_PASSWORD"],
        os.environ["SPEECHNEXUS_BINDING_LIFECYCLE_ROLE_PASSWORD"],
        os.environ["SPEECHNEXUS_SPEECH_SETTLEMENT_ROLE_PASSWORD"],
        os.environ["SPEECHNEXUS_WORKBENCH_RUNTIME_ROLE_PASSWORD"],
        os.environ["SPEECHNEXUS_WORKBENCH_CLEANUP_ROLE_PASSWORD"],
        os.environ["SPEECHNEXUS_ARTIFACT_RETENTION_ROLE_PASSWORD"],
        os.environ["SPEECHNEXUS_DISABLE_SCAN_ROLE_PASSWORD"],
        os.environ["SPEECHNEXUS_DISABLE_SETTLE_ROLE_PASSWORD"],
        os.environ["SPEECHNEXUS_OPERATOR_ATTESTATION_ROLE_PASSWORD"],
        os.environ["SPEECHNEXUS_CANCELLATION_DEBT_READER_ROLE_PASSWORD"],
        os.environ["SPEECHNEXUS_QUALIFICATION_READER_ROLE_PASSWORD"],
        os.environ["SPEECHNEXUS_RECONCILER_LEASE_ROLE_PASSWORD"],
        os.environ["SPEECHNEXUS_ADMIN_OBSERVABILITY_READER_ROLE_PASSWORD"],
        os.environ["SPEECHNEXUS_TELEMETRY_WRITER_ROLE_PASSWORD"],
    )
    return dict(zip(_CLUSTER_ROLE_NAMES, values, strict=True))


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


def _enforce_zero_owned_objects(conn: psycopg.Connection[object], roles: tuple[str, ...]) -> None:
    try:
        check_roles_own_no_objects(conn, roles)  # type: ignore[arg-type]
    except RoleOwnershipViolationError as error:
        raise SystemExit(str(error)) from None


def _apply_declared_cluster_grants(conn: psycopg.Connection[object], schema: str) -> None:
    for statement in (
        *coordination_runtime_grants(schema, speech_role="sn_api", gateway_role="sn_gateway"),
        *asset_runtime_grants(schema, "sn_api"),
        *speech_synthesis_reader_grants(schema, "sn_api"),
        *asr_settlement_writer_grants(schema, "sn_api"),
        *settlement_worker_grants(schema, "sn_speech_settlement"),
        *disable_coordinator_grants(schema, "sn_disable_scan"),
        *disable_settlement_grants(schema, "sn_disable_settle"),
        *binding_disable_admission_grants(schema, "sn_api"),
        *shared_tts_slot_grants(schema, "sn_api"),
        *artifact_retention_grants(schema, "sn_artifact_retention"),
        *operator_attestation_writer_grants(schema, "sn_operator_attestation"),
        *qualification_reader_grants(schema, "sn_qualification_reader"),
        *gateway_query_grants(schema, "sn_gateway_query"),
        *gateway_keyed_lock_grants(schema, "sn_gateway"),
        *gateway_cancellation_fence_grants(schema, "sn_gateway"),
        *gateway_query_target_grants(schema, "sn_gateway"),
        *gateway_abort_grants(schema, "sn_gateway"),
        *gateway_binding_barrier_grants(schema, "sn_gateway"),
        *gateway_realtime_fence_grants(schema, "sn_gateway"),
        *gateway_realtime_pcm_profile_grants(schema, "sn_gateway"),
        *gateway_realtime_stream_claim_grants(schema, "sn_gateway"),
        *gateway_realtime_asr_segment_grants(schema, "sn_gateway"),
        *realtime_tts_profile_grants(schema, "sn_gateway"),
        *realtime_tts_qualification_profile_grants(schema, "sn_gateway"),
        *gateway_realtime_tts_text_grants(schema, "sn_gateway"),
        *gateway_realtime_tts_unit_grants(schema, "sn_gateway"),
        *workspace_writer_grants(schema, "sn_workspace_writer"),
        *audit_reader_grants(schema, "sn_audit_reader"),
        *model_catalog_reader_grants(schema, "sn_catalog_reader"),
        *artifact_reader_grants(schema, "sn_artifact_reader"),
        *binding_draft_grants(schema, "sn_binding_writer"),
        *binding_admin_reader_grants(schema, "sn_binding_admin_reader"),
        *binding_lifecycle_grants(schema, "sn_binding_lifecycle"),
        *binding_publication_grants(schema, "sn_binding_lifecycle"),
        *quarantine_release_grants(schema, "sn_quarantine_release"),
        *cancellation_debt_reader_grants(schema, "sn_cancellation_debt_reader"),
        *reconciler_lease_grants(schema, "sn_reconciler_lease"),
        *admin_observability_reader_grants(schema, "sn_admin_observability_reader"),
        *telemetry_rollup_writer_grants(schema, "sn_telemetry_writer"),
    ):
        conn.execute(statement)

    conn.execute(
        sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
            sql.Identifier(schema), sql.Identifier("sn_model_instance_reader")
        )
    )
    conn.execute(
        sql.SQL("GRANT SELECT ON {}.engine_instances, {}.speech_binding_revisions TO {}").format(
            sql.Identifier(schema),
            sql.Identifier(schema),
            sql.Identifier("sn_model_instance_reader"),
        )
    )
    conn.execute(
        sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
            sql.Identifier(schema), sql.Identifier("sn_resource_pool_reader")
        )
    )
    conn.execute(
        sql.SQL("GRANT SELECT ON {}.engine_instances, {}.resource_pools TO {}").format(
            sql.Identifier(schema),
            sql.Identifier(schema),
            sql.Identifier("sn_resource_pool_reader"),
        )
    )
    conn.execute(
        sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
            sql.Identifier(schema), sql.Identifier("sn_binding_list_reader")
        )
    )
    conn.execute(
        sql.SQL(
            "GRANT SELECT ON {}.speech_binding_families, {}.speech_binding_revisions, "
            "{}.speech_publications, {}.speech_publication_heads, "
            "{}.speech_publication_retirements TO {}"
        ).format(
            sql.Identifier(schema),
            sql.Identifier(schema),
            sql.Identifier(schema),
            sql.Identifier(schema),
            sql.Identifier(schema),
            sql.Identifier("sn_binding_list_reader"),
        )
    )
    conn.execute(
        sql.SQL(
            "GRANT SELECT ON {}.speech_publications, {}.speech_binding_revisions, "
            "{}.speech_publication_heads, {}.speech_publication_retirements TO {}"
        ).format(
            sql.Identifier(schema),
            sql.Identifier(schema),
            sql.Identifier(schema),
            sql.Identifier(schema),
            sql.Identifier("sn_api"),
        )
    )

    manifest = load_role_grants_manifest()
    for carrier, members in sorted(manifest.carrier_memberships.items()):
        if conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (carrier,)).fetchone() is None:
            continue
        _enforce_zero_owned_objects(conn, (carrier,))
        for member in sorted(members):
            if (
                conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (member,)).fetchone()
                is not None
            ):
                conn.execute(
                    sql.SQL("GRANT {} TO {}").format(
                        sql.Identifier(member), sql.Identifier(carrier)
                    )
                )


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
        help="apply the declared grants to existing roles; never create or drop a role",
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
        help="Target every narrow role and mux carrier declared in role_grants.json",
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
                if conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
                is None
            ]
            if missing:
                raise SystemExit("missing roles: " + ", ".join(missing))
            _enforce_zero_owned_objects(conn, tuple(r for r, _ in replay_roles))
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
            exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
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
            _enforce_zero_owned_objects(conn, (role,))
            for statement in grants(options.schema, role):
                conn.execute(statement)
        print(f"realtime role ready: {role}")
        return 0

    if options.check or options.phase == "contract" or options.all_declared:
        manifest = load_role_grants_manifest()
        carriers = tuple(sorted(manifest.carrier_memberships))
        target_roles = (
            tuple(sorted(manifest.roles))
            if options.all_declared
            else tuple(sorted(r for r in _CLUSTER_ROLE_NAMES if r in manifest.roles))
        )
        passwords: dict[str, str | None] = {}
        if not options.grants_only and not options.check:
            for role in (*target_roles, *carriers, "sn_workbench_runtime", "sn_workbench_cleanup"):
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
                carriers=carriers if options.all_declared else None,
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
        print(
            f"cluster roles reconciled (phase={report.phase}): "
            f"applied={len(report.applied_statements)} revoked={len(report.revoked_statements)}"
        )
        return 0

    role_passwords = {} if options.grants_only else _required_cluster_role_passwords()
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        if options.grants_only:
            missing = [
                role
                for role in _CLUSTER_ROLE_NAMES
                if conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
                is None
            ]
            if missing:
                raise SystemExit(
                    "missing roles: " + ", ".join(missing) + "; run without --grants-only first"
                )
        else:
            for role in _CLUSTER_ROLE_NAMES:
                if conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone():
                    raise SystemExit(
                        f"role {role} already exists; inspect ownership before proceeding"
                    )
            db_row = conn.execute("SELECT current_database()").fetchone()
            assert db_row is not None
            database = str(db_row[0])
            conn.execute(
                sql.SQL("REVOKE CREATE, TEMPORARY ON DATABASE {} FROM PUBLIC").format(
                    sql.Identifier(database)
                )
            )
            conn.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
            large_object_writers = (
                "lo_create",
                "lo_creat",
                "lo_from_bytea",
                "lo_import",
                "lo_export",
                "lo_unlink",
                "lo_put",
                "lo_truncate",
                "lo_truncate64",
                "lowrite",
            )
            for (signature,) in conn.execute(
                "SELECT p.oid::regprocedure::text FROM pg_proc p "
                "JOIN pg_namespace n ON n.oid=p.pronamespace "
                "WHERE n.nspname='pg_catalog' AND p.proname=ANY(%s)",
                (list(large_object_writers),),
            ).fetchall():
                conn.execute(
                    sql.SQL("REVOKE EXECUTE ON FUNCTION {} FROM PUBLIC").format(sql.SQL(signature))
                )
            for role, password in role_passwords.items():
                exists = conn.execute(
                    "SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)
                ).fetchone()
                if exists is not None:
                    raise SystemExit(f"role {role} appeared during setup; stop without changing it")
                conn.execute(
                    sql.SQL(
                        "CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT"
                    ).format(sql.Identifier(role))
                )
                conn.execute(
                    sql.SQL("ALTER ROLE {} PASSWORD {}").format(
                        sql.Identifier(role), sql.Literal(password)
                    )
                )
                memberships = conn.execute(
                    "SELECT 1 FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member "
                    "WHERE r.rolname = %s LIMIT 1",
                    (role,),
                ).fetchone()
                forbidden = conn.execute(
                    "SELECT rolsuper OR rolcreatedb OR rolcreaterole FROM pg_roles "
                    "WHERE rolname = %s",
                    (role,),
                ).fetchone()
                if memberships is not None or forbidden is None or any(forbidden):
                    raise SystemExit(f"role {role} is not a fresh non-owner runtime role")

        _enforce_zero_owned_objects(conn, _CLUSTER_ROLE_NAMES)
        _apply_declared_cluster_grants(conn, options.schema)

    state = "cluster grants replayed for existing roles" if options.grants_only else "roles ready"
    print(state + ": " + " ".join(sorted(_CLUSTER_ROLE_NAMES)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

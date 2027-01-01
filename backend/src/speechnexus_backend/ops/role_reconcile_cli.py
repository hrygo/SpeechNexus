"""Expand/Contract PostgreSQL role & privilege reconciler from ``role_grants.json`` (WS-3 / S1.3).

Unifies cluster runtime roles, public Job runtime roles (``sn_job_writer``,
``sn_job_admission``, ``sn_job_dispatch``), and zero-``TEMP`` multiplexed carrier logins
(``sn_api_mux``, ``sn_realtime_mux``, ``sn_reconciler_mux``) under one package-resident CLI:
``speechnexus-reconcile-roles``.

Exit code contract:
- ``0``: Target role graph and privilege surface converged (or clean under ``--check``).
- ``1``: Database failure, missing target role under ``--grants-only``, non-owner role owns
         database objects (``RoleOwnershipViolationError``), or high-sensitivity/``TEMP``
         mux graph hazard (``UnsafeRoleGraphError``).
- ``2``: ``--check`` read-only audit detected unapplied privilege or membership drift.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from speechnexus_backend.runtimes.batch_privilege_verifier import (
    FORBIDDEN_MUX_ROLES,
    RoleGrantsManifest,
    TableGrantSpec,
    load_role_grants_manifest,
)
from speechnexus_backend.speech.infrastructure.job_schema import checked_sql_name
from speechnexus_backend.speech.infrastructure.realtime_tts_unit_schema import (
    realtime_tts_deletion_grants,
)
from speechnexus_portable_sql.vendor import psycopg, sql

ROLE_ADMIN_DSN_ENV = "SPEECHNEXUS_ROLE_ADMIN_DATABASE_URL"
LEGACY_ADMIN_DSN_ENV = "SN_ADMIN_DSN"
ReconcilePhase = Literal["expand", "contract"]

_REALTIME_TTS_DELETION_PROCS: tuple[tuple[str, str], ...] = (
    ("speech_realtime_tts_deletion_facts", "text, text, text, boolean"),
    ("speech_redact_realtime_tts_units", "text"),
)
_WORKBENCH_LOGIN_ROLES: tuple[str, ...] = (
    "sn_workbench_runtime",
    "sn_workbench_cleanup",
)
_LARGE_OBJECT_WRITERS: tuple[str, ...] = (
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


class UnsafeRoleGraphError(RuntimeError):
    """Raised when a carrier reaches a forbidden role, holds direct grants, or holds TEMP."""


class RoleOwnershipViolationError(RuntimeError):
    """Raised when a restricted runtime or carrier role owns any database object."""


class MissingManagedRolesError(RuntimeError):
    """Raised under ``--grants-only`` when one or more target roles do not exist."""


class RoleDriftError(RuntimeError):
    """Raised under ``--check`` when live privileges diverge from ``role_grants.json``."""

    def __init__(self, message: str, *, report: ReconcileReport) -> None:
        super().__init__(message)
        self.report = report


@dataclass(frozen=True, slots=True)
class ReconcileReport:
    """Structured summary of an expand or contract reconciliation pass."""

    schema: str
    phase: ReconcilePhase
    grants_only: bool
    check_only: bool
    created_roles: tuple[str, ...]
    applied_statements: tuple[str, ...]
    revoked_statements: tuple[str, ...]
    pending_revocations: tuple[str, ...]

    @property
    def has_drift(self) -> bool:
        if self.phase == "expand":
            return bool(self.applied_statements)
        return bool(self.applied_statements or self.revoked_statements)


def password_env_key(role: str) -> str:
    """Return the canonical ``SPEECHNEXUS_<ROLE>_ROLE_PASSWORD`` key for ``role``."""
    stem = role.removeprefix("sn_").upper()
    return f"SPEECHNEXUS_{stem}_ROLE_PASSWORD"


def _resolve_admin_dsn(environ: Mapping[str, str] | None = None) -> str:
    env = os.environ if environ is None else environ
    for key in (ROLE_ADMIN_DSN_ENV, LEGACY_ADMIN_DSN_ENV):
        raw = env.get(key, "").strip()
        if raw:
            return raw
    raise ValueError(
        f"Configure {ROLE_ADMIN_DSN_ENV} (or host fallback {LEGACY_ADMIN_DSN_ENV}) "
        "before running role reconciliation"
    )


def check_roles_own_no_objects(
    conn: psycopg.Connection[Any],
    roles: Iterable[str],
) -> None:
    """Refuse to reconcile grants if any restricted runtime or carrier role owns objects (#1230)."""
    target_roles = sorted(dict.fromkeys(roles))
    if not target_roles:
        return

    super_rows = conn.execute(
        "SELECT rolname, rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls "
        "FROM pg_catalog.pg_roles WHERE rolname = ANY(%s) "
        "AND (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls) "
        "ORDER BY rolname",
        (target_roles,),
    ).fetchall()
    if super_rows:
        details = ", ".join(str(row[0]) for row in super_rows)
        raise RoleOwnershipViolationError(
            f"Restricted runtime role(s) hold elevated cluster attributes "
            f"(SUPERUSER/CREATEDB/CREATEROLE/REPLICATION/BYPASSRLS): {details}"
        )

    db_owners = conn.execute(
        "SELECT r.rolname, d.datname FROM pg_catalog.pg_database d "
        "JOIN pg_catalog.pg_roles r ON r.oid = d.datdba "
        "WHERE r.rolname = ANY(%s) ORDER BY r.rolname, d.datname",
        (target_roles,),
    ).fetchall()

    ns_owners = conn.execute(
        "SELECT r.rolname, n.nspname FROM pg_catalog.pg_namespace n "
        "JOIN pg_catalog.pg_roles r ON r.oid = n.nspowner "
        "WHERE r.rolname = ANY(%s) ORDER BY r.rolname, n.nspname",
        (target_roles,),
    ).fetchall()

    rel_owners = conn.execute(
        "SELECT r.rolname, n.nspname || '.' || c.relname "
        "FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_catalog.pg_roles r ON r.oid = c.relowner "
        "WHERE r.rolname = ANY(%s) ORDER BY r.rolname, n.nspname, c.relname",
        (target_roles,),
    ).fetchall()

    shdepend_owners = conn.execute(
        "SELECT r.rolname, "
        "pg_catalog.pg_describe_object(s.classid, s.objid, s.objsubid) "
        "FROM pg_catalog.pg_shdepend s "
        "JOIN pg_catalog.pg_roles r ON r.oid = s.refobjid "
        "LEFT JOIN pg_catalog.pg_database d ON d.datname = pg_catalog.current_database() "
        "WHERE s.deptype = 'o' AND r.rolname = ANY(%s) "
        "AND (s.dbid = 0 OR s.dbid = d.oid) "
        "ORDER BY r.rolname, 2",
        (target_roles,),
    ).fetchall()

    owned_by_role: dict[str, list[str]] = {}
    for rolname, datname in db_owners:
        owned_by_role.setdefault(str(rolname), []).append(f"database:{datname}")
    for rolname, nspname in ns_owners:
        owned_by_role.setdefault(str(rolname), []).append(f"schema:{nspname}")
    for rolname, qualified in rel_owners:
        owned_by_role.setdefault(str(rolname), []).append(f"relation:{qualified}")
    for rolname, description in shdepend_owners:
        label = f"object:{description}"
        items = owned_by_role.setdefault(str(rolname), [])
        if label not in items:
            items.append(label)

    if owned_by_role:
        summary = "; ".join(
            f"{role} owns {', '.join(items)}" for role, items in sorted(owned_by_role.items())
        )
        raise RoleOwnershipViolationError(
            f"Restricted runtime role(s) must own zero database objects: {summary}"
        )


def _check_role_graph_safety(
    conn: psycopg.Connection[Any],
    *,
    schema: str,
    manifest: RoleGrantsManifest,
    target_roles: Sequence[str],
    target_carriers: Sequence[str],
) -> None:
    """Abort with ``UnsafeRoleGraphError`` on mux contamination, ``INHERIT``, or ``TEMP`` grants."""
    db_row = conn.execute(
        "SELECT d.oid, d.datname, pg_catalog.has_database_privilege(0, d.oid, 'TEMP') "
        "FROM pg_catalog.pg_database d WHERE d.datname = pg_catalog.current_database()"
    ).fetchone()
    assert db_row is not None
    db_oid, db_name, public_temp = int(db_row[0]), str(db_row[1]), bool(db_row[2])

    problems: list[str] = []
    if public_temp:
        problems.append(
            f"PUBLIC holds TEMP privilege on database {db_name}; "
            f"run REVOKE TEMPORARY ON DATABASE {db_name} FROM PUBLIC;"
        )

    all_checked = sorted(dict.fromkeys([*target_roles, *target_carriers]))
    if all_checked:
        temp_rows = conn.execute(
            "SELECT r.rolname, r.rolinherit "
            "FROM pg_catalog.pg_roles r "
            "WHERE r.rolname = ANY(%s) "
            "AND pg_catalog.has_database_privilege(r.oid, %s, 'TEMP') "
            "ORDER BY r.rolname",
            (all_checked, db_oid),
        ).fetchall()
        for rolname, _inherit in temp_rows:
            problems.append(
                f"Role {rolname} holds TEMP privilege on database {db_name}; "
                f"run REVOKE TEMPORARY ON DATABASE {db_name} FROM {rolname};"
            )

    for carrier in target_carriers:
        allowed_members = manifest.carrier_memberships[carrier]
        c_row = conn.execute(
            "SELECT oid, rolinherit FROM pg_catalog.pg_roles WHERE rolname = %s",
            (carrier,),
        ).fetchone()
        if c_row is None:
            continue
        carrier_oid, rolinherit = int(c_row[0]), bool(c_row[1])
        if rolinherit:
            problems.append(
                f"Carrier {carrier} has rolinherit=true; run ALTER ROLE {carrier} NOINHERIT;"
            )

        direct_rels = conn.execute(
            "SELECT c.relname FROM pg_catalog.pg_class c "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = %s AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S') AND ("
            "CASE WHEN c.relkind = 'S' THEN "
            "pg_catalog.has_sequence_privilege(%s, c.oid, 'USAGE,SELECT,UPDATE') "
            "ELSE ("
            "pg_catalog.has_table_privilege("
            "%s, c.oid, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') "
            "OR pg_catalog.has_any_column_privilege("
            "%s, c.oid, 'SELECT,INSERT,UPDATE,REFERENCES')) END) "
            "ORDER BY c.relname",
            (schema, carrier_oid, carrier_oid, carrier_oid),
        ).fetchall()
        for (relname,) in direct_rels:
            problems.append(
                f"Carrier {carrier} holds direct privileges on {schema}.{relname}; "
                f"carrier direct grant count must be 0"
            )

        reachable = conn.execute(
            "SELECT r.rolname, pg_catalog.has_database_privilege(r.oid, %s, 'TEMP') "
            "FROM pg_catalog.pg_roles r "
            "WHERE r.oid <> %s AND pg_catalog.pg_has_role(%s, r.oid, 'MEMBER') "
            "ORDER BY r.rolname",
            (db_oid, carrier_oid, carrier_oid),
        ).fetchall()
        for member_name, member_temp in reachable:
            m_str = str(member_name)
            if m_str in FORBIDDEN_MUX_ROLES or m_str.startswith("pg_"):
                problems.append(
                    f"Carrier {carrier} reaches forbidden high-sensitivity or predefined role "
                    f"{m_str}; run REVOKE {m_str} FROM {carrier};"
                )
            elif m_str not in allowed_members:
                problems.append(
                    f"Carrier {carrier} reaches undeclared role {m_str} outside "
                    f"carrier_memberships[{carrier!r}]; run REVOKE {m_str} FROM {carrier};"
                )
            if bool(member_temp):
                problems.append(
                    f"Reachable carrier member {m_str} holds TEMP privilege on database {db_name}"
                )

    if problems:
        raise UnsafeRoleGraphError("; ".join(problems))


def _existing_roles(conn: psycopg.Connection[Any], names: Sequence[str]) -> set[str]:
    if not names:
        return set()
    rows = conn.execute(
        "SELECT rolname FROM pg_catalog.pg_roles WHERE rolname = ANY(%s)",
        (list(names),),
    ).fetchall()
    return {str(row[0]) for row in rows}


def _harden_database_public_defaults(conn: psycopg.Connection[Any]) -> None:
    db_row = conn.execute("SELECT pg_catalog.current_database()").fetchone()
    assert db_row is not None
    database = str(db_row[0])
    conn.execute(
        sql.SQL("REVOKE CREATE, TEMPORARY ON DATABASE {} FROM PUBLIC").format(
            sql.Identifier(database)
        )
    )
    conn.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
    for (signature,) in conn.execute(
        "SELECT p.oid::regprocedure::text FROM pg_catalog.pg_proc p "
        "JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname = 'pg_catalog' AND p.proname = ANY(%s)",
        (list(_LARGE_OBJECT_WRITERS),),
    ).fetchall():
        conn.execute(
            sql.SQL("REVOKE EXECUTE ON FUNCTION {} FROM PUBLIC").format(sql.SQL(str(signature)))
        )


def _render_stmt(conn: psycopg.Connection[Any], composed: sql.Composable) -> str:
    return composed.as_string(conn)


def _compute_role_privilege_plan(
    conn: psycopg.Connection[Any],
    *,
    schema: str,
    manifest: RoleGrantsManifest,
    target_roles: Sequence[str],
    target_carriers: Sequence[str],
) -> tuple[list[str], list[str]]:
    """Compute ``(grants_to_apply, grants_to_revoke)`` SQL statements in deterministic order."""
    ns_row = conn.execute(
        "SELECT oid FROM pg_catalog.pg_namespace WHERE nspname = %s",
        (schema,),
    ).fetchone()
    if ns_row is None:
        raise RuntimeError(f"Target schema {schema!r} does not exist; run migrations first")
    schema_oid = int(ns_row[0])

    schema_relations: dict[str, tuple[int, tuple[str, ...]]] = {}
    rel_rows = conn.execute(
        "SELECT c.oid, c.relname FROM pg_catalog.pg_class c "
        "WHERE c.relnamespace = %s AND c.relkind IN ('r', 'p', 'v', 'm', 'f') "
        "ORDER BY c.relname",
        (schema_oid,),
    ).fetchall()
    for rel_oid_raw, rel_name_raw in rel_rows:
        rel_oid = int(rel_oid_raw)
        col_rows = conn.execute(
            "SELECT a.attname FROM pg_catalog.pg_attribute a "
            "WHERE a.attrelid = %s AND a.attnum > 0 AND NOT a.attisdropped "
            "ORDER BY a.attname",
            (rel_oid,),
        ).fetchall()
        schema_relations[str(rel_name_raw)] = (
            rel_oid,
            tuple(str(r[0]) for r in col_rows),
        )

    apply_stmts: list[str] = []
    revoke_stmts: list[str] = []

    for role in target_roles:
        role_id = sql.Identifier(role)
        schema_id = sql.Identifier(schema)

        usage_row = conn.execute(
            "SELECT pg_catalog.has_schema_privilege(%s, %s, 'USAGE'), "
            "pg_catalog.has_schema_privilege(%s, %s, 'CREATE')",
            (role, schema_oid, role, schema_oid),
        ).fetchone()
        assert usage_row is not None
        has_usage, has_create = bool(usage_row[0]), bool(usage_row[1])
        if not has_usage:
            apply_stmts.append(
                _render_stmt(
                    conn,
                    sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(schema_id, role_id),
                )
            )
        if has_create:
            revoke_stmts.append(
                _render_stmt(
                    conn,
                    sql.SQL("REVOKE CREATE ON SCHEMA {} FROM {}").format(schema_id, role_id),
                )
            )

        declared_tables: dict[str, TableGrantSpec] = {}
        for qualified, spec in manifest.roles[role].items():
            _decl_schema, table_name = qualified.split(".", 1)
            declared_tables[table_name] = spec

        for missing_rel in sorted(set(declared_tables) - set(schema_relations)):
            raise RuntimeError(
                f"Relation {schema}.{missing_rel} declared for {role} is missing from live schema"
            )

        # Inspect every live relation in target schema for this role.
        for table_name, (rel_oid, all_cols) in schema_relations.items():
            rel_ident = sql.Identifier(schema, table_name)
            priv_row = conn.execute(
                "SELECT "
                "pg_catalog.has_table_privilege(%s, %s, 'SELECT'), "
                "pg_catalog.has_table_privilege(%s, %s, 'INSERT'), "
                "pg_catalog.has_table_privilege(%s, %s, 'UPDATE'), "
                "pg_catalog.has_table_privilege(%s, %s, 'DELETE'), "
                "pg_catalog.has_table_privilege(%s, %s, 'TRUNCATE,REFERENCES,TRIGGER'), "
                "pg_catalog.has_any_column_privilege(%s, %s, 'SELECT,INSERT,UPDATE,REFERENCES')",
                (
                    role,
                    rel_oid,
                    role,
                    rel_oid,
                    role,
                    rel_oid,
                    role,
                    rel_oid,
                    role,
                    rel_oid,
                    role,
                    rel_oid,
                ),
            ).fetchone()
            assert priv_row is not None
            t_sel, t_ins, t_upd, t_del, t_extra, any_col = (bool(v) for v in priv_row)

            table_spec = declared_tables.get(table_name)
            if table_spec is None:
                if t_sel or t_ins or t_upd or t_del or t_extra or any_col:
                    revoke_stmts.append(
                        _render_stmt(
                            conn,
                            sql.SQL("REVOKE ALL PRIVILEGES ON TABLE {} FROM {}").format(
                                rel_ident, role_id
                            ),
                        )
                    )
                continue

            if t_extra:
                revoke_stmts.append(
                    _render_stmt(
                        conn,
                        sql.SQL("REVOKE TRUNCATE, REFERENCES, TRIGGER ON TABLE {} FROM {}").format(
                            rel_ident, role_id
                        ),
                    )
                )

            col_priv_rows = (
                conn.execute(
                    "SELECT a.attname, "
                    "pg_catalog.has_column_privilege(%s, %s, a.attnum, 'SELECT'), "
                    "pg_catalog.has_column_privilege(%s, %s, a.attnum, 'INSERT'), "
                    "pg_catalog.has_column_privilege(%s, %s, a.attnum, 'UPDATE'), "
                    "pg_catalog.has_column_privilege(%s, %s, a.attnum, 'REFERENCES') "
                    "FROM pg_catalog.pg_attribute a "
                    "WHERE a.attrelid = %s AND a.attnum > 0 AND NOT a.attisdropped "
                    "ORDER BY a.attname",
                    (role, rel_oid, role, rel_oid, role, rel_oid, role, rel_oid, rel_oid),
                ).fetchall()
                if any_col
                else []
            )
            c_sel = {str(r[0]) for r in col_priv_rows if bool(r[1])}
            c_ins = {str(r[0]) for r in col_priv_rows if bool(r[2])}
            c_upd = {str(r[0]) for r in col_priv_rows if bool(r[3])}
            c_ref = sorted(str(r[0]) for r in col_priv_rows if bool(r[4]))
            if c_ref:
                cols_sql = sql.SQL(", ").join(sql.Identifier(c) for c in c_ref)
                revoke_stmts.append(
                    _render_stmt(
                        conn,
                        sql.SQL("REVOKE REFERENCES ({}) ON TABLE {} FROM {}").format(
                            cols_sql, rel_ident, role_id
                        ),
                    )
                )

            _plan_column_or_table_privilege(
                conn,
                privilege="SELECT",
                expected=table_spec.select,
                table_held=t_sel,
                actual_cols=c_sel,
                all_cols=all_cols,
                rel_ident=rel_ident,
                role_id=role_id,
                apply_stmts=apply_stmts,
                revoke_stmts=revoke_stmts,
            )
            _plan_column_or_table_privilege(
                conn,
                privilege="INSERT",
                expected=table_spec.insert,
                table_held=t_ins,
                actual_cols=c_ins,
                all_cols=all_cols,
                rel_ident=rel_ident,
                role_id=role_id,
                apply_stmts=apply_stmts,
                revoke_stmts=revoke_stmts,
            )

            # UPDATE is strictly column-level in role_grants.json (wildcard '*' forbidden).
            expected_upd = set(table_spec.update)
            if t_upd:
                revoke_stmts.append(
                    _render_stmt(
                        conn,
                        sql.SQL("REVOKE UPDATE ON TABLE {} FROM {}").format(rel_ident, role_id),
                    )
                )
                if expected_upd:
                    cols_sql = sql.SQL(", ").join(sql.Identifier(c) for c in sorted(expected_upd))
                    # Re-granting declared columns after revoking table-level UPDATE belongs to
                    # the contract pass so table-level revocation does not leave columns empty.
                    revoke_stmts.append(
                        _render_stmt(
                            conn,
                            sql.SQL("GRANT UPDATE ({}) ON TABLE {} TO {}").format(
                                cols_sql, rel_ident, role_id
                            ),
                        )
                    )
            else:
                missing_upd = sorted(expected_upd - c_upd)
                excess_upd = sorted(c_upd - expected_upd)
                if missing_upd:
                    cols_sql = sql.SQL(", ").join(sql.Identifier(c) for c in missing_upd)
                    apply_stmts.append(
                        _render_stmt(
                            conn,
                            sql.SQL("GRANT UPDATE ({}) ON TABLE {} TO {}").format(
                                cols_sql, rel_ident, role_id
                            ),
                        )
                    )
                if excess_upd:
                    cols_sql = sql.SQL(", ").join(sql.Identifier(c) for c in excess_upd)
                    revoke_stmts.append(
                        _render_stmt(
                            conn,
                            sql.SQL("REVOKE UPDATE ({}) ON TABLE {} FROM {}").format(
                                cols_sql, rel_ident, role_id
                            ),
                        )
                    )

            if table_spec.delete and not t_del:
                apply_stmts.append(
                    _render_stmt(
                        conn,
                        sql.SQL("GRANT DELETE ON TABLE {} TO {}").format(rel_ident, role_id),
                    )
                )
            elif not table_spec.delete and t_del:
                revoke_stmts.append(
                    _render_stmt(
                        conn,
                        sql.SQL("REVOKE DELETE ON TABLE {} FROM {}").format(rel_ident, role_id),
                    )
                )

        # Function EXECUTE grants for sn_job_writer realtime TTS redaction ports.
        if role == "sn_job_writer":
            proc_rows = conn.execute(
                "SELECT p.oid, p.proname, pg_catalog.pg_get_function_identity_arguments(p.oid) "
                "FROM pg_catalog.pg_proc p "
                "WHERE p.pronamespace = %s AND p.proname = ANY(%s) "
                "ORDER BY p.proname",
                (schema_oid, [name for name, _args in _REALTIME_TTS_DELETION_PROCS]),
            ).fetchall()
            expected_procs = dict(_REALTIME_TTS_DELETION_PROCS)
            matched_oids = [
                int(oid)
                for oid, proname, ident_args in proc_rows
                if expected_procs.get(str(proname)) == str(ident_args)
            ]
            if len(matched_oids) == len(_REALTIME_TTS_DELETION_PROCS):
                missing_exec = any(
                    not bool(
                        conn.execute(
                            "SELECT pg_catalog.has_function_privilege(%s, %s, 'EXECUTE')",
                            (role, proc_oid),
                        ).fetchone()[0]  # type: ignore[index]
                    )
                    for proc_oid in matched_oids
                )
                if missing_exec:
                    apply_stmts.extend(realtime_tts_deletion_grants(schema, role))

    # Reconcile carrier memberships against manifest.carrier_memberships.
    existing_all = _existing_roles(
        conn,
        sorted(
            {
                *target_carriers,
                *(m for c in target_carriers for m in manifest.carrier_memberships[c]),
            }
        ),
    )
    for carrier in target_carriers:
        if carrier not in existing_all:
            continue
        desired_members = {m for m in manifest.carrier_memberships[carrier] if m in existing_all}
        actual_member_rows = conn.execute(
            "SELECT granted.rolname "
            "FROM pg_catalog.pg_auth_members m "
            "JOIN pg_catalog.pg_roles holder ON holder.oid = m.member "
            "JOIN pg_catalog.pg_roles granted ON granted.oid = m.roleid "
            "WHERE holder.rolname = %s ORDER BY granted.rolname",
            (carrier,),
        ).fetchall()
        actual_members = {str(r[0]) for r in actual_member_rows}
        for missing_member in sorted(desired_members - actual_members):
            apply_stmts.append(
                _render_stmt(
                    conn,
                    sql.SQL("GRANT {} TO {}").format(
                        sql.Identifier(missing_member), sql.Identifier(carrier)
                    ),
                )
            )
        for excess_member in sorted(actual_members - desired_members):
            revoke_stmts.append(
                _render_stmt(
                    conn,
                    sql.SQL("REVOKE {} FROM {}").format(
                        sql.Identifier(excess_member), sql.Identifier(carrier)
                    ),
                )
            )

    return apply_stmts, revoke_stmts


def _plan_column_or_table_privilege(
    conn: psycopg.Connection[Any],
    *,
    privilege: str,
    expected: tuple[str, ...],
    table_held: bool,
    actual_cols: set[str],
    all_cols: tuple[str, ...],
    rel_ident: sql.Identifier,
    role_id: sql.Identifier,
    apply_stmts: list[str],
    revoke_stmts: list[str],
) -> None:
    kw = sql.SQL(privilege)
    if expected == ("*",):
        if not table_held:
            apply_stmts.append(
                _render_stmt(
                    conn,
                    sql.SQL("GRANT {} ON TABLE {} TO {}").format(kw, rel_ident, role_id),
                )
            )
        return

    expected_set = set(expected)
    unknown_cols = sorted(expected_set - set(all_cols))
    if unknown_cols:
        raise RuntimeError(
            f"Declared {privilege} column(s) {unknown_cols} missing on {rel_ident.as_string(conn)}"
        )

    if table_held:
        revoke_stmts.append(
            _render_stmt(
                conn,
                sql.SQL("REVOKE {} ON TABLE {} FROM {}").format(kw, rel_ident, role_id),
            )
        )
        if expected_set:
            cols_sql = sql.SQL(", ").join(sql.Identifier(c) for c in sorted(expected_set))
            revoke_stmts.append(
                _render_stmt(
                    conn,
                    sql.SQL("GRANT {} ({}) ON TABLE {} TO {}").format(
                        kw, cols_sql, rel_ident, role_id
                    ),
                )
            )
        return

    missing = sorted(expected_set - actual_cols)
    excess = sorted(actual_cols - expected_set)
    if missing:
        cols_sql = sql.SQL(", ").join(sql.Identifier(c) for c in missing)
        apply_stmts.append(
            _render_stmt(
                conn,
                sql.SQL("GRANT {} ({}) ON TABLE {} TO {}").format(kw, cols_sql, rel_ident, role_id),
            )
        )
    if excess:
        cols_sql = sql.SQL(", ").join(sql.Identifier(c) for c in excess)
        revoke_stmts.append(
            _render_stmt(
                conn,
                sql.SQL("REVOKE {} ({}) ON TABLE {} FROM {}").format(
                    kw, cols_sql, rel_ident, role_id
                ),
            )
        )


def reconcile_roles(
    admin_dsn: str,
    *,
    schema: str = "speech",
    phase: ReconcilePhase = "expand",
    grants_only: bool = False,
    check_only: bool = False,
    roles: Sequence[str] | None = None,
    carriers: Sequence[str] | None = None,
    role_passwords: Mapping[str, str | None] | None = None,
    include_workbench_logins: bool = False,
    manifest: RoleGrantsManifest | None = None,
) -> ReconcileReport:
    """Execute one transactional Expand/Contract role reconciliation pass."""
    checked_schema = checked_sql_name(schema)
    loaded = manifest or load_role_grants_manifest()

    target_roles = tuple(sorted(loaded.roles)) if roles is None else tuple(dict.fromkeys(roles))
    unknown_roles = [r for r in target_roles if r not in loaded.roles]
    if unknown_roles:
        raise ValueError(f"Undeclared narrow role(s) not in role_grants.json: {unknown_roles}")

    target_carriers = (
        tuple(sorted(loaded.carrier_memberships))
        if carriers is None
        else tuple(dict.fromkeys(carriers))
    )
    unknown_carriers = [c for c in target_carriers if c not in loaded.carrier_memberships]
    if unknown_carriers:
        raise ValueError(f"Undeclared carrier role(s) not in role_grants.json: {unknown_carriers}")

    extra_logins = _WORKBENCH_LOGIN_ROLES if (include_workbench_logins and not grants_only) else ()
    passwords = dict(role_passwords or {})
    created_roles: list[str] = []

    with psycopg.connect(admin_dsn, autocommit=False) as conn:
        all_required = tuple(dict.fromkeys([*target_roles, *target_carriers, *extra_logins]))
        existing = _existing_roles(conn, all_required)

        if grants_only or check_only:
            # In --grants-only / --check mode, require all explicitly targeted narrow roles,
            # plus any explicitly passed carriers (carriers that exist are always reconciled).
            required_existing = (
                [*target_roles, *target_carriers]
                if carriers is not None
                else [
                    *target_roles,
                    *(c for c in target_carriers if c in existing),
                ]
            )
            missing = [r for r in required_existing if r not in existing]
            if missing:
                conn.rollback()
                raise MissingManagedRolesError(
                    "missing roles: "
                    + ", ".join(missing)
                    + "; provision roles without --grants-only first"
                )
            active_carriers = tuple(c for c in target_carriers if c in existing)
        else:
            _harden_database_public_defaults(conn)
            db_name = str(
                conn.execute("SELECT pg_catalog.current_database()").fetchone()[0]  # type: ignore[index]
            )
            for role_name in all_required:
                pw = passwords.get(role_name)
                if role_name not in existing:
                    if pw:
                        conn.execute(
                            sql.SQL(
                                "CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB "
                                "NOCREATEROLE NOINHERIT PASSWORD {}"
                            ).format(sql.Identifier(role_name), sql.Literal(pw))
                        )
                    elif role_name in target_carriers:
                        # Multiplexed carrier without password cannot accept pool logins,
                        # create NOLOGIN carrier shell if unconfigured so memberships still bind.
                        conn.execute(
                            sql.SQL(
                                "CREATE ROLE {} NOLOGIN NOSUPERUSER NOCREATEDB "
                                "NOCREATEROLE NOINHERIT"
                            ).format(sql.Identifier(role_name))
                        )
                    else:
                        conn.execute(
                            sql.SQL(
                                "CREATE ROLE {} NOLOGIN NOSUPERUSER NOCREATEDB "
                                "NOCREATEROLE NOINHERIT"
                            ).format(sql.Identifier(role_name))
                        )
                    created_roles.append(role_name)
                elif pw:
                    conn.execute(
                        sql.SQL("ALTER ROLE {} LOGIN NOINHERIT PASSWORD {}").format(
                            sql.Identifier(role_name), sql.Literal(pw)
                        )
                    )
                if role_name in target_carriers or pw:
                    conn.execute(
                        sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                            sql.Identifier(db_name), sql.Identifier(role_name)
                        )
                    )
            active_carriers = target_carriers

        # Preflight 1 (#1230 AC #2): Zero object ownership across all restricted roles & carriers.
        check_roles_own_no_objects(
            conn,
            [*target_roles, *active_carriers, *extra_logins],
        )

        # Preflight 2 (WS-3 §2.2): High-sensitivity mux isolation & zero-TEMP verification.
        _check_role_graph_safety(
            conn,
            schema=checked_schema,
            manifest=loaded,
            target_roles=target_roles,
            target_carriers=active_carriers,
        )

        apply_stmts, revoke_stmts = _compute_role_privilege_plan(
            conn,
            schema=checked_schema,
            manifest=loaded,
            target_roles=target_roles,
            target_carriers=active_carriers,
        )

        if check_only:
            conn.rollback()
            report = ReconcileReport(
                schema=checked_schema,
                phase=phase,
                grants_only=grants_only,
                check_only=True,
                created_roles=(),
                applied_statements=tuple(apply_stmts),
                revoked_statements=tuple(revoke_stmts) if phase == "contract" else (),
                pending_revocations=tuple(revoke_stmts) if phase == "expand" else (),
            )
            if report.has_drift:
                raise RoleDriftError(
                    f"Role privilege drift detected in phase={phase!r}: "
                    f"missing_grants={len(report.applied_statements)}, "
                    f"excess_grants={len(revoke_stmts)}",
                    report=report,
                )
            return report

        for stmt in apply_stmts:
            conn.execute(stmt)

        executed_revokes: list[str] = []
        pending_revokes: list[str] = []
        if phase == "contract":
            for stmt in revoke_stmts:
                conn.execute(stmt)
                executed_revokes.append(stmt)
        else:
            pending_revokes = list(revoke_stmts)

        # Re-verify graph safety before committing the transaction.
        _check_role_graph_safety(
            conn,
            schema=checked_schema,
            manifest=loaded,
            target_roles=target_roles,
            target_carriers=active_carriers,
        )
        conn.commit()

    return ReconcileReport(
        schema=checked_schema,
        phase=phase,
        grants_only=grants_only,
        check_only=False,
        created_roles=tuple(created_roles),
        applied_statements=tuple(apply_stmts),
        revoked_statements=tuple(executed_revokes),
        pending_revocations=tuple(pending_revokes),
    )


def _passwords_from_environ(
    roles: Iterable[str],
    environ: Mapping[str, str] | None = None,
) -> dict[str, str | None]:
    env = os.environ if environ is None else environ
    mapping: dict[str, str | None] = {}
    for role in roles:
        val = env.get(password_env_key(role), "").strip()
        mapping[role] = val or None
    return mapping


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--schema",
        default="speech",
        help="Target PostgreSQL schema (default: speech)",
    )
    parser.add_argument(
        "--phase",
        choices=("expand", "contract"),
        default="expand",
        help="expand: additive GRANTs only; contract: additive GRANTs + drift REVOKEs",
    )
    parser.add_argument(
        "--grants-only",
        action="store_true",
        help="Reconcile carrier memberships and schema/table/column ACLs without CREATE/ALTER ROLE",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Read-only drift check (exit 0 converged, exit 2 drift, exit 1 safety/DB error)",
    )
    parser.add_argument(
        "--roles",
        default="",
        help="Optional comma-separated subset of narrow roles to reconcile (default: all declared)",
    )
    parser.add_argument(
        "--carriers",
        default="",
        help="Optional comma-separated subset of mux carriers (default: all declared)",
    )
    parser.add_argument(
        "--include-workbench-logins",
        action="store_true",
        help="Also bootstrap sn_workbench_runtime and sn_workbench_cleanup login shells",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    role_subset = (
        tuple(part.strip() for part in args.roles.split(",") if part.strip())
        if args.roles.strip()
        else None
    )
    carrier_subset = (
        tuple(part.strip() for part in args.carriers.split(",") if part.strip())
        if args.carriers.strip()
        else None
    )

    try:
        admin_dsn = _resolve_admin_dsn()
        manifest = load_role_grants_manifest()
        passwords: Mapping[str, str | None] | None = None
        if not args.grants_only and not args.check:
            all_names = [
                *(role_subset or tuple(manifest.roles)),
                *(carrier_subset or tuple(manifest.carrier_memberships)),
                *(_WORKBENCH_LOGIN_ROLES if args.include_workbench_logins else ()),
            ]
            passwords = _passwords_from_environ(all_names)
        report = reconcile_roles(
            admin_dsn,
            schema=args.schema,
            phase=args.phase,
            grants_only=args.grants_only,
            check_only=args.check,
            roles=role_subset,
            carriers=carrier_subset,
            role_passwords=passwords,
            include_workbench_logins=args.include_workbench_logins,
            manifest=manifest,
        )
    except RoleDriftError as drift:
        payload = {
            "event": "role_reconcile_drift",
            "schema": drift.report.schema,
            "phase": drift.report.phase,
            "missing_grants": len(drift.report.applied_statements),
            "excess_grants": len(
                drift.report.revoked_statements or drift.report.pending_revocations
            ),
            "missing_statements": list(drift.report.applied_statements),
            "excess_statements": list(
                drift.report.revoked_statements or drift.report.pending_revocations
            ),
        }
        print(json.dumps(payload, sort_keys=True), file=sys.stderr)
        return 2
    except (
        UnsafeRoleGraphError,
        RoleOwnershipViolationError,
        MissingManagedRolesError,
        ValueError,
        RuntimeError,
        psycopg.Error,
    ) as error:
        payload = {
            "event": "role_reconcile_failed",
            "error_type": type(error).__name__,
            "detail": str(error),
        }
        print(json.dumps(payload, sort_keys=True), file=sys.stderr)
        return 1

    if report.pending_revocations:
        print(
            json.dumps(
                {
                    "event": "role_reconcile_pending_revocations",
                    "schema": report.schema,
                    "phase": report.phase,
                    "count": len(report.pending_revocations),
                    "statements": list(report.pending_revocations),
                },
                sort_keys=True,
            )
        )
    print(
        json.dumps(
            {
                "event": "role_reconcile_ok",
                "schema": report.schema,
                "phase": report.phase,
                "grants_only": report.grants_only,
                "check_only": report.check_only,
                "created_roles": list(report.created_roles),
                "applied_count": len(report.applied_statements),
                "revoked_count": len(report.revoked_statements),
                "pending_revocation_count": len(report.pending_revocations),
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

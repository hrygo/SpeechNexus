"""Single-query batch startup privilege preflight and multiplexed API pool hub (WS-1 / S1.2).

Validates the multiplexed carrier and every enabled narrow runtime role in **1**
read-only PostgreSQL catalog query (portable SQL subset compliant, zero DDL/DCL
execution at startup):

1. Carrier role has ``rolinherit == false``, is non-superuser/non-owner, holds no
   ``CREATE`` on the database or target schema, holds ``0`` direct table/column/
   sequence grants in the target schema, and neither ``PUBLIC`` nor the carrier
   holds ``TEMP`` privilege on the active database.
2. Every role reachable from the carrier via ``pg_auth_members`` (full transitive
   ``MEMBER`` closure) belongs to ``ALLOWED_MUX_ROLES`` (never ``FORBIDDEN_MUX_ROLES``
   or ``pg_*`` predefined roles) and holds ``has_database_privilege(..., 'TEMP') == false``,
   no superuser/owner/DDL authority, and no sequence grants.
3. Computes the exact table- and column-level symmetric difference between live
   PostgreSQL privileges and ``role_grants.json`` across all enabled narrow roles,
   emitting deterministic violation descriptions and exact ``REVOKE`` / ``GRANT``
   remediation commands via ``startup_privileges``.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from speechnexus_backend.runtimes.settings import Settings

from speechnexus_backend.runtimes.startup_privileges import (
    format_alter_role_noinherit_sql,
    format_column_privilege_sql,
    format_grant_membership_sql,
    format_privilege_violation_report,
    format_relation_privilege_sql,
    format_revoke_database_temp_sql,
    format_revoke_membership_sql,
    format_schema_privilege_sql,
)
from speechnexus_backend.speech.infrastructure.postgres_pool import (
    RoleScopedSpeechPool,
    SpeechConnection,
    SpeechPool,
    role_mux_speech_pool,
    speech_pool,
)
from speechnexus_portable_sql import PsycopgRoleScopedPool
from speechnexus_portable_sql.contract import ListMarker
from speechnexus_portable_sql.subset import validate as validate_portable_subset
from speechnexus_portable_sql.vendor import ConnectionPool

_LOG = logging.getLogger(__name__)

ROLE_GRANTS_SCHEMA_VERSION = 1
_EXPECTED_TOP_KEYS = frozenset(
    {"schema_version", "carrier_memberships", "roles", "owner_only_columns"}
)
_EXPECTED_TABLE_KEYS = frozenset({"SELECT", "INSERT", "UPDATE", "DELETE"})
_SQL_IDENT_RE = re.compile(r"\A[a-z][a-z0-9_]{0,62}\Z")
_SCHEMA_IDENT_RE = re.compile(r"\A[a-z][a-z0-9_]{2,62}\Z")

FORBIDDEN_MUX_ROLES: frozenset[str] = frozenset(
    {
        "sn_quarantine_release",
        "sn_managed_runtime_budget",
        "sn_operator_attestation",
        "sn_builtin_source_approver",
    }
)

API_READ_MUX_ROLES: frozenset[str] = frozenset(
    {
        "sn_admin_observability_reader",
        "sn_artifact_reader",
        "sn_audit_reader",
        "sn_binding_admin_reader",
        "sn_binding_list_reader",
        "sn_cancellation_debt_reader",
        "sn_catalog_reader",
        "sn_model_instance_reader",
        "sn_pronunciation_reader",
        "sn_resource_pool_reader",
    }
)

API_WRITE_MUX_ROLES: frozenset[str] = frozenset(
    {
        "sn_api",
        "sn_binding_defaults_writer",
        "sn_binding_lifecycle",
        "sn_binding_writer",
        "sn_job_admission",
        "sn_job_writer",
        "sn_profile_writer",
        "sn_pronunciation_publisher",
        "sn_pronunciation_writer",
        "sn_realtime_session",
        "sn_speech_settlement",
        "sn_telemetry_writer",
        "sn_voice_publisher",
        "sn_workspace_writer",
    }
)

# Single read-only catalog query (7 UNION ALL branches, 0 CTEs, 0 vendor casts).
BATCH_PRIVILEGE_PREFLIGHT_SQL = (
    "SELECT 'carrier' AS kind, "
    "r.rolname AS role_name, "
    "d.datname AS object_name, "
    "COALESCE(n.nspname, '') AS column_name, "
    "CASE WHEN r.rolinherit THEN 1 ELSE 0 END AS flag1, "
    "CASE WHEN r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication "
    "OR r.rolbypassrls OR pg_catalog.pg_has_role(r.oid, d.datdba, 'MEMBER') "
    "OR pg_catalog.has_database_privilege(r.oid, d.oid, 'CREATE') "
    "OR (n.oid IS NOT NULL AND pg_catalog.pg_has_role(r.oid, n.nspowner, 'MEMBER')) "
    "OR (n.oid IS NOT NULL AND EXISTS ("
    "SELECT 1 FROM pg_catalog.pg_class oc WHERE oc.relnamespace = n.oid "
    "AND pg_catalog.pg_has_role(r.oid, oc.relowner, 'MEMBER'))) "
    "THEN 1 ELSE 0 END AS flag2, "
    "CASE WHEN pg_catalog.has_database_privilege(r.oid, d.oid, 'TEMP') THEN 1 ELSE 0 END AS flag3, "
    "CASE WHEN pg_catalog.has_database_privilege(0, d.oid, 'TEMP') THEN 1 ELSE 0 END AS flag4, "
    "CASE WHEN n.oid IS NOT NULL AND pg_catalog.has_schema_privilege(r.oid, n.oid, 'CREATE') "
    "THEN 1 ELSE 0 END AS flag5, "
    "CASE WHEN SESSION_USER <> CURRENT_USER THEN 1 ELSE 0 END AS flag6 "
    "FROM pg_catalog.pg_roles r "
    "CROSS JOIN pg_catalog.pg_database d "
    "LEFT JOIN pg_catalog.pg_namespace n ON n.nspname = ? "
    "WHERE r.rolname = SESSION_USER AND d.datname = CURRENT_DATABASE() "
    "UNION ALL "
    "SELECT 'carrier_rel' AS kind, "
    "SESSION_USER AS role_name, "
    "c.relname AS object_name, "
    "CASE WHEN c.relkind = 'S' THEN 'SEQUENCE' ELSE 'TABLE' END AS column_name, "
    "CASE WHEN c.relkind = 'S' THEN ("
    "CASE WHEN pg_catalog.has_sequence_privilege(SESSION_USER, c.oid, 'USAGE,SELECT,UPDATE') "
    "THEN 1 ELSE 0 END) ELSE ("
    "CASE WHEN pg_catalog.has_table_privilege("
    "SESSION_USER, c.oid, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') "
    "OR pg_catalog.has_any_column_privilege("
    "SESSION_USER, c.oid, 'SELECT,INSERT,UPDATE,REFERENCES') THEN 1 ELSE 0 END) END AS flag1, "
    "CASE WHEN c.relkind = 'S' THEN ("
    "CASE WHEN pg_catalog.has_sequence_privilege(0, c.oid, 'USAGE,SELECT,UPDATE') "
    "THEN 1 ELSE 0 END) ELSE ("
    "CASE WHEN pg_catalog.has_table_privilege("
    "0, c.oid, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') "
    "OR pg_catalog.has_any_column_privilege("
    "0, c.oid, 'SELECT,INSERT,UPDATE,REFERENCES') THEN 1 ELSE 0 END) END AS flag2, "
    "0 AS flag3, 0 AS flag4, 0 AS flag5, 0 AS flag6 "
    "FROM pg_catalog.pg_class c "
    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = ? AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S') "
    "AND (CASE WHEN c.relkind = 'S' THEN ("
    "CASE WHEN pg_catalog.has_sequence_privilege("
    "SESSION_USER, c.oid, 'USAGE,SELECT,UPDATE') THEN 1 ELSE 0 END) ELSE ("
    "CASE WHEN pg_catalog.has_table_privilege("
    "SESSION_USER, c.oid, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') "
    "OR pg_catalog.has_any_column_privilege("
    "SESSION_USER, c.oid, 'SELECT,INSERT,UPDATE,REFERENCES') THEN 1 ELSE 0 END) END) = 1 "
    "UNION ALL "
    "SELECT 'member' AS kind, "
    "r.rolname AS role_name, "
    "d.datname AS object_name, "
    "CASE WHEN pg_catalog.pg_has_role(SESSION_USER, r.oid, 'MEMBER') "
    "THEN 'member' ELSE 'ungranted' END AS column_name, "
    "CASE WHEN pg_catalog.has_database_privilege(r.oid, d.oid, 'TEMP') THEN 1 ELSE 0 END AS flag1, "
    "CASE WHEN r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication "
    "OR r.rolbypassrls OR pg_catalog.pg_has_role(r.oid, d.datdba, 'MEMBER') "
    "OR pg_catalog.has_database_privilege(r.oid, d.oid, 'CREATE') "
    "OR (n.oid IS NOT NULL AND pg_catalog.pg_has_role(r.oid, n.nspowner, 'MEMBER')) "
    "OR (n.oid IS NOT NULL AND EXISTS ("
    "SELECT 1 FROM pg_catalog.pg_class oc WHERE oc.relnamespace = n.oid "
    "AND pg_catalog.pg_has_role(r.oid, oc.relowner, 'MEMBER'))) "
    "THEN 1 ELSE 0 END AS flag2, "
    "CASE WHEN n.oid IS NOT NULL AND pg_catalog.has_schema_privilege(r.oid, n.oid, 'USAGE') "
    "THEN 1 ELSE 0 END AS flag3, "
    "CASE WHEN n.oid IS NOT NULL AND pg_catalog.has_schema_privilege(r.oid, n.oid, 'CREATE') "
    "THEN 1 ELSE 0 END AS flag4, "
    "CASE WHEN n.oid IS NOT NULL AND EXISTS ("
    "SELECT 1 FROM pg_catalog.pg_class sc WHERE sc.relnamespace = n.oid AND sc.relkind = 'S' "
    "AND (CASE WHEN sc.relkind = 'S' THEN ("
    "CASE WHEN pg_catalog.has_sequence_privilege(r.oid, sc.oid, 'USAGE,SELECT,UPDATE') "
    "THEN 1 ELSE 0 END) ELSE 0 END) = 1) "
    "THEN 1 ELSE 0 END AS flag5, "
    "0 AS flag6 "
    "FROM pg_catalog.pg_roles r "
    "CROSS JOIN pg_catalog.pg_database d "
    "LEFT JOIN pg_catalog.pg_namespace n ON n.nspname = ? "
    "WHERE d.datname = CURRENT_DATABASE() AND r.rolname <> SESSION_USER "
    "AND (pg_catalog.pg_has_role(SESSION_USER, r.oid, 'MEMBER') OR r.rolname IN (?)) "
    "UNION ALL "
    "SELECT 'edge' AS kind, "
    "holder.rolname AS role_name, "
    "granted.rolname AS object_name, "
    "'' AS column_name, "
    "0 AS flag1, 0 AS flag2, 0 AS flag3, 0 AS flag4, 0 AS flag5, 0 AS flag6 "
    "FROM pg_catalog.pg_auth_members m "
    "JOIN pg_catalog.pg_roles holder ON holder.oid = m.member "
    "JOIN pg_catalog.pg_roles granted ON granted.oid = m.roleid "
    "WHERE pg_catalog.pg_has_role(SESSION_USER, holder.oid, 'MEMBER') "
    "UNION ALL "
    "SELECT 'schema_col' AS kind, "
    "'' AS role_name, "
    "c.relname AS object_name, "
    "a.attname AS column_name, "
    "0 AS flag1, 0 AS flag2, 0 AS flag3, 0 AS flag4, 0 AS flag5, 0 AS flag6 "
    "FROM pg_catalog.pg_class c "
    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped "
    "WHERE n.nspname = ? AND c.relkind IN ('r', 'p', 'v', 'm', 'f') "
    "UNION ALL "
    "SELECT 'rel_priv' AS kind, "
    "r.rolname AS role_name, "
    "c.relname AS object_name, "
    "'' AS column_name, "
    "CASE WHEN pg_catalog.has_table_privilege(r.oid, c.oid, 'SELECT') THEN 1 ELSE 0 END AS flag1, "
    "CASE WHEN pg_catalog.has_table_privilege(r.oid, c.oid, 'INSERT') THEN 1 ELSE 0 END AS flag2, "
    "CASE WHEN pg_catalog.has_table_privilege(r.oid, c.oid, 'UPDATE') THEN 1 ELSE 0 END AS flag3, "
    "CASE WHEN pg_catalog.has_table_privilege(r.oid, c.oid, 'DELETE') THEN 1 ELSE 0 END AS flag4, "
    "CASE WHEN pg_catalog.has_table_privilege(r.oid, c.oid, 'TRUNCATE,REFERENCES,TRIGGER') "
    "THEN 1 ELSE 0 END AS flag5, "
    "CASE WHEN pg_catalog.has_any_column_privilege(r.oid, c.oid, 'REFERENCES') "
    "THEN 1 ELSE 0 END AS flag6 "
    "FROM pg_catalog.pg_roles r "
    "CROSS JOIN pg_catalog.pg_class c "
    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "WHERE r.rolname IN (?) AND n.nspname = ? AND c.relkind IN ('r', 'p', 'v', 'm', 'f') "
    "AND ("
    "pg_catalog.has_table_privilege("
    "r.oid, c.oid, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') "
    "OR pg_catalog.has_any_column_privilege("
    "r.oid, c.oid, 'SELECT,INSERT,UPDATE,REFERENCES')) "
    "UNION ALL "
    "SELECT 'col_priv' AS kind, "
    "r.rolname AS role_name, "
    "c.relname AS object_name, "
    "a.attname AS column_name, "
    "CASE WHEN pg_catalog.has_column_privilege(r.oid, c.oid, a.attnum, 'SELECT') "
    "THEN 1 ELSE 0 END AS flag1, "
    "CASE WHEN pg_catalog.has_column_privilege(r.oid, c.oid, a.attnum, 'INSERT') "
    "THEN 1 ELSE 0 END AS flag2, "
    "CASE WHEN pg_catalog.has_column_privilege(r.oid, c.oid, a.attnum, 'UPDATE') "
    "THEN 1 ELSE 0 END AS flag3, "
    "CASE WHEN pg_catalog.has_column_privilege(r.oid, c.oid, a.attnum, 'REFERENCES') "
    "THEN 1 ELSE 0 END AS flag4, "
    "0 AS flag5, "
    "0 AS flag6 "
    "FROM pg_catalog.pg_roles r "
    "CROSS JOIN pg_catalog.pg_class c "
    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped "
    "WHERE r.rolname IN (?) AND n.nspname = ? AND c.relkind IN ('r', 'p', 'v', 'm', 'f') "
    "AND pg_catalog.has_column_privilege("
    "r.oid, c.oid, a.attnum, 'SELECT,INSERT,UPDATE,REFERENCES')"
)

validate_portable_subset(BATCH_PRIVILEGE_PREFLIGHT_SQL)


class BatchPrivilegeError(ValueError):
    """Startup refusal carrying structured violation descriptions and remediation SQL."""

    def __init__(
        self,
        subject: str,
        violations: Iterable[str],
        remediations: Iterable[str],
    ) -> None:
        self.violations = tuple(violations)
        self.remediations = tuple(dict.fromkeys(remediations))
        super().__init__(
            format_privilege_violation_report(subject, self.violations, self.remediations)
        )


@dataclass(frozen=True, slots=True)
class TableGrantSpec:
    """Declared privilege surface for one narrow role on one table/view."""

    select: tuple[str, ...]
    insert: tuple[str, ...]
    update: tuple[str, ...]
    delete: bool


@dataclass(frozen=True, slots=True)
class RoleGrantsManifest:
    """Validated in-memory representation of ``role_grants.json``."""

    schema_version: int
    carrier_memberships: Mapping[str, frozenset[str]]
    roles: Mapping[str, Mapping[str, TableGrantSpec]]
    owner_only_columns: Mapping[str, frozenset[str]]


def _require_ident(value: object, *, context: str) -> str:
    if not isinstance(value, str) or not _SQL_IDENT_RE.match(value):
        raise ValueError(f"Invalid SQL identifier in {context}: {value!r}")
    return value


def _require_qualified_table(value: object, *, context: str) -> tuple[str, str]:
    if not isinstance(value, str) or value.count(".") != 1:
        raise ValueError(f"Expected '<schema>.<table>' key in {context}: {value!r}")
    schema_part, table_part = value.split(".", 1)
    return (
        _require_ident(schema_part, context=context),
        _require_ident(table_part, context=context),
    )


def _validate_column_grant_list(
    raw: object,
    *,
    allow_wildcard: bool,
    context: str,
) -> tuple[str, ...]:
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise ValueError(f"Expected string list in {context}")
    if "*" in raw:
        if not allow_wildcard:
            raise ValueError(f"Wildcard '*' is forbidden in {context}; enumerate explicit columns")
        if raw != ["*"]:
            raise ValueError(f"Wildcard '*' cannot be combined with column names in {context}")
        return ("*",)
    seen: set[str] = set()
    cleaned: list[str] = []
    for col in raw:
        _require_ident(col, context=context)
        if col in seen:
            raise ValueError(f"Duplicate column {col!r} in {context}")
        seen.add(col)
        cleaned.append(col)
    return tuple(sorted(cleaned))


def load_role_grants_manifest(
    source: Path | Mapping[str, Any] | None = None,
) -> RoleGrantsManifest:
    """Load and validate ``role_grants.json`` top-level 4-key contract."""
    if source is None:
        raw_text = (
            files("speechnexus_backend.speech.infrastructure")
            .joinpath("role_grants.json")
            .read_text(encoding="utf-8")
        )
        payload = json.loads(raw_text)
    elif isinstance(source, Path):
        payload = json.loads(source.read_text(encoding="utf-8"))
    elif isinstance(source, Mapping):
        payload = dict(source)
    else:
        raise TypeError(f"Unsupported role_grants source: {type(source).__name__}")

    if not isinstance(payload, dict) or set(payload) != _EXPECTED_TOP_KEYS:
        actual = sorted(payload) if isinstance(payload, dict) else type(payload).__name__
        raise ValueError(
            f"role_grants.json must contain exact top-level keys {sorted(_EXPECTED_TOP_KEYS)}; "
            f"got {actual}"
        )

    version = payload["schema_version"]
    if isinstance(version, bool) or version != ROLE_GRANTS_SCHEMA_VERSION:
        raise ValueError(
            f"Unsupported role_grants.json schema_version: {version!r} "
            f"(expected {ROLE_GRANTS_SCHEMA_VERSION})"
        )

    raw_roles = payload["roles"]
    if not isinstance(raw_roles, dict) or not raw_roles:
        raise ValueError("role_grants.json 'roles' must be a non-empty object")

    parsed_roles: dict[str, dict[str, TableGrantSpec]] = {}
    for role_name, raw_tables in raw_roles.items():
        _require_ident(role_name, context="roles")
        if role_name.startswith("pg_"):
            raise ValueError(f"Predefined PostgreSQL role forbidden in roles: {role_name!r}")
        if not isinstance(raw_tables, dict):
            raise ValueError(f"roles[{role_name!r}] must map 'schema.table' to grant specs")
        table_specs: dict[str, TableGrantSpec] = {}
        for qualified, spec in raw_tables.items():
            _require_qualified_table(qualified, context=f"roles[{role_name!r}]")
            if not isinstance(spec, dict) or set(spec) != _EXPECTED_TABLE_KEYS:
                raise ValueError(
                    f"roles[{role_name!r}][{qualified!r}] must have exact keys "
                    f"{sorted(_EXPECTED_TABLE_KEYS)}"
                )
            delete_flag = spec["DELETE"]
            if not isinstance(delete_flag, bool):
                raise ValueError(f"roles[{role_name!r}][{qualified!r}]['DELETE'] must be a boolean")
            table_specs[qualified] = TableGrantSpec(
                select=_validate_column_grant_list(
                    spec["SELECT"],
                    allow_wildcard=True,
                    context=f"roles[{role_name!r}][{qualified!r}]['SELECT']",
                ),
                insert=_validate_column_grant_list(
                    spec["INSERT"],
                    allow_wildcard=True,
                    context=f"roles[{role_name!r}][{qualified!r}]['INSERT']",
                ),
                update=_validate_column_grant_list(
                    spec["UPDATE"],
                    allow_wildcard=False,
                    context=f"roles[{role_name!r}][{qualified!r}]['UPDATE']",
                ),
                delete=delete_flag,
            )
        parsed_roles[role_name] = table_specs

    raw_carriers = payload["carrier_memberships"]
    if not isinstance(raw_carriers, dict) or not raw_carriers:
        raise ValueError("role_grants.json 'carrier_memberships' must be a non-empty object")
    parsed_carriers: dict[str, frozenset[str]] = {}
    for carrier, members in raw_carriers.items():
        _require_ident(carrier, context="carrier_memberships")
        if carrier in parsed_roles:
            raise ValueError(f"Carrier {carrier!r} must not hold narrow role grants in 'roles'")
        if not isinstance(members, list) or not members:
            raise ValueError(f"carrier_memberships[{carrier!r}] must be a non-empty list")
        member_set: set[str] = set()
        for member in members:
            _require_ident(member, context=f"carrier_memberships[{carrier!r}]")
            if member in FORBIDDEN_MUX_ROLES or member.startswith("pg_"):
                raise ValueError(
                    f"High-sensitivity or predefined role {member!r} is forbidden in "
                    f"carrier_memberships[{carrier!r}]"
                )
            if member not in parsed_roles:
                raise ValueError(
                    f"carrier_memberships[{carrier!r}] references undeclared role {member!r}"
                )
            if member in member_set:
                raise ValueError(f"Duplicate role {member!r} in carrier_memberships[{carrier!r}]")
            member_set.add(member)
        parsed_carriers[carrier] = frozenset(member_set)

    raw_owner_only = payload["owner_only_columns"]
    if not isinstance(raw_owner_only, dict):
        raise ValueError("role_grants.json 'owner_only_columns' must be an object")
    parsed_owner_only: dict[str, frozenset[str]] = {}
    for qualified, cols in raw_owner_only.items():
        _require_qualified_table(qualified, context="owner_only_columns")
        validated_cols = _validate_column_grant_list(
            cols,
            allow_wildcard=False,
            context=f"owner_only_columns[{qualified!r}]",
        )
        parsed_owner_only[qualified] = frozenset(validated_cols)

    return RoleGrantsManifest(
        schema_version=version,
        carrier_memberships=parsed_carriers,
        roles=parsed_roles,
        owner_only_columns=parsed_owner_only,
    )


def _row_tuple(row: Any) -> tuple[str, str, str, str, int, int, int, int, int, int]:
    if isinstance(row, Mapping):
        return (
            str(row["kind"]),
            str(row["role_name"]),
            str(row["object_name"]),
            str(row["column_name"]),
            int(row["flag1"]),
            int(row["flag2"]),
            int(row["flag3"]),
            int(row["flag4"]),
            int(row["flag5"]),
            int(row["flag6"]),
        )
    return (
        str(row[0]),
        str(row[1]),
        str(row[2]),
        str(row[3]),
        int(row[4]),
        int(row[5]),
        int(row[6]),
        int(row[7]),
        int(row[8]),
        int(row[9]),
    )


class BatchPrivilegeVerifier:
    """Execute 1-query PostgreSQL catalog audit for a multiplexed process carrier."""

    def __init__(
        self,
        *,
        manifest: RoleGrantsManifest | None = None,
        carrier_group: str = "sn_api_mux",
        schema: str = "speech",
        subject: str = "Multiplexed runtime carrier",
    ) -> None:
        if not _SCHEMA_IDENT_RE.match(schema):
            raise ValueError(f"Invalid database schema identifier: {schema!r}")
        self._manifest = manifest or load_role_grants_manifest()
        if carrier_group not in self._manifest.carrier_memberships:
            raise ValueError(f"Unknown carrier_group {carrier_group!r} in role_grants.json")
        self._carrier_group = carrier_group
        self._schema = schema
        self._subject = subject
        self._allowed_mux_roles = self._manifest.carrier_memberships[carrier_group]

    @property
    def allowed_mux_roles(self) -> frozenset[str]:
        return self._allowed_mux_roles

    @property
    def manifest(self) -> RoleGrantsManifest:
        return self._manifest

    def _expected_tables_for_role(self, role: str) -> dict[str, TableGrantSpec]:
        raw = self._manifest.roles[role]
        mapped: dict[str, TableGrantSpec] = {}
        for qualified, spec in raw.items():
            _decl_schema, table_name = qualified.split(".", 1)
            mapped[table_name] = spec
        return mapped

    def verify(self, connection: Any, *, enabled_roles: Iterable[str]) -> None:
        """Run the single read-only batch catalog SQL and refuse on any drift or hazard."""
        enabled = tuple(sorted(dict.fromkeys(enabled_roles)))
        if not enabled:
            raise ValueError("BatchPrivilegeVerifier requires at least one enabled narrow role")
        for role in enabled:
            if role in FORBIDDEN_MUX_ROLES or role not in self._allowed_mux_roles:
                raise ValueError(
                    f"Role {role!r} is not permitted in ALLOWED_MUX_ROLES for "
                    f"{self._carrier_group!r}"
                )

        role_marker = ListMarker(enabled)
        params: tuple[object, ...] = (
            self._schema,
            self._schema,
            self._schema,
            role_marker,
            self._schema,
            role_marker,
            self._schema,
            role_marker,
            self._schema,
        )
        rows = connection.execute(BATCH_PRIVILEGE_PREFLIGHT_SQL, params).fetchall()

        violations: list[str] = []
        remediations: list[str] = []

        carrier_row: tuple[str, str, str, int, int, int, int, int, int] | None = None
        carrier_rels: list[tuple[str, str, int, int]] = []
        members: dict[str, tuple[str, str, int, int, int, int, int]] = {}
        edges: list[tuple[str, str]] = []
        schema_columns: dict[str, set[str]] = {}
        rel_privs: dict[tuple[str, str], tuple[int, int, int, int, int, int]] = {}
        col_privs: dict[tuple[str, str], dict[str, set[str]]] = {}

        for raw_row in rows:
            kind, rname, obj, col, f1, f2, f3, f4, f5, f6 = _row_tuple(raw_row)
            if kind == "carrier":
                carrier_row = (rname, obj, col, f1, f2, f3, f4, f5, f6)
            elif kind == "carrier_rel":
                carrier_rels.append((obj, col, f1, f2))
            elif kind == "member":
                members[rname] = (obj, col, f1, f2, f3, f4, f5)
            elif kind == "edge":
                edges.append((rname, obj))
            elif kind == "schema_col":
                schema_columns.setdefault(obj, set()).add(col)
            elif kind == "rel_priv":
                rel_privs[(rname, obj)] = (f1, f2, f3, f4, f5, f6)
            elif kind == "col_priv":
                bucket = col_privs.setdefault(
                    (rname, obj),
                    {"SELECT": set(), "INSERT": set(), "UPDATE": set(), "REFERENCES": set()},
                )
                if f1:
                    bucket["SELECT"].add(col)
                if f2:
                    bucket["INSERT"].add(col)
                if f3:
                    bucket["UPDATE"].add(col)
                if f4:
                    bucket["REFERENCES"].add(col)

        if carrier_row is None:
            raise BatchPrivilegeError(
                self._subject,
                ("Carrier database identity could not be resolved from pg_catalog",),
                (),
            )

        (
            carrier_name,
            db_name,
            resolved_schema,
            rolinherit,
            carrier_owner_or_super,
            carrier_temp,
            public_temp,
            carrier_schema_create,
            session_ne_current,
        ) = carrier_row

        if session_ne_current:
            violations.append(
                f"Carrier {carrier_name} entered preflight with active role switch "
                "(SESSION_USER <> CURRENT_USER)"
            )
        if rolinherit:
            violations.append(
                f"Carrier {carrier_name} has rolinherit=true; carrier logins must be NOINHERIT"
            )
            remediations.append(format_alter_role_noinherit_sql(carrier_name))
        if carrier_owner_or_super:
            violations.append(
                f"Carrier {carrier_name} holds superuser, database/schema/table owner, "
                "CREATEROLE/CREATEDB, or database CREATE authority"
            )
        if not resolved_schema:
            violations.append(f"Target schema {self._schema} does not exist; run migrations first")
        if carrier_schema_create:
            violations.append(
                f"Carrier {carrier_name} must not hold CREATE on schema {self._schema}"
            )
            remediations.append(
                format_schema_privilege_sql("REVOKE", "CREATE", self._schema, carrier_name)
            )
        if public_temp:
            violations.append(f"PUBLIC must not hold TEMP privilege on database {db_name}")
            remediations.append(format_revoke_database_temp_sql(db_name, "PUBLIC"))
        if carrier_temp:
            violations.append(
                f"Carrier {carrier_name} must not hold TEMP privilege on database {db_name}"
            )
            if not public_temp:
                remediations.append(format_revoke_database_temp_sql(db_name, carrier_name))

        for relname, rel_kind, carrier_held, public_held in sorted(carrier_rels):
            if public_held:
                violations.append(
                    f"PUBLIC holds direct privileges on {self._schema}.{relname} ({rel_kind})"
                )
                remediations.append(
                    format_relation_privilege_sql(
                        "REVOKE",
                        "ALL PRIVILEGES",
                        self._schema,
                        relname,
                        "PUBLIC",
                        object_kind=rel_kind,
                    )
                )
            if carrier_held:
                violations.append(
                    f"Carrier {carrier_name} holds direct privileges on "
                    f"{self._schema}.{relname} ({rel_kind}); carrier direct grant count must be 0"
                )
                remediations.append(
                    format_relation_privilege_sql(
                        "REVOKE",
                        "ALL PRIVILEGES",
                        self._schema,
                        relname,
                        carrier_name,
                        object_kind=rel_kind,
                    )
                )

        parents_by_granted: dict[str, list[str]] = {}
        for holder, granted in sorted(edges):
            parents_by_granted.setdefault(granted, []).append(holder)

        # 2. Validate full reachable pg_auth_members graph <= ALLOWED_MUX_ROLES and TEMP == false.
        reachable_members = {rname for rname, meta in members.items() if meta[1] == "member"}
        for rname in sorted(reachable_members):
            _db, _membership_state, r_temp, r_owner_or_super, _r_usage, r_create, r_seq = members[
                rname
            ]
            if (
                rname in FORBIDDEN_MUX_ROLES
                or rname.startswith("pg_")
                or (rname not in self._allowed_mux_roles)
            ):
                reason = (
                    "high-sensitivity isolated role"
                    if rname in FORBIDDEN_MUX_ROLES
                    else (
                        "predefined PostgreSQL role"
                        if rname.startswith("pg_")
                        else f"outside ALLOWED_MUX_ROLES for {self._carrier_group}"
                    )
                )
                violations.append(
                    f"Carrier {carrier_name} reaches forbidden role {rname} ({reason})"
                )
                holders = parents_by_granted.get(rname) or [carrier_name]
                for holder in holders:
                    remediations.append(format_revoke_membership_sql(rname, holder))
            if r_temp:
                violations.append(
                    f"Reachable narrow role {rname} must not hold TEMP privilege on "
                    f"database {db_name}"
                )
                remediations.append(format_revoke_database_temp_sql(db_name, rname))
            if r_owner_or_super:
                violations.append(
                    f"Reachable role {rname} holds superuser, owner, or database CREATE authority"
                )
            if r_create:
                violations.append(
                    f"Reachable role {rname} must not hold CREATE on schema {self._schema}"
                )
                remediations.append(
                    format_schema_privilege_sql("REVOKE", "CREATE", self._schema, rname)
                )
            if r_seq:
                violations.append(
                    f"Reachable role {rname} must not hold sequence privileges in "
                    f"schema {self._schema}"
                )

        # 3. Validate enabled narrow roles membership, schema USAGE, and symmetric diff.
        for role in enabled:
            if role not in members:
                violations.append(f"Enabled narrow role {role} does not exist in pg_roles")
                continue
            _db, membership_state, _r_temp, _r_owner, r_usage, _r_create, _r_seq = members[role]
            if membership_state != "member":
                violations.append(
                    f"Carrier {carrier_name} is missing membership in enabled narrow role {role}"
                )
                remediations.append(format_grant_membership_sql(role, carrier_name))
            if resolved_schema and not r_usage:
                violations.append(
                    f"Enabled narrow role {role} lacks USAGE on schema {self._schema}"
                )
                remediations.append(
                    format_schema_privilege_sql("GRANT", "USAGE", self._schema, role)
                )

            if not resolved_schema:
                continue

            expected_tables = self._expected_tables_for_role(role)
            actual_tables = {tbl for (r_key, tbl) in rel_privs if r_key == role}

            for stray_table in sorted(actual_tables - set(expected_tables)):
                violations.append(
                    f"Role {role} holds undeclared privileges on {self._schema}.{stray_table}"
                )
                remediations.append(
                    format_relation_privilege_sql(
                        "REVOKE", "ALL PRIVILEGES", self._schema, stray_table, role
                    )
                )

            for table, spec in sorted(expected_tables.items()):
                if table not in schema_columns:
                    violations.append(
                        f"Relation {self._schema}.{table} declared for {role} is missing "
                        "(unmigrated schema)"
                    )
                    continue

                t_sel, t_ins, t_upd, t_del, t_destructive, c_any_ref = rel_privs.get(
                    (role, table), (0, 0, 0, 0, 0, 0)
                )
                c_sets = col_privs.get(
                    (role, table),
                    {"SELECT": set(), "INSERT": set(), "UPDATE": set(), "REFERENCES": set()},
                )

                if t_destructive:
                    violations.append(
                        f"Role {role} holds forbidden table TRUNCATE/REFERENCES/TRIGGER on "
                        f"{self._schema}.{table}"
                    )
                    remediations.append(
                        format_relation_privilege_sql(
                            "REVOKE",
                            "TRUNCATE, REFERENCES, TRIGGER",
                            self._schema,
                            table,
                            role,
                        )
                    )
                if c_any_ref:
                    ref_cols = tuple(sorted(c_sets["REFERENCES"]))
                    if ref_cols:
                        joined_refs = ", ".join(ref_cols)
                        violations.append(
                            f"Role {role} holds forbidden column REFERENCES ({joined_refs}) "
                            f"on {self._schema}.{table}"
                        )
                        remediations.append(
                            format_column_privilege_sql(
                                "REVOKE", "REFERENCES", ref_cols, self._schema, table, role
                            )
                        )

                self._diff_privilege(
                    role=role,
                    table=table,
                    privilege="SELECT",
                    expected=spec.select,
                    table_held=bool(t_sel),
                    actual_cols=c_sets["SELECT"],
                    violations=violations,
                    remediations=remediations,
                )

                self._diff_privilege(
                    role=role,
                    table=table,
                    privilege="INSERT",
                    expected=spec.insert,
                    table_held=bool(t_ins),
                    actual_cols=c_sets["INSERT"],
                    violations=violations,
                    remediations=remediations,
                )

                expected_upd = set(spec.update)
                if t_upd:
                    violations.append(
                        f"Role {role} holds forbidden table-level UPDATE on "
                        f"{self._schema}.{table} (column-only UPDATE required)"
                    )
                    remediations.append(
                        format_relation_privilege_sql("REVOKE", "UPDATE", self._schema, table, role)
                    )
                    if expected_upd:
                        remediations.append(
                            format_column_privilege_sql(
                                "GRANT",
                                "UPDATE",
                                tuple(sorted(expected_upd)),
                                self._schema,
                                table,
                                role,
                            )
                        )
                else:
                    actual_upd = c_sets["UPDATE"]
                    missing_upd = tuple(sorted(expected_upd - actual_upd))
                    excess_upd = tuple(sorted(actual_upd - expected_upd))
                    if missing_upd:
                        violations.append(
                            f"Role {role} lacks column UPDATE ({', '.join(missing_upd)}) on "
                            f"{self._schema}.{table}"
                        )
                        remediations.append(
                            format_column_privilege_sql(
                                "GRANT", "UPDATE", missing_upd, self._schema, table, role
                            )
                        )
                    if excess_upd:
                        violations.append(
                            f"Role {role} holds excess column UPDATE ({', '.join(excess_upd)}) on "
                            f"{self._schema}.{table}"
                        )
                        remediations.append(
                            format_column_privilege_sql(
                                "REVOKE", "UPDATE", excess_upd, self._schema, table, role
                            )
                        )

                if bool(t_del) != spec.delete:
                    if spec.delete:
                        violations.append(f"Role {role} lacks DELETE on {self._schema}.{table}")
                        remediations.append(
                            format_relation_privilege_sql(
                                "GRANT", "DELETE", self._schema, table, role
                            )
                        )
                    else:
                        violations.append(
                            f"Role {role} holds excess DELETE on {self._schema}.{table}"
                        )
                        remediations.append(
                            format_relation_privilege_sql(
                                "REVOKE", "DELETE", self._schema, table, role
                            )
                        )

        if violations:
            err = BatchPrivilegeError(self._subject, violations, remediations)
            _LOG.error("%s", err)
            raise err

    def _diff_privilege(
        self,
        *,
        role: str,
        table: str,
        privilege: str,
        expected: tuple[str, ...],
        table_held: bool,
        actual_cols: set[str],
        violations: list[str],
        remediations: list[str],
    ) -> None:
        if expected == ("*",):
            if not table_held:
                violations.append(
                    f"Role {role} lacks table-level {privilege} on {self._schema}.{table}"
                )
                remediations.append(
                    format_relation_privilege_sql("GRANT", privilege, self._schema, table, role)
                )
            return

        expected_set = set(expected)
        if table_held:
            violations.append(
                f"Role {role} holds excess table-level {privilege} on {self._schema}.{table}"
            )
            remediations.append(
                format_relation_privilege_sql("REVOKE", privilege, self._schema, table, role)
            )
            if expected_set:
                remediations.append(
                    format_column_privilege_sql(
                        "GRANT",
                        privilege,
                        tuple(sorted(expected_set)),
                        self._schema,
                        table,
                        role,
                    )
                )
            return

        missing = tuple(sorted(expected_set - actual_cols))
        excess = tuple(sorted(actual_cols - expected_set))
        if missing:
            violations.append(
                f"Role {role} lacks column {privilege} ({', '.join(missing)}) on "
                f"{self._schema}.{table}"
            )
            remediations.append(
                format_column_privilege_sql("GRANT", privilege, missing, self._schema, table, role)
            )
        if excess:
            violations.append(
                f"Role {role} holds excess column {privilege} ({', '.join(excess)}) on "
                f"{self._schema}.{table}"
            )
            remediations.append(
                format_column_privilege_sql("REVOKE", privilege, excess, self._schema, table, role)
            )


def enabled_api_mux_roles(settings: Settings) -> frozenset[str]:
    """Derive the deterministic set of narrow roles enabled on ``sn_api_mux`` for ``settings``."""
    binding_writer_role = (
        "sn_binding_defaults_writer"
        if settings.binding_defaults_writer_database_url is not None
        else "sn_binding_writer"
    )
    roles: set[str] = {
        "sn_admin_observability_reader",
        "sn_api",
        "sn_artifact_reader",
        "sn_audit_reader",
        "sn_binding_admin_reader",
        "sn_binding_lifecycle",
        "sn_binding_list_reader",
        binding_writer_role,
        "sn_catalog_reader",
        "sn_job_admission",
        "sn_job_writer",
        "sn_model_instance_reader",
        "sn_resource_pool_reader",
        "sn_speech_settlement",
        "sn_telemetry_writer",
        "sn_workspace_writer",
    }
    if settings.readiness_cancellation_dsn is not None:
        roles.add("sn_cancellation_debt_reader")
    if (
        settings.profile_writer_database_url is not None
        or settings.profile_publication_evidence_file is not None
    ):
        roles.add("sn_profile_writer")
    if settings.pronunciation_reader_database_url is not None:
        roles.add("sn_pronunciation_reader")
    if settings.pronunciation_writer_database_url is not None:
        roles.add("sn_pronunciation_writer")
    if settings.pronunciation_publisher_database_url is not None:
        roles.add("sn_pronunciation_publisher")
    if (
        settings.realtime_duplex_recipe_file is not None
        or settings.realtime_asr_enabled == "true"
        or settings.realtime_tts_enabled == "true"
    ):
        roles.add("sn_realtime_session")
    if settings.voice_publisher_database_url is not None:
        roles.add("sn_voice_publisher")
    return frozenset(roles)


class ApiMultiplexedPools:
    """Own the 3 bounded physical pools (``read_mux``, ``write_mux``, ``time_probe``) for ``api``.

    Guarantees:
    - Physical connection ceiling per replica:
      ``read_mux_pool_max_size + write_mux_pool_max_size + time_probe_pool_max_size``
      (default ``4 + 4 + 4 = 12``), with ``time_probe >= write_mux``.
    - Exactly **1** batch catalog SQL round-trip across the entire startup chain
      (``build_transcription`` -> ``build_speech`` -> ``create_app``).
    """

    def __init__(
        self,
        *,
        api_mux_database_url: str,
        time_probe_database_url: str | None = None,
        schema: str = "speech",
        read_mux_pool_max_size: int = 4,
        write_mux_pool_max_size: int = 4,
        time_probe_pool_max_size: int = 4,
        manifest: RoleGrantsManifest | None = None,
        enabled_roles: Iterable[str] = (),
    ) -> None:
        if time_probe_pool_max_size < write_mux_pool_max_size:
            raise ValueError(
                "time_probe_pool_max_size must be >= write_mux_pool_max_size "
                f"(got {time_probe_pool_max_size} < {write_mux_pool_max_size})"
            )
        self._manifest = manifest or load_role_grants_manifest()
        self._verifier = BatchPrivilegeVerifier(
            manifest=self._manifest,
            carrier_group="sn_api_mux",
            schema=schema,
            subject="speech-api multiplexed carrier (sn_api_mux)",
        )
        allowed = self._verifier.allowed_mux_roles
        read_roles = allowed & API_READ_MUX_ROLES
        write_roles = allowed & API_WRITE_MUX_ROLES
        self._schema = schema
        self._read_mux: PsycopgRoleScopedPool = role_mux_speech_pool(
            api_mux_database_url,
            allowed_roles=read_roles,
            schema=schema,
            max_size=read_mux_pool_max_size,
            name="speech-api-read-mux",
        )
        self._write_mux: PsycopgRoleScopedPool = role_mux_speech_pool(
            api_mux_database_url,
            allowed_roles=write_roles,
            schema=schema,
            max_size=write_mux_pool_max_size,
            name="speech-api-write-mux",
        )
        self._time_probe: ConnectionPool[SpeechConnection] = speech_pool(
            time_probe_database_url or api_mux_database_url,
            schema=schema,
            max_size=time_probe_pool_max_size,
            name="speech-api-time-probe",
        )
        self._required_roles: set[str] = set()
        self._opened = False
        self._verified_roles: frozenset[str] = frozenset()
        self._preflight_query_count = 0
        self._lock = threading.Lock()
        self.register_roles(*enabled_roles)

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        enabled_roles: Iterable[str] | None = None,
    ) -> ApiMultiplexedPools:
        if settings.process_role != "api":
            raise ValueError("Configure an explicit API multiplexed carrier identity")
        if settings.api_mux_database_url is None:
            raise ValueError(
                "SPEECHNEXUS_DB_POOL_MODE=multiplexed requires SPEECHNEXUS_API_MUX_DATABASE_URL"
            )
        probe_dsn = (
            None
            if settings.time_probe_database_url is None
            else settings.time_probe_database_url.get_secret_value()
        )
        roles = enabled_api_mux_roles(settings) if enabled_roles is None else enabled_roles
        return cls(
            api_mux_database_url=settings.api_mux_database_url.get_secret_value(),
            time_probe_database_url=probe_dsn,
            schema=settings.database_schema,
            read_mux_pool_max_size=settings.read_mux_pool_max_size,
            write_mux_pool_max_size=settings.write_mux_pool_max_size,
            time_probe_pool_max_size=settings.time_probe_pool_max_size,
            enabled_roles=roles,
        )

    @property
    def preflight_query_count(self) -> int:
        return self._preflight_query_count

    @property
    def time_probe_pool(self) -> ConnectionPool[SpeechConnection]:
        return self._time_probe

    def register_roles(self, *roles: str) -> None:
        for role in roles:
            if role not in self._verifier.allowed_mux_roles:
                raise ValueError(f"Role {role!r} is not allowed on sn_api_mux")
            self._required_roles.add(role)

    def read_pool(self, role: str, *, timeout_seconds: float = 3.0) -> SpeechPool:
        self.register_roles(role)
        return RoleScopedSpeechPool(
            self._read_mux,
            role=role,
            read_only=True,
            statement_timeout_ms=max(1, int(timeout_seconds * 1000)),
            owns_pool=False,
        )

    def write_pool(
        self,
        role: str,
        *,
        read_only: bool = False,
        timeout_seconds: float = 3.0,
    ) -> SpeechPool:
        self.register_roles(role)
        return RoleScopedSpeechPool(
            self._write_mux,
            role=role,
            read_only=read_only,
            statement_timeout_ms=max(1, int(timeout_seconds * 1000)),
            owns_pool=False,
        )

    def open_pools_only(self) -> None:
        """Open the 3 bounded pools lazily (`min_size=0`, zero eager connections)."""
        with self._lock:
            if self._opened:
                return
            self._read_mux.open()
            self._write_mux.open()
            self._time_probe.open()
            self._opened = True

    def verify_once(self, *, extra_roles: Iterable[str] = ()) -> None:
        """Execute the 1-query batch privilege check across all registered roles."""
        self.open_pools_only()
        with self._lock:
            self.register_roles(*extra_roles)
            target = frozenset(self._required_roles)
            if not target:
                return
            if self._verified_roles and target <= self._verified_roles:
                return
            with self._time_probe.connection(timeout=3) as connection:
                self._verifier.verify(connection, enabled_roles=target)
                self._preflight_query_count += 1
                self._verified_roles = target

    def close(self) -> None:
        with self._lock:
            for pool in (self._time_probe, self._write_mux, self._read_mux):
                try:
                    pool.close()
                except Exception:
                    _LOG.debug("Error closing multiplexed pool", exc_info=True)
            self._opened = False
            self._verified_roles = frozenset()


REALTIME_MUX_ROLES: frozenset[str] = frozenset(
    {
        "sn_realtime_cleanup",
        "sn_realtime_session",
    }
)


class RealtimeMultiplexedPools:
    """Own the 3 bounded physical pools (``2 + 2 + 2 = 6``) for ``realtime-gateway`` (WS-2 S3.1).

    Guarantees:
    - Carrier group ``sn_realtime_mux`` holds only ``sn_realtime_session`` and
      ``sn_realtime_cleanup`` (zero ``sn_api`` / ``sn_job_*`` / ``sn_quarantine_release``).
    - Default physical connection ceiling per replica: ``2 + 2 + 2 = 6``, with
      ``time_probe_pool_max_size >= write_mux_pool_max_size``.
    - Exactly **1** batch catalog SQL round-trip at startup via ``BatchPrivilegeVerifier``.
    """

    def __init__(
        self,
        *,
        realtime_mux_database_url: str,
        time_probe_database_url: str | None = None,
        schema: str = "speech",
        read_mux_pool_max_size: int = 2,
        write_mux_pool_max_size: int = 2,
        time_probe_pool_max_size: int = 2,
        manifest: RoleGrantsManifest | None = None,
        enabled_roles: Iterable[str] = ("sn_realtime_session",),
    ) -> None:
        if time_probe_pool_max_size < write_mux_pool_max_size:
            raise ValueError(
                "time_probe_pool_max_size must be >= write_mux_pool_max_size "
                f"(got {time_probe_pool_max_size} < {write_mux_pool_max_size})"
            )
        self._manifest = manifest or load_role_grants_manifest()
        self._verifier = BatchPrivilegeVerifier(
            manifest=self._manifest,
            carrier_group="sn_realtime_mux",
            schema=schema,
            subject="realtime-gateway multiplexed carrier (sn_realtime_mux)",
        )
        allowed = self._verifier.allowed_mux_roles & REALTIME_MUX_ROLES
        self._schema = schema
        self._read_mux: PsycopgRoleScopedPool = role_mux_speech_pool(
            realtime_mux_database_url,
            allowed_roles=allowed,
            schema=schema,
            max_size=read_mux_pool_max_size,
            name="realtime-gateway-read-mux",
        )
        self._write_mux: PsycopgRoleScopedPool = role_mux_speech_pool(
            realtime_mux_database_url,
            allowed_roles=allowed,
            schema=schema,
            max_size=write_mux_pool_max_size,
            name="realtime-gateway-write-mux",
        )
        self._time_probe: ConnectionPool[SpeechConnection] = speech_pool(
            time_probe_database_url or realtime_mux_database_url,
            schema=schema,
            max_size=time_probe_pool_max_size,
            name="realtime-gateway-time-probe",
        )
        self._pool_max_sizes = (
            read_mux_pool_max_size,
            write_mux_pool_max_size,
            time_probe_pool_max_size,
        )
        self._required_roles: set[str] = set()
        self._opened = False
        self._verified_roles: frozenset[str] = frozenset()
        self._preflight_query_count = 0
        self._lock = threading.Lock()
        self.register_roles(*enabled_roles)

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        enabled_roles: Iterable[str] | None = None,
    ) -> RealtimeMultiplexedPools:
        if settings.process_role != "realtime-gateway":
            raise ValueError(
                "RealtimeMultiplexedPools requires SPEECHNEXUS_PROCESS_ROLE=realtime-gateway"
            )
        if settings.realtime_mux_database_url is None:
            raise ValueError(
                "SPEECHNEXUS_DB_POOL_MODE=multiplexed on realtime-gateway requires "
                "SPEECHNEXUS_REALTIME_MUX_DATABASE_URL"
            )
        probe_dsn = (
            None
            if settings.time_probe_database_url is None
            else settings.time_probe_database_url.get_secret_value()
        )
        roles: Iterable[str] = ("sn_realtime_session",) if enabled_roles is None else enabled_roles
        return cls(
            realtime_mux_database_url=settings.realtime_mux_database_url.get_secret_value(),
            time_probe_database_url=probe_dsn,
            schema=settings.database_schema,
            read_mux_pool_max_size=settings.read_mux_pool_max_size,
            write_mux_pool_max_size=settings.write_mux_pool_max_size,
            time_probe_pool_max_size=settings.time_probe_pool_max_size,
            enabled_roles=roles,
        )

    @property
    def preflight_query_count(self) -> int:
        return self._preflight_query_count

    @property
    def pool_max_sizes(self) -> tuple[int, int, int]:
        return self._pool_max_sizes

    @property
    def time_probe_pool(self) -> ConnectionPool[SpeechConnection]:
        return self._time_probe

    def register_roles(self, *roles: str) -> None:
        for role in roles:
            if role not in self._verifier.allowed_mux_roles:
                raise ValueError(f"Role {role!r} is not allowed on sn_realtime_mux")
            self._required_roles.add(role)

    def read_pool(self, role: str, *, timeout_seconds: float = 3.0) -> SpeechPool:
        self.register_roles(role)
        return RoleScopedSpeechPool(
            self._read_mux,
            role=role,
            read_only=True,
            statement_timeout_ms=max(1, int(timeout_seconds * 1000)),
            owns_pool=False,
        )

    def write_pool(
        self,
        role: str,
        *,
        read_only: bool = False,
        timeout_seconds: float = 3.0,
    ) -> SpeechPool:
        self.register_roles(role)
        return RoleScopedSpeechPool(
            self._write_mux,
            role=role,
            read_only=read_only,
            statement_timeout_ms=max(1, int(timeout_seconds * 1000)),
            owns_pool=False,
        )

    def open_pools_only(self) -> None:
        with self._lock:
            if self._opened:
                return
            self._read_mux.open()
            self._write_mux.open()
            self._time_probe.open()
            self._opened = True

    def verify_once(self, *, extra_roles: Iterable[str] = ()) -> None:
        self.open_pools_only()
        with self._lock:
            self.register_roles(*extra_roles)
            target = frozenset(self._required_roles)
            if not target:
                return
            if self._verified_roles and target <= self._verified_roles:
                return
            with self._time_probe.connection(timeout=3) as connection:
                self._verifier.verify(connection, enabled_roles=target)
                self._preflight_query_count += 1
                self._verified_roles = target

    def close(self) -> None:
        with self._lock:
            for pool in (self._time_probe, self._write_mux, self._read_mux):
                try:
                    pool.close()
                except Exception:
                    _LOG.debug("Error closing realtime multiplexed pool", exc_info=True)
            self._opened = False
            self._verified_roles = frozenset()


__all__ = [
    "API_READ_MUX_ROLES",
    "API_WRITE_MUX_ROLES",
    "BATCH_PRIVILEGE_PREFLIGHT_SQL",
    "FORBIDDEN_MUX_ROLES",
    "REALTIME_MUX_ROLES",
    "ROLE_GRANTS_SCHEMA_VERSION",
    "ApiMultiplexedPools",
    "BatchPrivilegeError",
    "BatchPrivilegeVerifier",
    "RealtimeMultiplexedPools",
    "RoleGrantsManifest",
    "TableGrantSpec",
    "enabled_api_mux_roles",
    "load_role_grants_manifest",
]

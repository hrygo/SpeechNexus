"""Passwordless ``SAVEPOINT`` + ``SET LOCAL ROLE`` bidirectional privilege probe (WS-3 / S1.3).

Reuses the credential-isolated role-admin connection (`SPEECHNEXUS_ROLE_ADMIN_DATABASE_URL`)
without mounting 23 plaintext runtime role passwords inside Kubernetes Jobs:
- Positive probes: switches ``SET LOCAL ROLE <sn_role>`` inside a rolled-back
  ``SAVEPOINT`` and verifies granted ``SELECT`` and column ``UPDATE`` statements succeed.
- Negative probes (``--strict``): verifies mux carriers without ``SET LOCAL ROLE``
  receive ``42501`` on business table reads, and narrow roles receive ``42501`` on
  DDL (``CREATE TABLE``), unauthorized column ``UPDATE``, and unauthorized ``DELETE``,
  immediately rolling back to the savepoint so zero probe data is ever written.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from speechnexus_backend.ops.role_reconcile_cli import (
    LEGACY_ADMIN_DSN_ENV,
    ROLE_ADMIN_DSN_ENV,
    RoleOwnershipViolationError,
    UnsafeRoleGraphError,
    _check_role_graph_safety,
    _existing_roles,
    check_roles_own_no_objects,
)
from speechnexus_backend.runtimes.batch_privilege_verifier import (
    RoleGrantsManifest,
    TableGrantSpec,
    load_role_grants_manifest,
)
from speechnexus_backend.speech.infrastructure.job_schema import checked_sql_name
from speechnexus_portable_sql.vendor import psycopg, sql

_PROBE_SAVEPOINT = "sn_role_verify_sp"
_FORBIDDEN_DDL_TABLE = "__sn_role_verify_ddl_probe"


class RoleVerificationError(RuntimeError):
    """Raised when one or more bidirectional role probes fail."""

    def __init__(self, failures: Sequence[str]) -> None:
        self.failures = tuple(failures)
        super().__init__("; ".join(self.failures))


@dataclass(frozen=True, slots=True)
class VerifyReport:
    """Summary of passwordless ``SAVEPOINT`` + ``SET LOCAL ROLE`` probes."""

    schema: str
    strict: bool
    verified_roles: tuple[str, ...]
    verified_carriers: tuple[str, ...]
    positive_probes: int
    negative_probes: int


def _resolve_admin_dsn(environ: Mapping[str, str] | None = None) -> str:
    env = os.environ if environ is None else environ
    for key in (ROLE_ADMIN_DSN_ENV, LEGACY_ADMIN_DSN_ENV):
        raw = env.get(key, "").strip()
        if raw:
            return raw
    raise ValueError(
        f"Configure {ROLE_ADMIN_DSN_ENV} (or host fallback {LEGACY_ADMIN_DSN_ENV}) "
        "before running role verification"
    )


def _schema_base_tables_and_views(
    conn: psycopg.Connection[Any],
    schema: str,
) -> tuple[dict[str, tuple[str, ...]], set[str]]:
    """Return ``({relname: (col1, ...)}, {base_table_relname, ...})`` for ``schema``."""
    rows = conn.execute(
        "SELECT c.oid, c.relname, c.relkind "
        "FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = %s AND c.relkind IN ('r', 'p', 'v', 'm') "
        "ORDER BY c.relname",
        (schema,),
    ).fetchall()
    relations: dict[str, tuple[str, ...]] = {}
    base_tables: set[str] = set()
    for rel_oid_raw, rel_name_raw, rel_kind_raw in rows:
        rel_name = str(rel_name_raw)
        rel_kind = (
            rel_kind_raw.decode("ascii") if isinstance(rel_kind_raw, bytes) else str(rel_kind_raw)
        )
        col_rows = conn.execute(
            "SELECT a.attname FROM pg_catalog.pg_attribute a "
            "WHERE a.attrelid = %s AND a.attnum > 0 AND NOT a.attisdropped "
            "ORDER BY a.attname",
            (int(rel_oid_raw),),
        ).fetchall()
        cols = tuple(str(r[0]) for r in col_rows)
        relations[rel_name] = cols
        if rel_kind in ("r", "p"):
            base_tables.add(rel_name)
    return relations, base_tables


def _run_positive_probe(
    conn: psycopg.Connection[Any],
    role: str,
    statement: sql.Composed | sql.SQL,
    *,
    label: str,
    failures: list[str],
) -> None:
    sp = sql.Identifier(_PROBE_SAVEPOINT)
    conn.execute(sql.SQL("SAVEPOINT {}").format(sp))
    try:
        conn.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(role)))
        conn.execute(statement)
    except psycopg.Error as exc:
        failures.append(f"{role}: positive probe {label} failed ({type(exc).__name__}: {exc})")
    finally:
        conn.execute(sql.SQL("ROLLBACK TO SAVEPOINT {}").format(sp))
        conn.execute(sql.SQL("RELEASE SAVEPOINT {}").format(sp))


def _run_negative_42501_probe(
    conn: psycopg.Connection[Any],
    role: str,
    statement: sql.Composed | sql.SQL,
    *,
    label: str,
    failures: list[str],
) -> None:
    sp = sql.Identifier(_PROBE_SAVEPOINT)
    conn.execute(sql.SQL("SAVEPOINT {}").format(sp))
    try:
        conn.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(role)))
        conn.execute(statement)
    except psycopg.errors.InsufficientPrivilege:
        pass
    except psycopg.Error as exc:
        failures.append(
            f"{role}: negative probe {label} raised unexpected {type(exc).__name__} "
            f"instead of InsufficientPrivilege (42501): {exc}"
        )
    else:
        failures.append(
            f"{role}: negative probe {label} unexpectedly succeeded (expected 42501 refusal)"
        )
    finally:
        conn.execute(sql.SQL("ROLLBACK TO SAVEPOINT {}").format(sp))
        conn.execute(sql.SQL("RELEASE SAVEPOINT {}").format(sp))


def _pick_positive_select(
    schema: str,
    tables: Mapping[str, TableGrantSpec],
    relations: Mapping[str, tuple[str, ...]],
) -> tuple[str, sql.Composed | sql.SQL] | None:
    for qualified, spec in sorted(tables.items()):
        _decl_schema, table_name = qualified.split(".", 1)
        if not spec.select or table_name not in relations:
            continue
        rel = sql.Identifier(schema, table_name)
        if spec.select == ("*",):
            return (
                f"SELECT on {schema}.{table_name}",
                sql.SQL("SELECT 1 FROM {} WHERE FALSE").format(rel),
            )
        col = sql.Identifier(spec.select[0])
        return (
            f"SELECT ({spec.select[0]}) on {schema}.{table_name}",
            sql.SQL("SELECT {} FROM {} WHERE FALSE").format(col, rel),
        )
    return None


def _pick_positive_update(
    schema: str,
    tables: Mapping[str, TableGrantSpec],
    base_tables: set[str],
) -> tuple[str, sql.Composed | sql.SQL] | None:
    for qualified, spec in sorted(tables.items()):
        _decl_schema, table_name = qualified.split(".", 1)
        if not spec.update or table_name not in base_tables:
            continue
        col_name = spec.update[0]
        return (
            f"UPDATE ({col_name}) on {schema}.{table_name}",
            sql.SQL("UPDATE {} SET {} = DEFAULT WHERE FALSE").format(
                sql.Identifier(schema, table_name),
                sql.Identifier(col_name),
            ),
        )
    return None


def _pick_unauthorized_update(
    schema: str,
    tables: Mapping[str, TableGrantSpec],
    relations: Mapping[str, tuple[str, ...]],
    base_tables: set[str],
) -> tuple[str, sql.Composed | sql.SQL] | None:
    declared_by_table = {qualified.split(".", 1)[1]: spec for qualified, spec in tables.items()}
    # Prefer an unauthorized column on a base table the role already touches.
    for table_name in sorted(set(declared_by_table) & base_tables):
        allowed_upd = set(declared_by_table[table_name].update)
        for col_name in relations.get(table_name, ()):
            if col_name not in allowed_upd:
                return (
                    f"unauthorized UPDATE ({col_name}) on {schema}.{table_name}",
                    sql.SQL("UPDATE {} SET {} = DEFAULT WHERE FALSE").format(
                        sql.Identifier(schema, table_name),
                        sql.Identifier(col_name),
                    ),
                )
    # Fallback: any base table in the schema outside the role's UPDATE surface.
    for table_name in sorted(base_tables):
        spec = declared_by_table.get(table_name)
        allowed_upd = set(spec.update) if spec is not None else set()
        for col_name in relations.get(table_name, ()):
            if col_name not in allowed_upd:
                return (
                    f"unauthorized UPDATE ({col_name}) on {schema}.{table_name}",
                    sql.SQL("UPDATE {} SET {} = DEFAULT WHERE FALSE").format(
                        sql.Identifier(schema, table_name),
                        sql.Identifier(col_name),
                    ),
                )
    return None


def _pick_unauthorized_delete(
    schema: str,
    tables: Mapping[str, TableGrantSpec],
    base_tables: set[str],
) -> tuple[str, sql.Composed | sql.SQL] | None:
    declared_by_table = {qualified.split(".", 1)[1]: spec for qualified, spec in tables.items()}
    for table_name in sorted(set(declared_by_table) & base_tables):
        if not declared_by_table[table_name].delete:
            return (
                f"unauthorized DELETE on {schema}.{table_name}",
                sql.SQL("DELETE FROM {} WHERE FALSE").format(sql.Identifier(schema, table_name)),
            )
    for table_name in sorted(base_tables):
        spec = declared_by_table.get(table_name)
        if spec is None or not spec.delete:
            return (
                f"unauthorized DELETE on {schema}.{table_name}",
                sql.SQL("DELETE FROM {} WHERE FALSE").format(sql.Identifier(schema, table_name)),
            )
    return None


def verify_roles(
    admin_dsn: str,
    *,
    schema: str = "speech",
    strict: bool = False,
    roles: Sequence[str] | None = None,
    carriers: Sequence[str] | None = None,
    manifest: RoleGrantsManifest | None = None,
) -> VerifyReport:
    """Run passwordless ``SAVEPOINT`` + ``SET LOCAL ROLE`` probes and roll back cleanly."""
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

    failures: list[str] = []
    positive_count = 0
    negative_count = 0

    with psycopg.connect(admin_dsn, autocommit=False) as conn:
        try:
            existing = _existing_roles(conn, [*target_roles, *target_carriers])
            missing_roles = [r for r in target_roles if r not in existing]
            missing_carriers = (
                [c for c in target_carriers if c not in existing] if carriers is not None else []
            )
            if missing_roles or missing_carriers:
                missing_joined = ", ".join([*missing_roles, *missing_carriers])
                raise RoleVerificationError([f"missing role(s) in pg_roles: {missing_joined}"])

            active_carriers = tuple(c for c in target_carriers if c in existing)

            check_roles_own_no_objects(conn, [*target_roles, *active_carriers])
            _check_role_graph_safety(
                conn,
                schema=checked_schema,
                manifest=loaded,
                target_roles=target_roles,
                target_carriers=active_carriers,
            )

            relations, base_tables = _schema_base_tables_and_views(conn, checked_schema)
            if not base_tables:
                raise RoleVerificationError(
                    [f"Target schema {checked_schema!r} contains no migrated base tables"]
                )
            sentinel_base_table = sorted(base_tables)[0]

            # 1. Carrier probes: without role switch, carriers must receive 42501 on direct reads.
            if strict:
                for carrier in active_carriers:
                    _run_negative_42501_probe(
                        conn,
                        carrier,
                        sql.SQL("SELECT 1 FROM {} WHERE FALSE").format(
                            sql.Identifier(checked_schema, sentinel_base_table)
                        ),
                        label=f"carrier direct SELECT on {checked_schema}.{sentinel_base_table}",
                        failures=failures,
                    )
                    negative_count += 1
                    _run_negative_42501_probe(
                        conn,
                        carrier,
                        sql.SQL("CREATE TABLE {} (id INTEGER)").format(
                            sql.Identifier(checked_schema, _FORBIDDEN_DDL_TABLE)
                        ),
                        label=f"carrier DDL CREATE TABLE in {checked_schema}",
                        failures=failures,
                    )
                    negative_count += 1

            # 2. Narrow role probes: positive read/write + strict negative 42501 probes.
            for role in target_roles:
                role_tables = loaded.roles[role]
                pos_sel = _pick_positive_select(checked_schema, role_tables, relations)
                if pos_sel is not None:
                    label, stmt = pos_sel
                    _run_positive_probe(conn, role, stmt, label=label, failures=failures)
                    positive_count += 1

                if strict:
                    pos_upd = _pick_positive_update(checked_schema, role_tables, base_tables)
                    if pos_upd is not None:
                        label, stmt = pos_upd
                        _run_positive_probe(conn, role, stmt, label=label, failures=failures)
                        positive_count += 1

                    # Negative 1: DDL CREATE TABLE in target schema must raise 42501.
                    _run_negative_42501_probe(
                        conn,
                        role,
                        sql.SQL("CREATE TABLE {} (id INTEGER)").format(
                            sql.Identifier(checked_schema, _FORBIDDEN_DDL_TABLE)
                        ),
                        label=f"DDL CREATE TABLE in {checked_schema}",
                        failures=failures,
                    )
                    negative_count += 1

                    # Negative 2: Unauthorized column UPDATE must raise 42501.
                    neg_upd = _pick_unauthorized_update(
                        checked_schema, role_tables, relations, base_tables
                    )
                    if neg_upd is not None:
                        label, stmt = neg_upd
                        _run_negative_42501_probe(conn, role, stmt, label=label, failures=failures)
                        negative_count += 1

                    # Negative 3: Unauthorized DELETE must raise 42501.
                    neg_del = _pick_unauthorized_delete(checked_schema, role_tables, base_tables)
                    if neg_del is not None:
                        label, stmt = neg_del
                        _run_negative_42501_probe(conn, role, stmt, label=label, failures=failures)
                        negative_count += 1
        finally:
            conn.rollback()

    if failures:
        raise RoleVerificationError(failures)

    return VerifyReport(
        schema=checked_schema,
        strict=strict,
        verified_roles=target_roles,
        verified_carriers=active_carriers,
        positive_probes=positive_count,
        negative_probes=negative_count,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--schema",
        default="speech",
        help="Target PostgreSQL schema (default: speech)",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Run bidirectional negative 42501 probes (unauthorized column UPDATE, DELETE, DDL)",
    )
    parser.add_argument(
        "--roles",
        default="",
        help="Optional comma-separated subset of narrow roles to verify (default: all declared)",
    )
    parser.add_argument(
        "--carriers",
        default="",
        help="Optional comma-separated subset of mux carriers to verify (default: all present)",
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
        report = verify_roles(
            admin_dsn,
            schema=args.schema,
            strict=args.strict,
            roles=role_subset,
            carriers=carrier_subset,
        )
    except (
        RoleVerificationError,
        RoleOwnershipViolationError,
        UnsafeRoleGraphError,
        ValueError,
        RuntimeError,
        psycopg.Error,
    ) as error:
        payload: dict[str, Any] = {
            "event": "role_verify_failed",
            "error_type": type(error).__name__,
            "detail": str(error),
        }
        if isinstance(error, RoleVerificationError):
            payload["failures"] = list(error.failures)
        print(json.dumps(payload, sort_keys=True), file=sys.stderr)
        return 1

    print(
        json.dumps(
            {
                "event": "role_verify_ok",
                "schema": report.schema,
                "strict": report.strict,
                "verified_roles_count": len(report.verified_roles),
                "verified_carriers": list(report.verified_carriers),
                "positive_probes": report.positive_probes,
                "negative_probes": report.negative_probes,
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

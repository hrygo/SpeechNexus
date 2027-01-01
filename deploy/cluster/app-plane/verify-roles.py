#!/usr/bin/env python3
"""Verify runtime roles and mux carriers via ``SAVEPOINT`` + ``SET LOCAL ROLE`` (WS-3 / S1.3).

By default, delegates to ``speechnexus_backend.ops.role_verify_cli`` so verification
requires only ``SPEECHNEXUS_ROLE_ADMIN_DATABASE_URL`` (or ``SN_ADMIN_DSN``) and never
needs 23 plaintext role passwords inside a cluster Job. Pass ``--login-check`` on an
operator host with ``.runtime/cluster/compose.env`` to additionally verify direct TCP
password login for every ``sn_*`` role configured in that file.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import psycopg

from speechnexus_backend.ops.role_verify_cli import verify_roles

ROOT = Path(__file__).resolve().parents[3]
ENV_FILE = ROOT / ".runtime/cluster/compose.env"
SCHEMA = "speech"


def load_env(path: Path = ENV_FILE) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip()
    return values


def password_key(role: str) -> str:
    return f"SPEECHNEXUS_{role.removeprefix('sn_').upper()}_ROLE_PASSWORD"


def _admin_dsn() -> str:
    raw = (
        os.environ.get("SPEECHNEXUS_ROLE_ADMIN_DATABASE_URL", "").strip()
        or os.environ.get("SN_ADMIN_DSN", "").strip()
    )
    if not raw:
        raise SystemExit("Configure SPEECHNEXUS_ROLE_ADMIN_DATABASE_URL or SN_ADMIN_DSN")
    return raw


def _run_login_check(admin_dsn: str, *, host_port: str) -> list[str]:
    if not ENV_FILE.is_file():
        return [f"Missing {ENV_FILE} required for --login-check"]
    env = load_env()
    db_name = env.get("POSTGRES_DB", "speechnexus")
    failures: list[str] = []
    with psycopg.connect(admin_dsn, connect_timeout=10) as admin:
        roles = [
            str(row[0])
            for row in admin.execute(
                "SELECT rolname FROM pg_catalog.pg_roles "
                "WHERE rolname LIKE 'sn\\_%' AND rolcanlogin ORDER BY rolname"
            )
        ]
    for role in roles:
        key = password_key(role)
        password = env.get(key, "")
        if not password:
            failures.append(f"{role}: {key} missing from {ENV_FILE.name}")
            continue
        dsn = f"postgresql://{role}:{password}@{host_port}/{db_name}"
        try:
            with psycopg.connect(dsn, connect_timeout=10) as connection:
                connection.execute("SELECT 1").fetchone()
                print(f"ok    {role:<28} login verified")
        except Exception as exc:
            failures.append(f"{role}: {type(exc).__name__}: {str(exc).splitlines()[0]}")
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schema", default=SCHEMA)
    parser.add_argument(
        "--strict",
        action="store_true",
        default=True,
        help="Enable bidirectional negative 42501 probes (enabled by default)",
    )
    parser.add_argument(
        "--no-strict",
        dest="strict",
        action="store_false",
        help="Run positive read probes only",
    )
    parser.add_argument(
        "--roles",
        default="",
        help="Optional comma-separated role subset",
    )
    parser.add_argument(
        "--login-check",
        action="store_true",
        help="Also verify direct TCP login using .runtime/cluster/compose.env",
    )
    parser.add_argument(
        "--host-port",
        default="127.0.0.1:15432",
        help="Target host:port for --login-check (default: 127.0.0.1:15432)",
    )
    args = parser.parse_args(argv)
    admin_dsn = _admin_dsn()
    role_subset = (
        tuple(p.strip() for p in args.roles.split(",") if p.strip()) if args.roles.strip() else None
    )

    try:
        if role_subset is None:
            with psycopg.connect(admin_dsn, connect_timeout=10) as probe_conn:
                present_roles = tuple(
                    str(r[0])
                    for r in probe_conn.execute(
                        "SELECT rolname FROM pg_catalog.pg_roles "
                        "WHERE rolname LIKE 'sn\\_%' "
                        "AND rolname NOT LIKE 'sn\\_%\\_mux' "
                        "AND rolname NOT LIKE 'sn\\_workbench\\_%' "
                        "AND rolname <> 'sn_role_admin' "
                        "ORDER BY rolname"
                    ).fetchall()
                )
            role_subset = present_roles or None
        report = verify_roles(
            admin_dsn,
            schema=args.schema,
            strict=args.strict,
            roles=role_subset,
        )
    except Exception as error:
        print(f"FAIL  {type(error).__name__}: {error}", file=sys.stderr)
        return 1

    print(
        f"ok    verified {len(report.verified_roles)} narrow roles and "
        f"{len(report.verified_carriers)} mux carriers "
        f"(positive={report.positive_probes}, negative={report.negative_probes})"
    )

    if args.login_check:
        failures = _run_login_check(admin_dsn, host_port=args.host_port)
        if failures:
            for item in failures:
                print(f"FAIL  {item}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

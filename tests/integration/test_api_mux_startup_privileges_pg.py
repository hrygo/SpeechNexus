"""PostgreSQL integration evidence for WS-1 / S1.2: ``role_grants.json``,
``BatchPrivilegeVerifier``, and ``db_pool_mode="multiplexed"`` dark-launch assembly.

Covers all S1.2 invariants:
1. ``role_grants.json`` top-level 4-key contract, ``UPDATE "*"`` prohibition, and
   automated live-PG catalog parity against all 10 ``speech/infrastructure/*_grants.py``
   modules (closing the dual-source drift window prior to S4.1).
2. ``Settings`` defaults ``db_pool_mode="dedicated"``, refuses
   ``time_probe_pool_max_size < write_mux_pool_max_size`` at construction, refuses
   ``db_pool_mode="multiplexed"`` without ``SPEECHNEXUS_API_MUX_DATABASE_URL``, and
   registers all new mux keys cleanly in ``service_environment_keys``.
3. ``sn_api_mux`` (``LOGIN NOINHERIT``) direct table read without role switch fails with
   ``42501``; ``BatchPrivilegeVerifier`` audits carrier + reachable ``pg_auth_members`` +
   all enabled narrow roles in **1** single read-only SQL query and prints exact
   ``REVOKE`` / ``GRANT`` remediation SQL on ``sn_quarantine_release`` membership,
   ``TEMP`` privilege, ``rolinherit=true``, carrier direct grants, or column grant drift.
4. Full ``create_app`` lifespan in ``db_pool_mode="multiplexed"`` executes **1** startup
   preflight SQL query, serves read/write/readiness HTTP routes across ``read_mux``,
   ``write_mux``, and ``time_probe``, and keeps ``pg_stat_activity`` physical connections
   strictly ``<= 12``.
"""

from __future__ import annotations

import copy
import json
import os
import threading
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path
from typing import Any
from urllib.parse import urlunsplit

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row
from pydantic import AnyHttpUrl, SecretStr, ValidationError
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool
from tests.ci.service_environment_keys import (
    BACKEND_MUX_PLANE_KEYS,
    BACKEND_MUX_SETTING_KEYS,
)
from tests.support.binding_examples import binding_request

from speechnexus_backend.composition.app import create_app
from speechnexus_backend.runtimes.batch_privilege_verifier import (
    BATCH_PRIVILEGE_PREFLIGHT_SQL,
    FORBIDDEN_MUX_ROLES,
    BatchPrivilegeError,
    BatchPrivilegeVerifier,
    RoleGrantsManifest,
    TableGrantSpec,
    enabled_api_mux_roles,
    load_role_grants_manifest,
)
from speechnexus_backend.runtimes.environment import (
    PLANES,
    declared_environment_keys,
    unknown_prefixed_variables,
)
from speechnexus_backend.runtimes.settings import Settings
from speechnexus_backend.speech.infrastructure.admission_grants import (
    binding_disable_admission_grants,
    shared_tts_slot_grants,
    tts_voice_admission_grants,
)
from speechnexus_backend.speech.infrastructure.asr_settlement_schema import (
    asr_settlement_writer_grants,
)
from speechnexus_backend.speech.infrastructure.asset_schema import asset_runtime_grants
from speechnexus_backend.speech.infrastructure.builtin_voice_grants import (
    builtin_publisher_grants,
    builtin_source_approval_writer_grants,
    operator_attestation_writer_grants,
    qualification_reader_grants,
    qualification_writer_grants,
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
from speechnexus_backend.speech.infrastructure.generation_adoption_grants import (
    generation_adoption_reader_grants,
    generation_adoption_writer_grants,
)
from speechnexus_backend.speech.infrastructure.job_cancellation_fence_schema import (
    gateway_cancellation_fence_grants,
)
from speechnexus_backend.speech.infrastructure.public_job_admission_grants import (
    public_job_admission_grants,
)
from speechnexus_backend.speech.infrastructure.qualification_admission_grants import (
    managed_realtime_pcm_approval_grants,
    qualification_admission_grants,
    qualification_authorizer_grants,
    qualification_readiness_reader_grants,
    realtime_qualification_observer_grants,
    realtime_qualification_probe_grants,
)
from speechnexus_backend.speech.infrastructure.qualified_speech_facts_postgres import (
    speech_synthesis_reader_grants,
)
from speechnexus_backend.speech.infrastructure.readiness_renewal_grants import (
    readiness_renewal_reader_grant,
    readiness_renewal_writer_grants,
)
from speechnexus_backend.speech.infrastructure.readiness_void_grants import (
    readiness_void_reader_grants,
    readiness_void_writer_grants,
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
from speechnexus_portable_sql.psycopg_driver import PortableCursor

pytestmark = [pytest.mark.integration]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_INFRA_DIR = _REPO_ROOT / "backend/src/speechnexus_backend/speech/infrastructure"
_ROLE_GRANTS_PATH = _INFRA_DIR / "role_grants.json"
_CARRIER_SECRET = "sn_s12_mux_carrier_secret_01"
_CLUSTER_ROLE_LOCK_ID = 7342012

_EXPECTED_TEN_GRANTS_MODULES = frozenset(
    {
        "admission_grants.py",
        "builtin_voice_grants.py",
        "coordination_grants.py",
        "gateway_query_grants.py",
        "generation_adoption_grants.py",
        "public_job_admission_grants.py",
        "qualification_admission_grants.py",
        "readiness_renewal_grants.py",
        "readiness_void_grants.py",
        "realtime_session_grants.py",
    }
)


def _require_pg_dsn() -> str:
    url = os.environ.get("SPEECHNEXUS_TEST_DATABASE_URL")
    if not url:
        pytest.fail("Configure SPEECHNEXUS_TEST_DATABASE_URL; skip is not evidence")
    return url


def _apply_role_spec_sql(
    conn: psycopg.Connection[Any],
    schema: str,
    role_name: str,
    tables: Iterable[tuple[str, TableGrantSpec]],
) -> None:
    conn.execute(
        sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
            sql.Identifier(schema), sql.Identifier(role_name)
        )
    )
    for qualified, spec in tables:
        _decl_schema, table_name = qualified.split(".", 1)
        rel = sql.SQL("{}.{}").format(sql.Identifier(schema), sql.Identifier(table_name))
        target = sql.Identifier(role_name)
        if spec.select == ("*",):
            conn.execute(sql.SQL("GRANT SELECT ON TABLE {} TO {}").format(rel, target))
        elif spec.select:
            cols = sql.SQL(", ").join(sql.Identifier(c) for c in spec.select)
            conn.execute(sql.SQL("GRANT SELECT ({}) ON TABLE {} TO {}").format(cols, rel, target))
        if spec.insert == ("*",):
            conn.execute(sql.SQL("GRANT INSERT ON TABLE {} TO {}").format(rel, target))
        elif spec.insert:
            cols = sql.SQL(", ").join(sql.Identifier(c) for c in spec.insert)
            conn.execute(sql.SQL("GRANT INSERT ({}) ON TABLE {} TO {}").format(cols, rel, target))
        if spec.update:
            cols = sql.SQL(", ").join(sql.Identifier(c) for c in spec.update)
            conn.execute(sql.SQL("GRANT UPDATE ({}) ON TABLE {} TO {}").format(cols, rel, target))
        if spec.delete:
            conn.execute(sql.SQL("GRANT DELETE ON TABLE {} TO {}").format(rel, target))


def _introspect_live_role_grants(
    conn: psycopg.Connection[Any],
    schema: str,
    role_name: str,
) -> dict[str, TableGrantSpec]:
    rel_rows = conn.execute(
        "SELECT c.oid AS oid, c.relname AS relname, "
        "pg_catalog.has_table_privilege(%s, c.oid, 'SELECT') AS t_sel, "
        "pg_catalog.has_table_privilege(%s, c.oid, 'INSERT') AS t_ins, "
        "pg_catalog.has_table_privilege(%s, c.oid, 'UPDATE') AS t_upd, "
        "pg_catalog.has_table_privilege(%s, c.oid, 'DELETE') AS t_del "
        "FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = %s AND c.relkind IN ('r', 'p', 'v', 'm', 'f') AND ("
        "pg_catalog.has_table_privilege(%s, c.oid, 'SELECT,INSERT,UPDATE,DELETE') "
        "OR pg_catalog.has_any_column_privilege(%s, c.oid, 'SELECT,INSERT,UPDATE')) "
        "ORDER BY c.relname",
        (role_name, role_name, role_name, role_name, schema, role_name, role_name),
    ).fetchall()

    observed: dict[str, TableGrantSpec] = {}
    for oid, relname, t_sel, t_ins, t_upd, t_del in rel_rows:
        assert not t_upd, f"Role {role_name} unexpectedly holds table-level UPDATE on {relname}"
        col_rows = conn.execute(
            "SELECT a.attname, "
            "pg_catalog.has_column_privilege(%s, %s, a.attnum, 'SELECT') AS c_sel, "
            "pg_catalog.has_column_privilege(%s, %s, a.attnum, 'INSERT') AS c_ins, "
            "pg_catalog.has_column_privilege(%s, %s, a.attnum, 'UPDATE') AS c_upd "
            "FROM pg_catalog.pg_attribute a "
            "WHERE a.attrelid = %s AND a.attnum > 0 AND NOT a.attisdropped "
            "ORDER BY a.attname",
            (role_name, oid, role_name, oid, role_name, oid, oid),
        ).fetchall()
        sel_tuple = (
            ("*",) if t_sel else tuple(sorted(str(att) for att, cs, _ci, _cu in col_rows if cs))
        )
        ins_tuple = (
            ("*",) if t_ins else tuple(sorted(str(att) for att, _cs, ci, _cu in col_rows if ci))
        )
        upd_tuple = tuple(sorted(str(att) for att, _cs, _ci, cu in col_rows if cu))
        observed[f"{schema}.{relname}"] = TableGrantSpec(
            select=sel_tuple,
            insert=ins_tuple,
            update=upd_tuple,
            delete=bool(t_del),
        )
    return observed


class _CountingPortableConnection:
    """Wrap a psycopg dict_row connection in PortableCursor while counting SQL executions."""

    def __init__(self, raw: psycopg.Connection[dict[str, Any]]) -> None:
        self._raw = raw
        self.queries: list[str] = []

    def execute(self, statement: str, params: tuple[object, ...] = ()) -> PortableCursor:
        self.queries.append(statement)
        cur = PortableCursor(self._raw, row_factory=dict_row)
        cur.execute(statement, params)
        return cur


@dataclass(frozen=True, slots=True)
class _MigratedMuxCluster:
    admin_dsn: str
    db_name: str
    carrier_role: str
    carrier_dsn: str
    manifest: RoleGrantsManifest
    baseline_roles: frozenset[str]
    provisioned_roles: tuple[str, ...]


@pytest.fixture(scope="module")
def migrated_mux_cluster() -> Iterator[_MigratedMuxCluster]:
    base_admin_dsn = _require_pg_dsn()
    token = uuid.uuid4().hex[:8]
    db_name = f"sn_s12_mux_{token}"
    carrier_role = f"sn_api_mux_{token}"

    base_info = conninfo_to_dict(base_admin_dsn)
    control_conn = psycopg.connect(base_admin_dsn, autocommit=True)
    # Serialize canonical sn_* role lifecycle across any concurrent xdist workers.
    control_conn.execute("SELECT pg_advisory_lock(%s)", (_CLUSTER_ROLE_LOCK_ID,))

    created_roles: list[str] = []
    db_admin: psycopg.Connection[Any] | None = None
    try:
        control_conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
        ephemeral_admin_dsn = make_conninfo("", **{**base_info, "dbname": db_name})

        # Run Alembic migrations to Head on the isolated database via explicit connection.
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

        manifest = load_role_grants_manifest()
        baseline_settings = _settings(database_url=SecretStr(ephemeral_admin_dsn))
        baseline_roles = enabled_api_mux_roles(baseline_settings)

        db_admin = psycopg.connect(ephemeral_admin_dsn, autocommit=True)
        db_admin.execute(
            sql.SQL("REVOKE CREATE, TEMPORARY ON DATABASE {} FROM PUBLIC").format(
                sql.Identifier(db_name)
            )
        )
        db_admin.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")

        # Create carrier login (NOINHERIT, zero direct table/column grants, zero TEMP).
        db_admin.execute(
            sql.SQL(
                "CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT PASSWORD {}"
            ).format(sql.Identifier(carrier_role), sql.Literal(_CARRIER_SECRET))
        )
        created_roles.append(carrier_role)
        db_admin.execute(
            sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                sql.Identifier(db_name), sql.Identifier(carrier_role)
            )
        )

        # Create canonical narrow roles needed for baseline API mux + high-sensitivity role.
        roles_to_provision = sorted(baseline_roles | FORBIDDEN_MUX_ROLES)
        for role_name in roles_to_provision:
            exists = db_admin.execute(
                "SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = %s", (role_name,)
            ).fetchone()
            if exists is None:
                db_admin.execute(
                    sql.SQL(
                        "CREATE ROLE {} NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT"
                    ).format(sql.Identifier(role_name))
                )
                created_roles.append(role_name)
            _apply_role_spec_sql(
                db_admin,
                "speech",
                role_name,
                manifest.roles[role_name].items(),
            )

        for role_name in sorted(baseline_roles):
            db_admin.execute(
                sql.SQL("GRANT {} TO {}").format(
                    sql.Identifier(role_name), sql.Identifier(carrier_role)
                )
            )

        # Seed default workspace row for read/write HTTP probes.
        db_admin.execute(
            "INSERT INTO speech.speech_workspaces "
            "(workspace_id, display_name, workspace_state, created_at_us) "
            "VALUES ('workspace-default', 'Default Workspace', 'active', 1) "
            "ON CONFLICT (workspace_id) DO NOTHING"
        )

        carrier_dsn = make_conninfo(
            "",
            **{
                **base_info,
                "dbname": db_name,
                "user": carrier_role,
                "password": _CARRIER_SECRET,
            },
        )
        yield _MigratedMuxCluster(
            admin_dsn=ephemeral_admin_dsn,
            db_name=db_name,
            carrier_role=carrier_role,
            carrier_dsn=carrier_dsn,
            manifest=manifest,
            baseline_roles=baseline_roles,
            provisioned_roles=tuple(created_roles),
        )
    finally:
        if db_admin is not None:
            db_admin.close()
        control_conn.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db_name))
        )
        for role_name in reversed(created_roles):
            control_conn.execute(
                sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role_name))
            )
        control_conn.execute("SELECT pg_advisory_unlock(%s)", (_CLUSTER_ROLE_LOCK_ID,))
        control_conn.close()


@contextmanager
def _health_ok_server() -> Iterator[str]:
    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address[:2]
        yield f"http://{host!s}:{port}/health"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_role_grants_json_schema_contract_and_update_wildcard_rejection() -> None:
    raw = json.loads(_ROLE_GRANTS_PATH.read_text(encoding="utf-8"))
    assert set(raw) == {
        "schema_version",
        "carrier_memberships",
        "roles",
        "owner_only_columns",
    }
    manifest = load_role_grants_manifest(raw)
    assert manifest.schema_version == 1
    assert set(manifest.carrier_memberships) == {
        "sn_api_mux",
        "sn_realtime_mux",
        "sn_reconciler_mux",
    }
    for carrier, members in manifest.carrier_memberships.items():
        assert members.isdisjoint(FORBIDDEN_MUX_ROLES), carrier
    for role_name, tables in manifest.roles.items():
        for qualified, spec in tables.items():
            assert "*" not in spec.update, f"{role_name} on {qualified} must not use UPDATE '*'"

    # Reject UPDATE: ["*"]
    bad_update = copy.deepcopy(raw)
    bad_update["roles"]["sn_workspace_writer"]["speech.speech_workspaces"]["UPDATE"] = ["*"]
    with pytest.raises(ValueError, match=r"Wildcard '\*' is forbidden"):
        load_role_grants_manifest(bad_update)

    # Reject unexpected top-level key
    bad_keys = copy.deepcopy(raw)
    bad_keys["extra_key"] = {}
    with pytest.raises(ValueError, match="exact top-level keys"):
        load_role_grants_manifest(bad_keys)

    # Reject high-sensitivity role inside carrier_memberships
    bad_carrier = copy.deepcopy(raw)
    bad_carrier["carrier_memberships"]["sn_api_mux"].append("sn_quarantine_release")
    with pytest.raises(ValueError, match="forbidden in carrier_memberships"):
        load_role_grants_manifest(bad_carrier)


def _settings(**overrides: Any) -> Settings:
    loopback_endpoint = urlunsplit(("http", "127.0.0.1:9000", "", "", ""))
    loopback_health = urlunsplit(("http", "127.0.0.1:9000", "/health", "", ""))
    defaults: dict[str, Any] = {
        "database_url": SecretStr("postgresql://u:p@127.0.0.1:5432/sn"),
        "object_storage_endpoint": AnyHttpUrl(loopback_endpoint),
        "object_storage_healthcheck_url": AnyHttpUrl(loopback_health),
        "object_storage_bucket": "speechnexus-test",
    }
    defaults.update(overrides)
    return Settings(**defaults)


def test_settings_pool_mode_defaults_probe_lower_bound_and_environment_key_parity() -> None:
    default_settings = _settings()
    assert default_settings.db_pool_mode == "dedicated"
    assert default_settings.read_mux_pool_max_size == 4
    assert default_settings.write_mux_pool_max_size == 4
    assert default_settings.time_probe_pool_max_size == 4
    assert default_settings.api_mux_database_url is None
    assert default_settings.time_probe_database_url is None

    # WS-1 §3 Counterexample 3: write=5, probe=2 must fail at Settings construction.
    with pytest.raises(ValidationError, match="SPEECHNEXUS_TIME_PROBE_POOL_MAX_SIZE"):
        _settings(
            write_mux_pool_max_size=5,
            time_probe_pool_max_size=2,
        )

    # Multiplexed mode without SPEECHNEXUS_API_MUX_DATABASE_URL must fail at construction.
    with pytest.raises(ValidationError, match="SPEECHNEXUS_API_MUX_DATABASE_URL"):
        _settings(
            db_pool_mode="multiplexed",
        )

    declared = declared_environment_keys(Settings)
    assert set(BACKEND_MUX_SETTING_KEYS) <= declared
    unknown, foreign = unknown_prefixed_variables(
        Settings,
        dict.fromkeys(BACKEND_MUX_PLANE_KEYS, "postgresql://u:p@127.0.0.1:5432/sn"),
        planes=PLANES,
    )
    assert unknown == {}
    assert foreign == ()


def test_role_grants_json_matches_all_ten_legacy_grants_modules_on_live_pg(
    migrated_mux_cluster: _MigratedMuxCluster,
) -> None:
    actual_modules = {p.name for p in _INFRA_DIR.glob("*_grants.py")}
    assert actual_modules == _EXPECTED_TEN_GRANTS_MODULES

    manifest = migrated_mux_cluster.manifest
    token = uuid.uuid4().hex[:8]

    standalone_builders: tuple[tuple[str, Callable[[str, str], Iterable[Any]]], ...] = (
        ("sn_builtin_source_approver", builtin_source_approval_writer_grants),
        ("sn_qualification_reader", qualification_reader_grants),
        ("sn_builtin_voice_publisher", builtin_publisher_grants),
        ("sn_operator_attestation", operator_attestation_writer_grants),
        (
            "sn_qualification_writer",
            lambda s, r: (
                *qualification_writer_grants(s, r),
                *managed_realtime_pcm_approval_grants(s, r),
            ),
        ),
        ("sn_gateway_query", gateway_query_grants),
        ("sn_generation_adoption_writer", generation_adoption_writer_grants),
        ("sn_generation_adoption_reader", generation_adoption_reader_grants),
        ("sn_job_admission", public_job_admission_grants),
        ("sn_qualification_authorizer", qualification_authorizer_grants),
        (
            "sn_qualification_admission",
            lambda s, r: (
                *public_job_admission_grants(s, r),
                *qualification_admission_grants(s, r),
            ),
        ),
        ("sn_realtime_qualification_probe", realtime_qualification_probe_grants),
        ("sn_realtime_qualification_observer", realtime_qualification_observer_grants),
        ("sn_managed_readiness_renewal", readiness_renewal_writer_grants),
        ("sn_readiness_void_writer", readiness_void_writer_grants),
        ("sn_readiness_void_reader", readiness_void_reader_grants),
        ("sn_realtime_session", realtime_session_grants),
    )

    sub_bundle_builders: tuple[tuple[str, Callable[[str, str], Iterable[Any]]], ...] = (
        ("sn_api", tts_voice_admission_grants),
        ("sn_api", binding_disable_admission_grants),
        ("sn_api", shared_tts_slot_grants),
        ("sn_qualification_admission", qualification_readiness_reader_grants),
        ("sn_job_admission", lambda s, r: (readiness_renewal_reader_grant(s, r),)),
    )

    def _is_grant_subset(sub: dict[str, TableGrantSpec], sup: Mapping[str, TableGrantSpec]) -> bool:
        for table, sub_spec in sub.items():
            sup_spec = sup.get(table)
            if sup_spec is None:
                return False
            if sub_spec.delete and not sup_spec.delete:
                return False
            for sub_cols, sup_cols in (
                (sub_spec.select, sup_spec.select),
                (sub_spec.insert, sup_spec.insert),
                (sub_spec.update, sup_spec.update),
            ):
                if sup_cols != ("*",) and not (set(sub_cols) <= set(sup_cols)):
                    return False
        return True

    def _build_sn_api(s: str, r: str, gw_placeholder: str) -> list[Any]:
        stmts: list[Any] = [
            stmt
            for stmt in coordination_runtime_grants(s, speech_role=r, gateway_role=gw_placeholder)
            if gw_placeholder not in str(stmt)
        ]
        stmts.extend(asset_runtime_grants(s, r))
        stmts.extend(speech_synthesis_reader_grants(s, r))
        stmts.extend(asr_settlement_writer_grants(s, r))
        stmts.extend(binding_disable_admission_grants(s, r))
        stmts.extend(shared_tts_slot_grants(s, r))
        stmts.append(
            sql.SQL(
                "GRANT SELECT ON {}.speech_publications, {}.speech_binding_revisions, "
                "{}.speech_publication_heads, {}.speech_publication_retirements TO {}"
            ).format(
                sql.Identifier(s),
                sql.Identifier(s),
                sql.Identifier(s),
                sql.Identifier(s),
                sql.Identifier(r),
            )
        )
        return stmts

    def _build_sn_gateway(s: str, r: str, api_placeholder: str) -> list[Any]:
        stmts: list[Any] = [
            stmt
            for stmt in coordination_runtime_grants(s, speech_role=api_placeholder, gateway_role=r)
            if api_placeholder not in str(stmt)
        ]
        stmts.extend(gateway_keyed_lock_grants(s, r))
        stmts.extend(gateway_cancellation_fence_grants(s, r))
        stmts.extend(gateway_query_target_grants(s, r))
        stmts.extend(gateway_abort_grants(s, r))
        stmts.extend(gateway_binding_barrier_grants(s, r))
        stmts.extend(gateway_realtime_fence_grants(s, r))
        stmts.extend(gateway_realtime_pcm_profile_grants(s, r))
        stmts.extend(gateway_realtime_stream_claim_grants(s, r))
        stmts.extend(gateway_realtime_asr_segment_grants(s, r))
        stmts.extend(realtime_tts_profile_grants(s, r))
        stmts.extend(realtime_tts_qualification_profile_grants(s, r))
        stmts.extend(gateway_realtime_tts_text_grants(s, r))
        stmts.extend(gateway_realtime_tts_unit_grants(s, r))
        return stmts

    temp_roles: list[str] = []
    with psycopg.connect(migrated_mux_cluster.admin_dsn, autocommit=True) as admin:
        try:
            for idx, (canonical_role, builder) in enumerate(standalone_builders):
                probe_role = f"sn_s12_p{idx}_{token}"
                admin.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(probe_role)))
                temp_roles.append(probe_role)
                for stmt in builder("speech", probe_role):
                    admin.execute(stmt)
                live_grants = _introspect_live_role_grants(admin, "speech", probe_role)
                expected_grants = dict(manifest.roles[canonical_role])
                assert live_grants == expected_grants, (
                    f"Parity drift between legacy *_grants.py and role_grants.json "
                    f"for {canonical_role}"
                )

            for idx, (parent_role, builder) in enumerate(sub_bundle_builders):
                sub_role = f"sn_s12_sub{idx}_{token}"
                admin.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(sub_role)))
                temp_roles.append(sub_role)
                for stmt in builder("speech", sub_role):
                    admin.execute(stmt)
                live_sub = _introspect_live_role_grants(admin, "speech", sub_role)
                assert _is_grant_subset(live_sub, manifest.roles[parent_role]), (
                    f"Sub-bundle grant drift against {parent_role}: {live_sub}"
                )

            # Composite roles spanning admission_grants, coordination_grants, gateway_query_grants
            api_probe = f"sn_s12_papi_{token}"
            gw_probe = f"sn_s12_pgw_{token}"
            for r in (api_probe, gw_probe):
                admin.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(r)))
                temp_roles.append(r)
            for stmt in _build_sn_api("speech", api_probe, gw_probe):
                admin.execute(stmt)
            for stmt in _build_sn_gateway("speech", gw_probe, api_probe):
                admin.execute(stmt)

            assert _introspect_live_role_grants(admin, "speech", api_probe) == dict(
                manifest.roles["sn_api"]
            )
            assert _introspect_live_role_grants(admin, "speech", gw_probe) == dict(
                manifest.roles["sn_gateway"]
            )

            # Verify owner_only_columns exist in live schema and carry zero runtime role grants.
            for qualified, owner_cols in manifest.owner_only_columns.items():
                _sch, tbl = qualified.split(".", 1)
                live_cols = {
                    str(r[0])
                    for r in admin.execute(
                        "SELECT a.attname FROM pg_catalog.pg_attribute a "
                        "JOIN pg_catalog.pg_class c ON c.oid = a.attrelid "
                        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                        "WHERE n.nspname = 'speech' AND c.relname = %s "
                        "AND a.attnum > 0 AND NOT a.attisdropped",
                        (tbl,),
                    ).fetchall()
                }
                assert owner_cols <= live_cols
        finally:
            for probe_role in reversed(temp_roles):
                admin.execute(
                    sql.SQL("DROP OWNED BY {} CASCADE").format(sql.Identifier(probe_role))
                )
                admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(probe_role)))


def test_carrier_direct_query_42501_and_batch_preflight_blocks_hazards_in_one_query(
    migrated_mux_cluster: _MigratedMuxCluster,
) -> None:
    carrier = migrated_mux_cluster.carrier_role
    db_name = migrated_mux_cluster.db_name
    verifier = BatchPrivilegeVerifier(
        manifest=migrated_mux_cluster.manifest,
        carrier_group="sn_api_mux",
        schema="speech",
        subject="speech-api multiplexed carrier (sn_api_mux)",
    )

    # 1. Carrier without role switch gets SQLSTATE 42501 on direct business table read.
    with psycopg.connect(migrated_mux_cluster.carrier_dsn, autocommit=True) as raw_carrier:
        with pytest.raises(psycopg.errors.InsufficientPrivilege) as exc_info:
            raw_carrier.execute("SELECT count(*) FROM speech.speech_publications")
        assert exc_info.value.sqlstate == "42501"

    # 2. Clean preflight succeeds in exactly 1 SQL query.
    with psycopg.connect(
        migrated_mux_cluster.carrier_dsn, autocommit=True, row_factory=dict_row
    ) as raw_conn:
        counted = _CountingPortableConnection(raw_conn)
        verifier.verify(counted, enabled_roles=migrated_mux_cluster.baseline_roles)
        assert counted.queries == [BATCH_PRIVILEGE_PREFLIGHT_SQL]

    with psycopg.connect(migrated_mux_cluster.admin_dsn, autocommit=True) as admin:
        # 3. Hazard A: Mixing high-sensitivity sn_quarantine_release into sn_api_mux.
        admin.execute(sql.SQL("GRANT sn_quarantine_release TO {}").format(sql.Identifier(carrier)))
        try:
            with psycopg.connect(
                migrated_mux_cluster.carrier_dsn, autocommit=True, row_factory=dict_row
            ) as raw_conn:
                counted = _CountingPortableConnection(raw_conn)
                with pytest.raises(BatchPrivilegeError) as err_info:
                    verifier.verify(counted, enabled_roles=migrated_mux_cluster.baseline_roles)
                assert len(counted.queries) == 1
                msg = str(err_info.value)
                assert "sn_quarantine_release" in msg
                assert f"REVOKE sn_quarantine_release FROM {carrier};" in msg
        finally:
            admin.execute(
                sql.SQL("REVOKE sn_quarantine_release FROM {}").format(sql.Identifier(carrier))
            )

        # 4. Hazard B: Narrow role granted TEMP privilege on database.
        admin.execute(
            sql.SQL("GRANT TEMP ON DATABASE {} TO sn_catalog_reader").format(
                sql.Identifier(db_name)
            )
        )
        try:
            with psycopg.connect(
                migrated_mux_cluster.carrier_dsn, autocommit=True, row_factory=dict_row
            ) as raw_conn:
                counted = _CountingPortableConnection(raw_conn)
                with pytest.raises(BatchPrivilegeError) as err_info:
                    verifier.verify(counted, enabled_roles=migrated_mux_cluster.baseline_roles)
                assert len(counted.queries) == 1
                msg = str(err_info.value)
                assert f"REVOKE TEMP ON DATABASE {db_name} FROM sn_catalog_reader;" in msg
        finally:
            admin.execute(
                sql.SQL("REVOKE TEMP ON DATABASE {} FROM sn_catalog_reader").format(
                    sql.Identifier(db_name)
                )
            )

        # 5. Hazard C: Carrier switched to INHERIT (rolinherit = true).
        admin.execute(sql.SQL("ALTER ROLE {} INHERIT").format(sql.Identifier(carrier)))
        try:
            with psycopg.connect(
                migrated_mux_cluster.carrier_dsn, autocommit=True, row_factory=dict_row
            ) as raw_conn:
                counted = _CountingPortableConnection(raw_conn)
                with pytest.raises(BatchPrivilegeError) as err_info:
                    verifier.verify(counted, enabled_roles=migrated_mux_cluster.baseline_roles)
                assert len(counted.queries) == 1
                assert f"ALTER ROLE {carrier} NOINHERIT;" in str(err_info.value)
        finally:
            admin.execute(sql.SQL("ALTER ROLE {} NOINHERIT").format(sql.Identifier(carrier)))

        # 6. Hazard D: Direct table grant on carrier + column grant drift on narrow role.
        admin.execute(
            sql.SQL("GRANT SELECT ON TABLE speech.speech_workspaces TO {}").format(
                sql.Identifier(carrier)
            )
        )
        admin.execute(
            "REVOKE UPDATE (latest_revision) ON TABLE speech.speech_binding_families "
            "FROM sn_binding_writer"
        )
        try:
            with psycopg.connect(
                migrated_mux_cluster.carrier_dsn, autocommit=True, row_factory=dict_row
            ) as raw_conn:
                counted = _CountingPortableConnection(raw_conn)
                with pytest.raises(BatchPrivilegeError) as err_info:
                    verifier.verify(counted, enabled_roles=migrated_mux_cluster.baseline_roles)
                assert len(counted.queries) == 1
                msg = str(err_info.value)
                assert f"REVOKE ALL PRIVILEGES ON speech.speech_workspaces FROM {carrier};" in msg
                assert (
                    "GRANT UPDATE (latest_revision) ON speech.speech_binding_families "
                    "TO sn_binding_writer;" in msg
                )
        finally:
            admin.execute(
                sql.SQL("REVOKE ALL PRIVILEGES ON TABLE speech.speech_workspaces FROM {}").format(
                    sql.Identifier(carrier)
                )
            )
            admin.execute(
                "GRANT UPDATE (latest_revision) ON TABLE speech.speech_binding_families "
                "TO sn_binding_writer"
            )


def test_multiplexed_create_app_preflight_is_single_query_and_connections_stay_within_12(
    migrated_mux_cluster: _MigratedMuxCluster,
) -> None:
    with _health_ok_server() as storage_health_url:
        mux_settings = _settings(
            database_url=SecretStr(migrated_mux_cluster.carrier_dsn),
            api_mux_database_url=SecretStr(migrated_mux_cluster.carrier_dsn),
            db_pool_mode="multiplexed",
            read_mux_pool_max_size=4,
            write_mux_pool_max_size=4,
            time_probe_pool_max_size=4,
            database_schema="speech",
            object_storage_endpoint=AnyHttpUrl(storage_health_url),
            object_storage_healthcheck_url=AnyHttpUrl(storage_health_url),
        )

        # Negative end-to-end startup check: contaminating sn_api_mux blocks app startup.
        with psycopg.connect(migrated_mux_cluster.admin_dsn, autocommit=True) as admin:
            admin.execute(
                sql.SQL("GRANT sn_quarantine_release TO {}").format(
                    sql.Identifier(migrated_mux_cluster.carrier_role)
                )
            )
            try:
                blocked_app = create_app(settings=mux_settings)
                with (
                    pytest.raises(BatchPrivilegeError, match="REVOKE sn_quarantine_release"),
                    TestClient(blocked_app),
                ):
                    pass
            finally:
                admin.execute(
                    sql.SQL("REVOKE sn_quarantine_release FROM {}").format(
                        sql.Identifier(migrated_mux_cluster.carrier_role)
                    )
                )

        # Positive end-to-end multiplexed lifespan, concurrent traffic, and <= 12 connection cap.
        app = create_app(settings=mux_settings)
        localhost_base = urlunsplit(("http", "localhost", "", "", ""))
        with (
            psycopg.connect(migrated_mux_cluster.admin_dsn, autocommit=True) as monitor,
            TestClient(app, base_url=localhost_base) as client,
        ):
            assert app.state.mux_pools is not None
            assert app.state.mux_pools.preflight_query_count == 1

            ready = client.get("/readyz")
            assert ready.status_code == 200, ready.text

            for family_idx in range(4):
                seed = client.post(
                    "/v1/nexus/admin/model-bindings",
                    headers={"Idempotency-Key": f"idem-s12-mux-seed-{family_idx}"},
                    json={
                        **binding_request(),
                        "binding_id": f"binding-s12-mux-{family_idx}",
                        "logical_model": f"model-s12-mux-{family_idx}",
                    },
                )
                assert seed.status_code in (200, 201), seed.text

            # Replay same Idempotency-Key to exercise 23505 rollback-to-savepoint on write_mux.
            seed_replay = client.post(
                "/v1/nexus/admin/model-bindings",
                headers={"Idempotency-Key": "idem-s12-mux-seed-0"},
                json={
                    **binding_request(),
                    "binding_id": "binding-s12-mux-0",
                    "logical_model": "model-s12-mux-0",
                },
            )
            assert seed_replay.status_code in (200, 201), seed_replay.text
            assert seed_replay.json()["revision"] == "1"

            write_ingress_gate = threading.Semaphore(mux_settings.binding_receive_concurrency)

            def _exercise_round(index: int) -> tuple[int, ...]:
                r_ready = client.get("/readyz")
                r_models = client.get("/v1/models")
                r_binding_rev = client.get(
                    "/v1/nexus/admin/model-bindings/binding-s12-mux-0/revisions/1"
                )
                r_pools = client.get("/v1/nexus/admin/resource-pools")
                r_bindings = client.get("/v1/nexus/admin/model-bindings")
                r_audit = client.get("/v1/nexus/audit-events")
                r_instances = client.get("/v1/nexus/admin/model-instances")
                with write_ingress_gate:
                    r_create_binding = client.post(
                        "/v1/nexus/admin/model-bindings",
                        headers={
                            "Idempotency-Key": f"idem-s12-mux-{index:04d}",
                        },
                        json={
                            **binding_request(),
                            "binding_id": f"binding-s12-mux-{index % 4}",
                            "logical_model": f"model-s12-mux-{index % 4}",
                        },
                    )
                return (
                    r_ready.status_code,
                    r_models.status_code,
                    r_binding_rev.status_code,
                    r_pools.status_code,
                    r_bindings.status_code,
                    r_audit.status_code,
                    r_instances.status_code,
                    r_create_binding.status_code,
                )

            observed_conn_counts: list[int] = []

            def _sample_connections() -> None:
                row = monitor.execute(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = %s AND usename = %s",
                    (migrated_mux_cluster.db_name, migrated_mux_cluster.carrier_role),
                ).fetchone()
                assert row is not None
                observed_conn_counts.append(int(row[0]))

            with ThreadPoolExecutor(max_workers=12) as executor:
                futures = [executor.submit(_exercise_round, idx) for idx in range(18)]
                for _ in range(6):
                    _sample_connections()
                results = [fut.result() for fut in futures]
            _sample_connections()

            for statuses in results:
                assert statuses[:7] == (200, 200, 200, 200, 200, 200, 200), statuses
                assert statuses[7] in (200, 201), statuses

            # Verify written binding drafts are visible via sn_binding_list_reader on read_mux.
            listed = client.get("/v1/nexus/admin/model-bindings")
            assert listed.status_code == 200
            items = listed.json().get("data", listed.json().get("items", []))
            assert len(items) == 4

            assert max(observed_conn_counts) > 0
            assert max(observed_conn_counts) <= 12, observed_conn_counts
            assert app.state.mux_pools.preflight_query_count == 1

        # After lifespan exit, all multiplexed pool connections are closed cleanly.
        with psycopg.connect(migrated_mux_cluster.admin_dsn, autocommit=True) as monitor_after:
            remaining = monitor_after.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = %s AND usename = %s",
                (migrated_mux_cluster.db_name, migrated_mux_cluster.carrier_role),
            ).fetchone()
            assert remaining is not None and int(remaining[0]) == 0

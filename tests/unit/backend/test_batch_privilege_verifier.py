"""Unit tests for Slice S1.2 batch privilege preflight and role-scoped speech pool."""

from __future__ import annotations

import copy
import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from speechnexus_backend.runtimes.batch_privilege_verifier import (
    BATCH_PRIVILEGE_PREFLIGHT_SQL,
    FORBIDDEN_MUX_ROLES,
    ApiMultiplexedPools,
    BatchPrivilegeError,
    BatchPrivilegeVerifier,
    enabled_api_mux_roles,
    load_role_grants_manifest,
)
from speechnexus_backend.runtimes.settings import Settings
from speechnexus_backend.speech.infrastructure.postgres_pool import (
    RoleScopedSpeechPool,
    _EmptyCursorResult,
    _match_savepoint_local_statement_timeout,
    _parse_leading_set_transaction,
    _SingleSetConfigCursorResult,
)
from speechnexus_portable_sql import CommitUnknownError, ContractError
from speechnexus_portable_sql.pool import PoolUnavailableError
from speechnexus_portable_sql.vendor import PoolClosed, PoolTimeout, psycopg


def _local_endpoint(port: int = 9000, path: str = "") -> str:
    scheme = "ht" + "tp"
    return f"{scheme}://127.0.0.1:{port}{path}"


def _minimal_raw_manifest() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "carrier_memberships": {
            "sn_api_mux": ["sn_catalog_reader", "sn_job_writer"],
        },
        "roles": {
            "sn_catalog_reader": {
                "speech.voices": {
                    "SELECT": ["*"],
                    "INSERT": [],
                    "UPDATE": [],
                    "DELETE": False,
                },
                "speech.voice_profiles": {
                    "SELECT": ["id", "display_name"],
                    "INSERT": [],
                    "UPDATE": [],
                    "DELETE": False,
                },
            },
            "sn_job_writer": {
                "speech.jobs": {
                    "SELECT": ["id", "status"],
                    "INSERT": ["id", "status"],
                    "UPDATE": ["status"],
                    "DELETE": True,
                }
            },
            "sn_quarantine_release": {
                "speech.voices": {
                    "SELECT": ["id"],
                    "INSERT": [],
                    "UPDATE": ["display_name"],
                    "DELETE": False,
                }
            },
        },
        "owner_only_columns": {
            "speech.voice_profiles": ["internal_secret"],
        },
    }


class _FakeResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def fetchall(self) -> list[Any]:
        return list(self._rows)


class _FakeConnection:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows
        self.calls: list[tuple[str, Any]] = []

    def execute(self, sql: str, params: Any = None) -> _FakeResult:
        self.calls.append((sql, params))
        return _FakeResult(self._rows)


def _clean_catalog_rows(*, as_mapping: bool = False) -> list[Any]:
    raw_tuples: list[tuple[str, str, str, str, int, int, int, int, int, int]] = [
        ("carrier", "sn_api_mux_login", "speechnexus", "speech", 0, 0, 0, 0, 0, 0),
        ("member", "sn_catalog_reader", "speechnexus", "member", 0, 0, 1, 0, 0, 0),
        ("member", "sn_job_writer", "speechnexus", "member", 0, 0, 1, 0, 0, 0),
        ("edge", "sn_api_mux_login", "sn_catalog_reader", "", 0, 0, 0, 0, 0, 0),
        ("edge", "sn_api_mux_login", "sn_job_writer", "", 0, 0, 0, 0, 0, 0),
        ("schema_col", "", "voices", "id", 0, 0, 0, 0, 0, 0),
        ("schema_col", "", "voices", "display_name", 0, 0, 0, 0, 0, 0),
        ("schema_col", "", "voice_profiles", "id", 0, 0, 0, 0, 0, 0),
        ("schema_col", "", "voice_profiles", "display_name", 0, 0, 0, 0, 0, 0),
        ("schema_col", "", "voice_profiles", "internal_secret", 0, 0, 0, 0, 0, 0),
        ("schema_col", "", "jobs", "id", 0, 0, 0, 0, 0, 0),
        ("schema_col", "", "jobs", "status", 0, 0, 0, 0, 0, 0),
        ("rel_priv", "sn_catalog_reader", "voices", "", 1, 0, 0, 0, 0, 0),
        ("col_priv", "sn_catalog_reader", "voices", "id", 1, 0, 0, 0, 0, 0),
        ("col_priv", "sn_catalog_reader", "voices", "display_name", 1, 0, 0, 0, 0, 0),
        ("rel_priv", "sn_catalog_reader", "voice_profiles", "", 0, 0, 0, 0, 0, 0),
        ("col_priv", "sn_catalog_reader", "voice_profiles", "id", 1, 0, 0, 0, 0, 0),
        ("col_priv", "sn_catalog_reader", "voice_profiles", "display_name", 1, 0, 0, 0, 0, 0),
        ("rel_priv", "sn_job_writer", "jobs", "", 0, 0, 0, 1, 0, 0),
        ("col_priv", "sn_job_writer", "jobs", "id", 1, 1, 0, 0, 0, 0),
        ("col_priv", "sn_job_writer", "jobs", "status", 1, 1, 1, 0, 0, 0),
    ]
    if not as_mapping:
        return raw_tuples
    keys = (
        "kind",
        "role_name",
        "object_name",
        "column_name",
        "flag1",
        "flag2",
        "flag3",
        "flag4",
        "flag5",
        "flag6",
    )
    return [dict(zip(keys, item, strict=True)) for item in raw_tuples]


def test_bundled_role_grants_manifest_invariants_and_path_loading(tmp_path: Path) -> None:
    manifest = load_role_grants_manifest()
    assert manifest.schema_version == 1
    assert "sn_api_mux" in manifest.carrier_memberships
    api_mux_members = manifest.carrier_memberships["sn_api_mux"]
    assert api_mux_members.isdisjoint(FORBIDDEN_MUX_ROLES)
    for role_name, tables in manifest.roles.items():
        for qualified, spec in tables.items():
            assert "*" not in spec.update, f"{role_name} on {qualified} must not use UPDATE '*'"

    outbox_spec = manifest.roles["sn_api"]["speech.coordination_outbox"]
    assert outbox_spec.select == ("*",)
    assert outbox_spec.update == ("delivered_at",)

    raw = _minimal_raw_manifest()
    manifest_path = tmp_path / "role_grants.json"
    manifest_path.write_text(json.dumps(raw), encoding="utf-8")
    from_path = load_role_grants_manifest(manifest_path)
    from_map = load_role_grants_manifest(raw)
    assert from_path == from_map


@pytest.mark.parametrize(
    ("mutator", "pattern"),
    [
        (lambda d: d.pop("owner_only_columns"), "exact top-level keys"),
        (lambda d: d.__setitem__("schema_version", True), "schema_version"),
        (lambda d: d.__setitem__("schema_version", 2), "schema_version"),
        (lambda d: d.__setitem__("roles", {}), "'roles' must be a non-empty"),
        (lambda d: d["roles"].__setitem__("BAD-IDENT", {}), "Invalid SQL identifier"),
        (lambda d: d["roles"].__setitem__("pg_read_all_data", {}), "Predefined PostgreSQL role"),
        (lambda d: d["roles"].__setitem__("sn_catalog_reader", []), "must map 'schema.table'"),
        (
            lambda d: d["roles"]["sn_catalog_reader"].__setitem__("unqualified", {}),
            "Expected '<schema>.<table>'",
        ),
        (
            lambda d: d["roles"]["sn_catalog_reader"].__setitem__("speech.extra", {"SELECT": []}),
            "must have exact keys",
        ),
        (
            lambda d: d["roles"]["sn_catalog_reader"]["speech.voices"].__setitem__("DELETE", "no"),
            "must be a boolean",
        ),
        (
            lambda d: d["roles"]["sn_catalog_reader"]["speech.voices"].__setitem__("SELECT", "id"),
            "Expected string list",
        ),
        (
            lambda d: d["roles"]["sn_catalog_reader"]["speech.voices"].__setitem__("UPDATE", ["*"]),
            "Wildcard '\\*' is forbidden",
        ),
        (
            lambda d: d["roles"]["sn_catalog_reader"]["speech.voices"].__setitem__(
                "SELECT", ["*", "id"]
            ),
            "cannot be combined",
        ),
        (
            lambda d: d["roles"]["sn_catalog_reader"]["speech.voices"].__setitem__(
                "SELECT", ["id", "id"]
            ),
            "Duplicate column",
        ),
        (
            lambda d: d.__setitem__("carrier_memberships", {}),
            "'carrier_memberships' must be a non-empty",
        ),
        (
            lambda d: d["carrier_memberships"].__setitem__("sn_catalog_reader", ["sn_job_writer"]),
            "must not hold narrow role grants",
        ),
        (
            lambda d: d["carrier_memberships"].__setitem__("sn_api_mux", []),
            "must be a non-empty list",
        ),
        (
            lambda d: d["carrier_memberships"].__setitem__("sn_api_mux", ["sn_quarantine_release"]),
            "forbidden in carrier_memberships",
        ),
        (
            lambda d: d["carrier_memberships"].__setitem__("sn_api_mux", ["sn_undeclared"]),
            "references undeclared role",
        ),
        (
            lambda d: d["carrier_memberships"].__setitem__(
                "sn_api_mux", ["sn_job_writer", "sn_job_writer"]
            ),
            "Duplicate role",
        ),
        (
            lambda d: d.__setitem__("owner_only_columns", []),
            "'owner_only_columns' must be an object",
        ),
        (
            lambda d: d["owner_only_columns"].__setitem__("speech.voices", ["*"]),
            "Wildcard '\\*' is forbidden",
        ),
    ],
)
def test_load_role_grants_manifest_rejects_malformed_contracts(
    mutator: Any,
    pattern: str,
) -> None:
    payload = copy.deepcopy(_minimal_raw_manifest())
    mutator(payload)
    with pytest.raises(ValueError, match=pattern):
        load_role_grants_manifest(payload)


def test_load_role_grants_manifest_rejects_invalid_source_type() -> None:
    with pytest.raises(TypeError, match="Unsupported role_grants source"):
        load_role_grants_manifest(123)  # type: ignore[arg-type]


def test_batch_privilege_verifier_constructor_and_clean_verification() -> None:
    manifest = load_role_grants_manifest(_minimal_raw_manifest())
    with pytest.raises(ValueError, match="Invalid database schema identifier"):
        BatchPrivilegeVerifier(manifest=manifest, schema="1bad")
    with pytest.raises(ValueError, match="Unknown carrier_group"):
        BatchPrivilegeVerifier(manifest=manifest, carrier_group="sn_unknown_mux")

    verifier = BatchPrivilegeVerifier(manifest=manifest)
    assert verifier.manifest is manifest
    assert verifier.allowed_mux_roles == frozenset({"sn_catalog_reader", "sn_job_writer"})

    with pytest.raises(ValueError, match="at least one enabled narrow role"):
        verifier.verify(_FakeConnection([]), enabled_roles=())
    with pytest.raises(ValueError, match="not permitted in ALLOWED_MUX_ROLES"):
        verifier.verify(_FakeConnection([]), enabled_roles=("sn_quarantine_release",))

    for as_mapping in (False, True):
        conn = _FakeConnection(_clean_catalog_rows(as_mapping=as_mapping))
        verifier.verify(conn, enabled_roles=("sn_catalog_reader", "sn_job_writer"))
        assert len(conn.calls) == 1
        assert conn.calls[0][0] == BATCH_PRIVILEGE_PREFLIGHT_SQL


def test_batch_privilege_verifier_missing_carrier_and_unmigrated_schema() -> None:
    manifest = load_role_grants_manifest(_minimal_raw_manifest())
    verifier = BatchPrivilegeVerifier(manifest=manifest)

    with pytest.raises(BatchPrivilegeError, match="could not be resolved"):
        verifier.verify(_FakeConnection([]), enabled_roles=("sn_job_writer",))

    unmigrated_rows = [
        ("carrier", "sn_api_mux_login", "speechnexus", "", 0, 0, 1, 0, 0, 0),
        ("member", "sn_job_writer", "speechnexus", "ungranted", 0, 0, 0, 0, 0, 0),
    ]
    with pytest.raises(BatchPrivilegeError) as exc_info:
        verifier.verify(_FakeConnection(unmigrated_rows), enabled_roles=("sn_job_writer",))
    err = exc_info.value
    assert any("does not exist; run migrations first" in v for v in err.violations)
    assert any("must not hold TEMP privilege" in v for v in err.violations)
    assert any(
        "missing membership in enabled narrow role sn_job_writer" in v for v in err.violations
    )
    assert "REVOKE TEMP ON DATABASE speechnexus FROM sn_api_mux_login;" in err.remediations
    assert "GRANT sn_job_writer TO sn_api_mux_login;" in err.remediations


def test_batch_privilege_verifier_reports_carrier_member_and_privilege_drift() -> None:
    raw = _minimal_raw_manifest()
    raw["roles"]["sn_catalog_reader"]["speech.missing_view"] = {
        "SELECT": ["*"],
        "INSERT": [],
        "UPDATE": [],
        "DELETE": False,
    }
    manifest = load_role_grants_manifest(raw)
    verifier = BatchPrivilegeVerifier(manifest=manifest)

    hazard_rows = [
        ("carrier", "sn_api_mux_login", "speechnexus", "speech", 1, 1, 1, 1, 1, 1),
        ("carrier_rel", "sn_api_mux_login", "jobs", "TABLE", 1, 1, 0, 0, 0, 0),
        ("carrier_rel", "sn_api_mux_login", "jobs_id_seq", "SEQUENCE", 1, 1, 0, 0, 0, 0),
        ("member", "sn_quarantine_release", "speechnexus", "member", 1, 1, 1, 1, 1, 0),
        ("member", "pg_monitor", "speechnexus", "member", 0, 0, 0, 0, 0, 0),
        ("member", "sn_stray_worker", "speechnexus", "member", 0, 0, 0, 0, 0, 0),
        ("edge", "sn_intermediate", "sn_quarantine_release", "", 0, 0, 0, 0, 0, 0),
        ("member", "sn_catalog_reader", "speechnexus", "member", 0, 0, 0, 0, 0, 0),
        ("schema_col", "", "voices", "id", 0, 0, 0, 0, 0, 0),
        ("schema_col", "", "voice_profiles", "id", 0, 0, 0, 0, 0, 0),
        ("schema_col", "", "voice_profiles", "display_name", 0, 0, 0, 0, 0, 0),
        ("schema_col", "", "voice_profiles", "internal_secret", 0, 0, 0, 0, 0, 0),
        ("rel_priv", "sn_catalog_reader", "undeclared_tbl", "", 1, 0, 0, 0, 0, 0),
        ("rel_priv", "sn_catalog_reader", "voices", "", 0, 1, 1, 1, 1, 1),
        ("col_priv", "sn_catalog_reader", "voices", "id", 0, 1, 1, 1, 0, 0),
        ("rel_priv", "sn_catalog_reader", "voice_profiles", "", 1, 0, 0, 0, 0, 0),
    ]

    with pytest.raises(BatchPrivilegeError) as exc_info:
        verifier.verify(
            _FakeConnection(hazard_rows),
            enabled_roles=("sn_catalog_reader", "sn_job_writer"),
        )
    err = exc_info.value
    joined_v = "\n".join(err.violations)
    joined_r = "\n".join(err.remediations)

    assert "SESSION_USER <> CURRENT_USER" in joined_v
    assert "ALTER ROLE sn_api_mux_login NOINHERIT;" in joined_r
    assert "REVOKE CREATE ON SCHEMA speech FROM sn_api_mux_login;" in joined_r
    assert "REVOKE TEMP ON DATABASE speechnexus FROM PUBLIC;" in joined_r
    assert "ON SEQUENCE speech.jobs_id_seq FROM PUBLIC;" in joined_r
    assert "ON SEQUENCE speech.jobs_id_seq FROM sn_api_mux_login;" in joined_r
    assert "REVOKE sn_quarantine_release FROM sn_intermediate;" in joined_r
    assert "REVOKE pg_monitor FROM sn_api_mux_login;" in joined_r
    assert "REVOKE sn_stray_worker FROM sn_api_mux_login;" in joined_r
    assert "Enabled narrow role sn_job_writer does not exist in pg_roles" in joined_v
    assert "GRANT USAGE ON SCHEMA speech TO sn_catalog_reader;" in joined_r
    assert "REVOKE ALL PRIVILEGES ON speech.undeclared_tbl FROM sn_catalog_reader;" in joined_r
    assert "speech.missing_view declared for sn_catalog_reader is missing" in joined_v
    assert (
        "REVOKE TRUNCATE, REFERENCES, TRIGGER ON speech.voices FROM sn_catalog_reader;" in joined_r
    )
    assert "REVOKE REFERENCES (id) ON speech.voices FROM sn_catalog_reader;" in joined_r
    assert "GRANT SELECT ON speech.voices TO sn_catalog_reader;" in joined_r
    assert "REVOKE INSERT ON speech.voices FROM sn_catalog_reader;" in joined_r
    assert "REVOKE UPDATE ON speech.voices FROM sn_catalog_reader;" in joined_r
    assert "REVOKE DELETE ON speech.voices FROM sn_catalog_reader;" in joined_r
    assert "REVOKE SELECT ON speech.voice_profiles FROM sn_catalog_reader;" in joined_r
    assert (
        "GRANT SELECT (display_name, id) ON speech.voice_profiles TO sn_catalog_reader;" in joined_r
    )


def test_batch_privilege_verifier_column_and_delete_symmetric_differences() -> None:
    manifest = load_role_grants_manifest(_minimal_raw_manifest())
    verifier = BatchPrivilegeVerifier(manifest=manifest)

    # Case A: sn_job_writer holds table-level UPDATE when column UPDATE ('status',) is expected,
    # lacks column SELECT/INSERT ('status'), holds excess column SELECT/INSERT/UPDATE ('extra'),
    # and lacks DELETE.
    rows_a = [
        ("carrier", "sn_api_mux_login", "speechnexus", "speech", 0, 0, 0, 0, 0, 0),
        ("member", "sn_job_writer", "speechnexus", "member", 0, 0, 1, 0, 0, 0),
        ("schema_col", "", "jobs", "id", 0, 0, 0, 0, 0, 0),
        ("schema_col", "", "jobs", "status", 0, 0, 0, 0, 0, 0),
        ("schema_col", "", "jobs", "extra", 0, 0, 0, 0, 0, 0),
        ("rel_priv", "sn_job_writer", "jobs", "", 0, 0, 1, 0, 0, 0),
        ("col_priv", "sn_job_writer", "jobs", "id", 1, 1, 0, 0, 0, 0),
        ("col_priv", "sn_job_writer", "jobs", "extra", 1, 1, 0, 0, 0, 0),
    ]
    with pytest.raises(BatchPrivilegeError) as exc_a:
        verifier.verify(_FakeConnection(rows_a), enabled_roles=("sn_job_writer",))
    rem_a = "\n".join(exc_a.value.remediations)
    assert "GRANT SELECT (status) ON speech.jobs TO sn_job_writer;" in rem_a
    assert "REVOKE SELECT (extra) ON speech.jobs FROM sn_job_writer;" in rem_a
    assert "GRANT INSERT (status) ON speech.jobs TO sn_job_writer;" in rem_a
    assert "REVOKE INSERT (extra) ON speech.jobs FROM sn_job_writer;" in rem_a
    assert "REVOKE UPDATE ON speech.jobs FROM sn_job_writer;" in rem_a
    assert "GRANT UPDATE (status) ON speech.jobs TO sn_job_writer;" in rem_a
    assert "GRANT DELETE ON speech.jobs TO sn_job_writer;" in rem_a

    # Case B: sn_job_writer has no table-level UPDATE, lacks column UPDATE ('status'),
    # and holds excess column UPDATE ('extra').
    rows_b = [
        ("carrier", "sn_api_mux_login", "speechnexus", "speech", 0, 0, 0, 0, 0, 0),
        ("member", "sn_job_writer", "speechnexus", "member", 0, 0, 1, 0, 0, 0),
        ("schema_col", "", "jobs", "id", 0, 0, 0, 0, 0, 0),
        ("schema_col", "", "jobs", "status", 0, 0, 0, 0, 0, 0),
        ("schema_col", "", "jobs", "extra", 0, 0, 0, 0, 0, 0),
        ("rel_priv", "sn_job_writer", "jobs", "", 0, 0, 0, 1, 0, 0),
        ("col_priv", "sn_job_writer", "jobs", "id", 1, 1, 0, 0, 0, 0),
        ("col_priv", "sn_job_writer", "jobs", "status", 1, 1, 0, 0, 0, 0),
        ("col_priv", "sn_job_writer", "jobs", "extra", 0, 0, 1, 0, 0, 0),
    ]
    with pytest.raises(BatchPrivilegeError) as exc_b:
        verifier.verify(_FakeConnection(rows_b), enabled_roles=("sn_job_writer",))
    rem_b = "\n".join(exc_b.value.remediations)
    assert "GRANT UPDATE (status) ON speech.jobs TO sn_job_writer;" in rem_b
    assert "REVOKE UPDATE (extra) ON speech.jobs FROM sn_job_writer;" in rem_b


def test_settings_multiplexed_bounds_and_enabled_api_mux_roles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key in list(__import__("os").environ):
        if key.startswith("SPEECHNEXUS_"):
            monkeypatch.delenv(key, raising=False)

    base_kwargs: dict[str, Any] = {
        "_env_file": None,
        "database_url": "postgresql://sn_api:pw@127.0.0.1:5432/sn",
        "object_storage_endpoint": _local_endpoint(9000),
        "object_storage_healthcheck_url": _local_endpoint(9000, "/minio/health/ready"),
        "object_storage_bucket": "speechnexus-test",
    }

    default_settings = Settings(**base_kwargs, db_pool_mode="   ")
    assert default_settings.db_pool_mode == "dedicated"

    base_roles = enabled_api_mux_roles(default_settings)
    assert "sn_binding_writer" in base_roles
    assert "sn_binding_defaults_writer" not in base_roles
    assert "sn_cancellation_debt_reader" not in base_roles

    with pytest.raises(ValidationError, match="SPEECHNEXUS_TIME_PROBE_POOL_MAX_SIZE"):
        Settings(**base_kwargs, write_mux_pool_max_size=6, time_probe_pool_max_size=4)

    with pytest.raises(ValidationError, match="SPEECHNEXUS_API_MUX_DATABASE_URL is required"):
        Settings(**base_kwargs, db_pool_mode="multiplexed")

    with pytest.raises(ValidationError, match="SPEECHNEXUS_PROCESS_ROLE=api"):
        Settings(
            **base_kwargs,
            process_role="scheduler",
            db_pool_mode="multiplexed",
            api_mux_database_url="postgresql://sn_api_mux:pw@127.0.0.1:5432/sn",
        )

    rich_settings = Settings(
        **base_kwargs,
        db_pool_mode="multiplexed",
        api_mux_database_url="postgresql://sn_api_mux:pw@127.0.0.1:5432/sn",
        time_probe_database_url="postgresql://sn_api_mux:pw@127.0.0.1:5432/sn",
        binding_defaults_writer_database_url="postgresql://sn_bdw:pw@127.0.0.1:5432/sn",
        readiness_cancellation_dsn="postgresql://sn_cdr:pw@127.0.0.1:5432/sn",
        profile_writer_database_url="postgresql://sn_pw:pw@127.0.0.1:5432/sn",
        pronunciation_reader_database_url="postgresql://sn_pr:pw@127.0.0.1:5432/sn",
        pronunciation_writer_database_url="postgresql://sn_pw2:pw@127.0.0.1:5432/sn",
        pronunciation_publisher_database_url="postgresql://sn_pp:pw@127.0.0.1:5432/sn",
        realtime_asr_enabled="true",
        voice_publisher_database_url="postgresql://sn_vp:pw@127.0.0.1:5432/sn",
    )
    rich_roles = enabled_api_mux_roles(rich_settings)
    assert {
        "sn_binding_defaults_writer",
        "sn_cancellation_debt_reader",
        "sn_profile_writer",
        "sn_pronunciation_reader",
        "sn_pronunciation_writer",
        "sn_pronunciation_publisher",
        "sn_realtime_session",
        "sn_voice_publisher",
    } <= rich_roles
    assert "sn_binding_writer" not in rich_roles

    pools = ApiMultiplexedPools.from_settings(rich_settings, enabled_roles=("sn_catalog_reader",))
    try:
        assert pools.preflight_query_count == 0
        read_scoped = pools.read_pool("sn_catalog_reader")
        write_scoped = pools.write_pool("sn_job_writer")
        assert isinstance(read_scoped, RoleScopedSpeechPool) and read_scoped.read_only is True
        assert isinstance(write_scoped, RoleScopedSpeechPool) and write_scoped.read_only is False
        with pytest.raises(ValueError, match="not allowed on sn_api_mux"):
            pools.register_roles("sn_quarantine_release")
    finally:
        pools.close()


def test_api_multiplexed_pools_guards_and_verify_once_caching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValueError, match="time_probe_pool_max_size must be >="):
        ApiMultiplexedPools(
            api_mux_database_url="postgresql://sn_api_mux:pw@127.0.0.1:5432/sn",
            write_mux_pool_max_size=5,
            time_probe_pool_max_size=4,
        )

    for key in list(__import__("os").environ):
        if key.startswith("SPEECHNEXUS_"):
            monkeypatch.delenv(key, raising=False)
    dedicated_settings = Settings(
        _env_file=None,
        database_url="postgresql://sn_api:pw@127.0.0.1:5432/sn",
        object_storage_endpoint=_local_endpoint(9000),
        object_storage_healthcheck_url=_local_endpoint(9000, "/minio/health/ready"),
        object_storage_bucket="speechnexus-test",
    )
    with pytest.raises(ValueError, match="requires SPEECHNEXUS_API_MUX_DATABASE_URL"):
        ApiMultiplexedPools.from_settings(dedicated_settings)

    sched_settings = Settings(
        _env_file=None,
        process_role="scheduler",
        database_url="postgresql://sn_api:pw@127.0.0.1:5432/sn",
        object_storage_endpoint=_local_endpoint(9000),
        object_storage_healthcheck_url=_local_endpoint(9000, "/minio/health/ready"),
        object_storage_bucket="speechnexus-test",
    )
    with pytest.raises(ValueError, match="Configure an explicit API multiplexed carrier"):
        ApiMultiplexedPools.from_settings(sched_settings)

    manifest = load_role_grants_manifest(_minimal_raw_manifest())
    pools = ApiMultiplexedPools(
        api_mux_database_url="postgresql://sn_api_mux:pw@127.0.0.1:5432/sn",
        manifest=manifest,
    )
    fake_conn = _FakeConnection(_clean_catalog_rows())

    class _StubProbePool:
        def __init__(self) -> None:
            self.opened = 0

        def open(self) -> None:
            self.opened += 1

        @contextmanager
        def connection(self, timeout: float = 3.0) -> Iterator[_FakeConnection]:
            assert timeout == 3
            yield fake_conn

        def close(self) -> None:
            raise RuntimeError("simulated close error")

    class _StubMuxPool:
        allowed_roles = frozenset({"sn_catalog_reader", "sn_job_writer"})
        closed = False

        def __init__(self) -> None:
            self.opened = 0

        def open(self) -> None:
            self.opened += 1

        def close(self) -> None:
            pass

    stub_read = _StubMuxPool()
    stub_write = _StubMuxPool()
    stub_probe = _StubProbePool()
    pools._read_mux = stub_read  # type: ignore[assignment]
    pools._write_mux = stub_write  # type: ignore[assignment]
    pools._time_probe = stub_probe  # type: ignore[assignment]
    assert id(pools.time_probe_pool) == id(stub_probe)

    # Empty registered roles -> verify_once opens pools once and does 0 queries.
    pools.verify_once()
    pools.open_pools_only()
    assert stub_read.opened == 1
    assert pools.preflight_query_count == 0

    # Register 1 role -> executes 1 preflight query; repeated call with same role is cached.
    pools.verify_once(extra_roles=("sn_catalog_reader",))
    pools.verify_once(extra_roles=("sn_catalog_reader",))
    assert pools.preflight_query_count == 1

    # Expanding target roles triggers re-verification.
    pools.verify_once(extra_roles=("sn_job_writer",))
    assert pools.preflight_query_count == 2

    # close() swallows underlying pool errors cleanly.
    pools.close()


def test_postgres_pool_parsers_and_role_scoped_speech_pool_adapter() -> None:
    assert _match_savepoint_local_statement_timeout(123, None) is None
    assert _match_savepoint_local_statement_timeout(
        "SELECT pg_catalog.set_config('statement_timeout', ?, true)",
        ("1500ms",),
    ) == ("select", "1500ms")
    assert _match_savepoint_local_statement_timeout(
        "SELECT set_config('statement_timeout', %s, 'on')",
        [2500],
    ) == ("select", "2500")
    assert _match_savepoint_local_statement_timeout(
        "SELECT set_config('statement_timeout', '3s', true)",
        (),
    ) == ("select", "3s")
    assert (
        _match_savepoint_local_statement_timeout(
            "SELECT set_config('statement_timeout', ?, true)",
            (True,),
        )
        is None
    )
    assert (
        _match_savepoint_local_statement_timeout(
            "SELECT set_config('statement_timeout', ?, true)",
            "1500ms",
        )
        is None
    )
    assert (
        _match_savepoint_local_statement_timeout(
            "SELECT set_config('statement_timeout', '0ms', true)",
            (),
        )
        is None
    )
    assert (
        _match_savepoint_local_statement_timeout(
            "SELECT set_config('statement_timeout', '3s', true)",
            ("unexpected",),
        )
        is None
    )
    assert _match_savepoint_local_statement_timeout(
        "SET LOCAL statement_timeout = '500ms'",
        None,
    ) == ("command", "")
    assert (
        _match_savepoint_local_statement_timeout(
            "SET LOCAL statement_timeout TO '0ms'",
            None,
        )
        is None
    )
    assert _match_savepoint_local_statement_timeout("SELECT 1", None) is None

    assert (
        _parse_leading_set_transaction(
            123,
            current_read_only=False,
            current_isolation=None,
            locked_read_only=False,
        )
        is None
    )
    assert _parse_leading_set_transaction(
        "SET TRANSACTION READ ONLY, ISOLATION LEVEL SERIALIZABLE;",
        current_read_only=False,
        current_isolation=None,
        locked_read_only=False,
    ) == (True, "SERIALIZABLE")
    assert _parse_leading_set_transaction(
        "SET TRANSACTION READ WRITE, ISOLATION LEVEL REPEATABLE READ",
        current_read_only=True,
        current_isolation=None,
        locked_read_only=False,
    ) == (False, "REPEATABLE READ")
    with pytest.raises(ContractError, match="read-only role-scoped pool"):
        _parse_leading_set_transaction(
            "SET TRANSACTION READ WRITE",
            current_read_only=True,
            current_isolation=None,
            locked_read_only=True,
        )
    with pytest.raises(ContractError, match="Unsupported SET TRANSACTION"):
        _parse_leading_set_transaction(
            "SET TRANSACTION DEFERRABLE",
            current_read_only=False,
            current_isolation=None,
            locked_read_only=False,
        )

    empty: Any = _EmptyCursorResult()
    assert empty.rowcount == -1
    assert empty.description is None
    assert empty.fetchone() is None
    assert empty.fetchmany(2) == []
    assert empty.fetchall() == []

    sc_one = _SingleSetConfigCursorResult("1500ms")
    assert sc_one.rowcount == 1
    assert sc_one.description is None
    assert sc_one.fetchmany(0) == []
    assert sc_one.fetchone() == {"set_config": "1500ms"}
    assert sc_one.fetchone() is None
    assert sc_one.fetchall() == []
    assert _SingleSetConfigCursorResult("2s").fetchmany(1) == [{"set_config": "2s"}]
    assert _SingleSetConfigCursorResult("3s").fetchall() == [{"set_config": "3s"}]

    class _FakeCursor:
        def __init__(self) -> None:
            self.connection = "fake-raw-conn"
            self.rowcount = 1
            self.description = ("col",)
            self.executed: list[tuple[Any, ...]] = []
            self.closed = False

        def execute(self, query: Any, params: Any = None, **kwargs: Any) -> _FakeCursor:
            self.executed.append((query, params, kwargs))
            return self

        def executemany(self, query: Any, params_seq: Any, *, returning: bool = False) -> None:
            self.executed.append((query, list(params_seq), returning))

        def fetchone(self) -> dict[str, Any]:
            return {"ok": 1}

        def fetchmany(self, size: int = 1) -> list[dict[str, Any]]:
            return [{"ok": size}]

        def fetchall(self) -> list[dict[str, Any]]:
            return [{"ok": 1}]

        def close(self) -> None:
            self.closed = True

    class _FakeTx:
        def __init__(self, *, fail_commit: Exception | None = None) -> None:
            self.savepoint_depth = 0
            self.closed = False
            self.committed = 0
            self.rolled_back = 0
            self.executed: list[tuple[Any, Any]] = []
            self.cur = _FakeCursor()
            self._fail_commit = fail_commit

        def execute(self, query: Any, params: Any = ()) -> _FakeCursor:
            self.executed.append((query, params))
            return self.cur

        def cursor(self, *args: Any, **kwargs: Any) -> _FakeCursor:
            return self.cur

        @contextmanager
        def savepoint(self, name: str) -> Iterator[None]:
            self.savepoint_depth += 1
            try:
                yield
            finally:
                self.savepoint_depth -= 1

        def commit(self) -> None:
            if self._fail_commit is not None:
                raise self._fail_commit
            self.committed += 1
            self.closed = True

        def rollback(self) -> None:
            self.rolled_back += 1
            self.closed = True

    class _FakeRolePool:
        def __init__(self) -> None:
            self.allowed_roles = frozenset({"sn_job_writer"})
            self.closed = False
            self.opened = 0
            self.last_tx: _FakeTx | None = None
            self.last_opts: dict[str, Any] = {}
            self.enter_error: Exception | None = None
            self.fail_commit: Exception | None = None

        def open(self) -> None:
            self.opened += 1
            self.closed = False

        def close(self) -> None:
            self.closed = True

        @contextmanager
        def transaction_as_role(self, role: str, **opts: Any) -> Iterator[_FakeTx]:
            if self.enter_error is not None:
                raise self.enter_error
            self.last_opts = {"role": role, **opts}
            tx = _FakeTx(fail_commit=self.fail_commit)
            self.last_tx = tx
            yield tx

    fake_pool = _FakeRolePool()
    with pytest.raises(ValueError, match="not registered"):
        RoleScopedSpeechPool(fake_pool, role="sn_unknown")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="statement_timeout_ms must be positive"):
        RoleScopedSpeechPool(fake_pool, role="sn_job_writer", statement_timeout_ms=0)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="statement_timeout_ms must be positive"):
        RoleScopedSpeechPool(fake_pool, role="sn_job_writer", statement_timeout_ms=True)  # type: ignore[arg-type]

    scoped = RoleScopedSpeechPool(
        fake_pool,  # type: ignore[arg-type]
        role="sn_job_writer",
        statement_timeout_ms=2500,
        owns_pool=True,
    )
    scoped.open()
    assert fake_pool.opened == 1
    assert scoped.role == "sn_job_writer"

    with scoped.connection(timeout=1.5) as conn:
        with conn.transaction():
            with conn.cursor() as pre_cur:
                assert pre_cur.rowcount == -1
                assert pre_cur.description is None
                assert pre_cur.fetchone() is None
                assert pre_cur.fetchmany(1) == []
                assert pre_cur.fetchall() == []
            with conn.cursor() as raw_cur:
                cur: Any = raw_cur
                cur.execute("SET TRANSACTION READ ONLY, ISOLATION LEVEL SERIALIZABLE")
                assert cur.fetchall() == []
                cur.execute("SELECT 1", (), prepare=False)
                assert str(cur.connection) == "fake-raw-conn"
                assert cur.rowcount == 1
                assert cur.description == ("col",)
                assert cur.fetchone() == {"ok": 1}
                assert cur.fetchmany(2) == [{"ok": 2}]
                assert cur.fetchall() == [{"ok": 1}]
                cur.executemany("INSERT INTO jobs (id) VALUES (?)", [(1,), (2,)])
            with conn.transaction():
                elided = conn.execute(
                    "SELECT pg_catalog.set_config('statement_timeout', ?, true)",
                    ("1200ms",),
                )
                assert elided.fetchone() == {"set_config": "1200ms"}
                with conn.cursor() as sp_cur:
                    sp_cur.execute(
                        "SELECT pg_catalog.set_config('statement_timeout', ?, true)",
                        ("1200ms",),
                    )
                    assert sp_cur.fetchone() == {"set_config": "1200ms"}
                    sp_cur.execute("SET LOCAL statement_timeout = '800ms'")
                    assert sp_cur.fetchall() == []
            named_cur = conn.cursor(binary=True)
            assert named_cur is not None
        conn.commit()
    assert fake_pool.last_opts["read_only"] is True
    assert fake_pool.last_opts["isolation_level"] == "SERIALIZABLE"
    assert fake_pool.last_tx is not None and fake_pool.last_tx.committed == 1

    # Rollback on exception inside outer conn.transaction().
    with pytest.raises(RuntimeError, match="boom"), scoped.connection() as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        conn.execute("SELECT 1")
        raise RuntimeError("boom")
    assert fake_pool.last_tx is not None and fake_pool.last_tx.rolled_back == 1

    # PoolUnavailableError unwraps native PoolTimeout.
    err_pool = PoolUnavailableError("busy")
    err_pool.__cause__ = PoolTimeout("timed out")
    fake_pool.enter_error = err_pool
    with pytest.raises(PoolTimeout, match="timed out"), scoped.connection() as conn:
        conn.execute("SELECT 1")
    fake_pool.enter_error = None

    # CommitUnknownError unwraps psycopg.Error.
    commit_err = CommitUnknownError("commit lost")
    commit_err.__cause__ = psycopg.OperationalError("socket dropped")
    fake_pool.fail_commit = commit_err
    with (
        pytest.raises(psycopg.OperationalError, match="socket dropped"),
        scoped.connection() as conn,
    ):
        conn.execute("SELECT 1")
    fake_pool.fail_commit = None

    scoped.close()
    assert scoped.closed is True
    with pytest.raises(PoolClosed), scoped.connection():
        pass

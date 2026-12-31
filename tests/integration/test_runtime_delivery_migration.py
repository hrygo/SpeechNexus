"""Actual seven-to-eight upgrade preserves original rows/ACLs and adopts unknowns."""

from typing import Any, cast

import pytest
from sqlalchemy.exc import ProgrammingError
from tests.integration.test_coordination_foundation import DIGEST, UpgradeSandbox, seed
from tests.integration.test_coordination_foundation import upgrade_sandbox as upgrade_sandbox
from tests.integration.test_production_jobs import JobDatabase
from tests.integration.test_production_jobs import database as database
from tests.support.migration_rows import RETIRED_COLUMNS
from tests.support.migrations import HEAD

pytestmark = [
    pytest.mark.integration,
    pytest.mark.parametrize("database", ["postgresql"], indirect=True),
]

_COLUMNS = (
    "SELECT column_name FROM information_schema.columns "
    "WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position"
)


def test_upgrade_failure_is_atomic_then_legacy_runtime_adoption_is_conservative(
    upgrade_sandbox: UpgradeSandbox,
) -> None:
    sandbox = upgrade_sandbox
    sandbox.upgrade("0007_admission_commands")

    class SeedDatabase:
        def query(self, statement: str, parameters: tuple[Any, ...] = ()) -> None:
            sandbox.admin.execute(statement, parameters)

    seed(cast(JobDatabase, SeedDatabase()))
    for event, delivered in (("legacy-runtime-pending", None), ("legacy-runtime-ack", 1)):
        sandbox.admin.execute(
            "INSERT INTO coordination_outbox "
            "(event_id,event_digest,event_kind,target_node_id,intent_id,delivered_at_us) "
            "VALUES (%s,%s,'runtime','host-test','runtime-test',%s)",
            (event, DIGEST, delivered),
        )
    watched = (
        "coordination_jobs",
        "coordination_outbox",
        "runtime_instance_intents",
        "host_nodes",
        "engine_instances",
        "runtime_instance_heads",
    )
    # 只快照升级前就存在的列:0064 是**有意的回填迁移**(给 coordination_jobs 补 canonical
    # 列并填值),所以「升级不改既有行」这条不变量只对既有列成立。比较 `SELECT *` 会把
    # 新增列算进差异,让这条判据变成「不许加列」——那是另一条规矩,不是本测试的目的。
    before_columns = {
        name: [
            str(row["column_name"])
            for row in sandbox.admin.execute(_COLUMNS, (sandbox.schema, name)).fetchall()
        ]
        for name in watched
    }

    def snapshot(name: str, columns: list[str] | None = None) -> list[dict[str, object]]:
        projection = ",".join(before_columns[name] if columns is None else columns)
        rows: list[dict[str, object]] = sandbox.admin.execute(
            f"SELECT {projection} FROM {name} ORDER BY 1"
        ).fetchall()
        return rows

    retired = {name: RETIRED_COLUMNS.get(name, frozenset()) for name in watched}
    before = {name: snapshot(name) for name in watched}
    role = sandbox.schema + "_old_reader"
    sandbox.admin.execute(f'CREATE ROLE "{role}"')
    try:
        sandbox.admin.execute(
            "GRANT SELECT (request_document),UPDATE (version) "
            f'ON runtime_instance_intents TO "{role}"'
        )
        acl = "SELECT relacl FROM pg_class WHERE oid='runtime_instance_intents'::regclass"
        cols = (
            "SELECT attname,attacl FROM pg_attribute "
            "WHERE attrelid='runtime_instance_intents'::regclass "
            "AND attnum>0 AND NOT attisdropped ORDER BY attname"
        )
        old_acl = sandbox.admin.execute(acl).fetchone()
        old_cols = sandbox.admin.execute(cols).fetchall()
        # Force the second DDL statement to fail, after CREATE TABLE, to prove
        # that the new table and all adoption effects roll back together.
        sandbox.admin.execute("CREATE TABLE idx_runtime_delivery_due (sentinel BIGINT)")
        with pytest.raises(ProgrammingError):
            sandbox.upgrade()
        assert sandbox.version() == "0007_admission_commands"
        assert sandbox.admin.execute(
            "SELECT to_regclass('runtime_intent_deliveries') AS target"
        ).fetchone() == {"target": None}
        assert {name: snapshot(name) for name in before} == before
        sandbox.admin.execute("DROP TABLE idx_runtime_delivery_due")
        sandbox.upgrade()
        rows = sandbox.admin.execute("SELECT * FROM runtime_intent_deliveries").fetchall()
        assert len(rows) == 1
        adopted = rows[0]
        assert adopted["event_id"] == "legacy-runtime-pending"
        assert (
            adopted["delivery_phase"] == "unknown"
            and adopted["last_failure_code"] == "legacy_adoption_required"
        )
        assert adopted["submission_started_at_us"] is None and adopted["acknowledged_at_us"] is None
        assert adopted["claim_holder_id"] is None and adopted["claim_expires_at_us"] == 0
        assert adopted["created_at_us"] == adopted["updated_at_us"] > 0
        sandbox.upgrade()
        assert sandbox.version() == HEAD
        assert sandbox.admin.execute("SELECT * FROM runtime_intent_deliveries").fetchall() == rows
        # 0070 退役了 ``coordination_jobs.claim_expires_at_us``:它是本次升级**按设计**唯一
        # 消失的列,所以「既有行不改写」这条判据只在升级后仍存在的列上比较。退役列登记在
        # ``RETIRED_COLUMNS`` 这一处,别的列少了会直接报错,而不是悄悄少比一列。
        surviving = {
            name: [column for column in before_columns[name] if column not in retired[name]]
            for name in watched
        }
        job_columns = {
            row["column_name"]
            for row in sandbox.admin.execute(
                _COLUMNS, (sandbox.schema, "coordination_jobs")
            ).fetchall()
        }
        assert (
            set(before_columns["coordination_jobs"]) - job_columns == retired["coordination_jobs"]
        )
        assert "claim_expires_at" in job_columns
        outbox_columns = {
            row["column_name"]
            for row in sandbox.admin.execute(
                _COLUMNS, (sandbox.schema, "coordination_outbox")
            ).fetchall()
        }
        assert (
            set(before_columns["coordination_outbox"]) - outbox_columns
            == retired["coordination_outbox"]
        )
        assert "delivered_at" in outbox_columns
        # 0094 backfills historical `delivered_at_us` before dropping the column so
        # pre-cutover acknowledged runtime rows remain marked delivered at HEAD (#1224).
        from datetime import datetime

        outbox_delivered = {
            str(row["event_id"]): row["delivered_at"]
            for row in sandbox.admin.execute(
                "SELECT event_id, delivered_at FROM coordination_outbox "
                "WHERE event_kind = 'runtime'"
            ).fetchall()
        }
        assert outbox_delivered == {
            "legacy-runtime-pending": None,
            "legacy-runtime-ack": datetime(1970, 1, 1, 0, 0, 0, 1),
        }
        # Retiring `delivered_at_us` is one-way: `downgrade` raises explicitly and any
        # legacy query referencing `delivered_at_us` fails with UndefinedColumn (`42703`).
        from alembic import command

        with sandbox.engine.connect() as connection:
            sandbox.config.attributes["connection"] = connection
            with pytest.raises(RuntimeError, match="delivered_at_us"):
                command.downgrade(sandbox.config, "0093_runtime_budget_revisions")
        import psycopg

        with pytest.raises(psycopg.errors.UndefinedColumn) as undefined_col:
            sandbox.admin.execute("SELECT delivered_at_us FROM coordination_outbox")
        assert undefined_col.value.sqlstate == "42703"
        after = {name: snapshot(name, surviving[name]) for name in watched}
        expected = {
            name: [{column: row[column] for column in surviving[name]} for row in before[name]]
            for name in watched
        }
        assert after == expected
        assert sandbox.admin.execute(acl).fetchone() == old_acl
        assert sandbox.admin.execute(cols).fetchall() == old_cols
        assert sandbox.admin.execute(
            "SELECT has_table_privilege(%s,'runtime_intent_deliveries','SELECT') AS allowed",
            (role,),
        ).fetchone() == {"allowed": False}
        # Re-running historical 0008 after 0094 retired `delivered_at_us` is no longer a
        # rollback path and must fail closed with UndefinedColumn (`42703`), mirroring 0070.
        sandbox.admin.execute("DROP TABLE runtime_intent_deliveries")
        sandbox.admin.execute("UPDATE alembic_version SET version_num = '0007_admission_commands'")
        with pytest.raises(ProgrammingError) as rerun_refused:
            sandbox.upgrade("0008_runtime_delivery")
        assert getattr(rerun_refused.value.orig, "sqlstate", None) == "42703"
        assert "delivered_at_us" in str(rerun_refused.value)
    finally:
        sandbox.admin.execute(f'DROP OWNED BY "{role}"')
        sandbox.admin.execute(f'DROP ROLE "{role}"')

"""Frozen port shapes, boundary examples and target/legacy separation."""

from __future__ import annotations

import copy
import importlib.util
import json
import re
from pathlib import Path
from typing import Any

import pytest
from jsonschema.exceptions import ValidationError

from tests.support.contracts import validator
from tests.support.coordination import digest

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES: dict[str, Any] = json.loads(
    (ROOT / "tests/fixtures/coordination/transaction-examples.json").read_text()
)
GRANTS_SCRIPT = ROOT / "scripts/dev-env/coordination-grants.py"
_RETIRED_ADR0007_PG_FUNCTIONS = (
    "enforce_output_interval_ceiling",
    "advance_output_sample_watermark",
    "reject_output_interval_mutation",
    "reject_output_interval_truncate",
    "enforce_resource_pool_fencing_monotonic",
    "enforce_gateway_fencing_monotonic",
    "enforce_scheduler_lease_fencing_monotonic",
    "enforce_engine_instance_fencing_monotonic",
    "enforce_engine_instance_identity_and_terminality",
    "enforce_runtime_intent_identity_and_terminality",
    "enforce_admission_lease_identity_and_release_terminality",
    "enforce_submit_intent_identity_and_terminality",
    "enforce_submit_intent_live_lease",
    "enforce_admission_lease_live_topology",
    "assert_instance_slot_accounting",
    "assert_host_capacity_accounting",
    "enqueue_capacity_verification",
    "verify_queued_capacity",
    "enforce_admission_lease_terminality",
    "enforce_engine_instance_stop_cleanup",
    "enforce_submit_output_monotonic",
    "reject_capacity_history_mutation",
    "set_updated_at",
    "configure_coordination_runtime_role",
)
_RETIRED_ADR0007_PROTOTYPE_FILES = (
    "tests/fixtures/coordination/legacy_postgresql.sql",
    "tests/integration/test_cluster_coordination_schema.py",
    "docs/archive/legacy-postgresql-coordination.md",
)


@pytest.mark.parametrize("command", EXAMPLES["valid_commands"], ids=lambda c: c["operation"])
def test_every_transaction_port_has_valid_producer_consumer_example(
    command: dict[str, Any],
) -> None:
    validator("internal/coordination-transactions.schema.json").validate(command)
    validator("internal/coordination-transactions.schema.json", command["operation"]).validate(
        command["request"]
    )
    if command["operation"] == "create_submit":
        wire = command["request"]["execution_request"]
        assert wire["command_digest"] == digest(wire["command"])


@pytest.mark.parametrize("example", EXAMPLES["invalid_commands"])
def test_transaction_port_rejects_unknown_fields_and_invalid_boundaries(
    example: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError):
        validator("internal/coordination-transactions.schema.json").validate(example["command"])


def test_every_port_is_covered_and_reuses_execution_runtime_domains() -> None:
    schema = json.loads(
        (ROOT / "contracts/internal/coordination-transactions.schema.json").read_text()
    )
    operations = {
        branch["properties"]["operation"]["const"]
        for branch in schema["oneOf"]
        if "properties" in branch
    }
    assert operations == {example["operation"] for example in EXAMPLES["valid_commands"]}
    assert {result["operation"] for result in EXAMPLES["valid_results"]} == operations
    assert len(operations) == 18
    assert (
        set(schema["$defs"]["TransactionResult"]["properties"]["operation"]["enum"]) == operations
    )
    commands = json.loads((ROOT / "contracts/internal/execution-command.schema.json").read_text())
    assert {
        command["request"]["execution_request"]["command"]["kind"]
        for command in EXAMPLES["valid_commands"]
        if command["operation"] == "create_submit"
    } == {example["kind"] for example in commands["examples"]}
    definitions = schema["$defs"]
    assert definitions["create_submit"]["properties"]["execution_request"]["$ref"] == (
        "./execution-control.openapi.yaml#/components/schemas/SubmitExecutionRequest"
    )
    assert definitions["create_runtime_intent"]["properties"]["request"]["$ref"] == (
        "./runtime-control.openapi.yaml#/components/schemas/RuntimeInstanceIntentRequest"
    )
    assert definitions["LeaseSnapshot"]["properties"]["cleanup_state"]["$ref"] == (
        "../shared/operation-states.schema.json#/$defs/CleanupState"
    )


def test_transaction_result_unknown_is_not_a_safe_retry() -> None:
    contract = validator("internal/coordination-transactions.schema.json", "TransactionResult")
    for result in EXAMPLES["valid_results"]:
        contract.validate(result)
        validator("internal/coordination-transactions.schema.json").validate(result)
    unknown = copy.deepcopy(EXAMPLES["valid_results"][1])
    unknown["recovery"] = "retry_transaction"
    with pytest.raises(ValidationError):
        contract.validate(unknown)
    committed = copy.deepcopy(EXAMPLES["valid_results"][0])
    del committed["value"]
    with pytest.raises(ValidationError):
        contract.validate(committed)
    mismatched = copy.deepcopy(EXAMPLES["valid_results"][0])
    mismatched["value"] = {
        "kind": "fact",
        "fact_id": "fact-test",
        "request_digest": "sha256:" + "a" * 64,
    }
    with pytest.raises(ValidationError):
        contract.validate(mismatched)


@pytest.mark.parametrize("field", ["execution_stopped", "resources_released"])
def test_verified_stop_never_accepts_unconfirmed_facts(field: str) -> None:
    command = copy.deepcopy(
        next(c for c in EXAMPLES["valid_commands"] if c["operation"] == "record_stop")
    )
    command["request"]["evidence"][field] = False
    with pytest.raises(ValidationError):
        validator("internal/coordination-transactions.schema.json").validate(command)


def test_active_ddl_has_no_replaced_pg_business_mechanisms() -> None:
    from tests.support.coordination_ddl import COORDINATION_DDL_TEXT

    active = COORDINATION_DDL_TEXT
    # 活动协调 DDL 至少覆盖 15 张基础协调表(修正原恒等式断言,空 DDL 必红)。
    assert len(re.findall(r"^CREATE TABLE ", active, re.MULTILINE)) >= 15
    for mechanism in (
        r"CREATE (?:CONSTRAINT )?TRIGGER",
        r"CREATE FUNCTION",
        r"CREATE EXTENSION",
        r"EXCLUDE USING",
        r"CREATE (?:UNIQUE )?INDEX[^\n]*\n?[^\n]*WHERE",
        r"SECURITY DEFINER",
        r"capacity_verification_queue",
    ):
        assert not re.search(mechanism, active)
    for name in _RETIRED_ADR0007_PG_FUNCTIONS:
        assert name not in active, name
    for retired_path in _RETIRED_ADR0007_PROTOTYPE_FILES:
        assert not (ROOT / retired_path).exists(), retired_path
    handoff = (ROOT / "docs/architecture/coordination-transactions.md").read_text()
    assert len(_RETIRED_ADR0007_PG_FUNCTIONS) == 24
    assert all(f"`{name}`" in handoff for name in _RETIRED_ADR0007_PG_FUNCTIONS)


def test_query_outcome_declares_the_result_kind_of_every_target() -> None:
    schema = json.loads(
        (ROOT / "contracts/internal/coordination-transactions.schema.json").read_text()
    )
    branches = schema["$defs"]["query_outcome"]["properties"]["target"]["oneOf"]
    declared: dict[str, str] = {}
    for branch in branches:
        target_kind = branch["properties"]["kind"]["const"]
        snapshot = branch["x-nexus-result-kind"]
        declared[target_kind] = schema["$defs"][snapshot]["properties"]["kind"]["const"]
    assert len(declared) == len(branches) == 7
    results = [item for item in EXAMPLES["valid_results"] if item["operation"] == "query_outcome"]
    assert results, "query_outcome needs a committed result example"
    expected = set(declared.values())
    assert {result["value"]["kind"] for result in results} <= expected
    assert len(expected) == 7, "each queried target kind maps to its own snapshot type"


def _ddl_columns() -> dict[str, set[str]]:
    from tests.support.coordination_ddl import COORDINATION_DDL_TEXT

    ddl = COORDINATION_DDL_TEXT
    # 缩进随生成器而变,列检测只看「标识符 + 类型」,不锁死空格数。
    column = re.compile(
        r"\s+([a-z][a-z0-9_]*) (?:VARCHAR|BIGINT|TEXT|INT|SMALLINT|DECIMAL|TIMESTAMP)\b"
    )
    columns = {
        table: {match.group(1) for line in body.splitlines() if (match := column.match(line))}
        for table, body in re.findall(
            r"CREATE TABLE (?:IF NOT EXISTS )?(\w+) \((.*?)\n\s*\);?", ddl, re.DOTALL
        )
    }
    # canonical 列是 ``ALTER TABLE … ADD COLUMN`` 加的(0064/0069 之外还有由声明派生的
    # ``CANONICAL_JOB_DDL``),只解析 CREATE 会把它们漏掉,于是「授权面 ⊆ 实际列」变成
    # 「授权面 ⊆ 建表时那批列」——一条列名换到 ALTER 侧就会误报,反之漏报。
    added = re.compile(
        r"ALTER TABLE (?:IF EXISTS )?(\w+) ADD COLUMN (?:IF NOT EXISTS )?"
        r"([a-z][a-z0-9_]*) (?:VARCHAR|BIGINT|TEXT|INT|SMALLINT|DECIMAL|TIMESTAMP)\b"
    )
    for table, name in added.findall(ddl):
        columns.setdefault(table, set()).add(name)
    return columns


def test_runtime_grants_match_the_ddl_and_protect_configuration() -> None:
    spec = importlib.util.spec_from_file_location("coordination_grants", GRANTS_SCRIPT)
    assert spec and spec.loader
    grants: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(grants)
    columns = _ddl_columns()
    # 两个授权面各自覆盖自己的表;共享列级互斥表(coordination_keyed_locks)不属任何
    # 一方的表级更新面,单独列出,避免用「总数相等」掩盖一张表被两边同时授权。
    table_level = set(grants.SPEECH_UPDATES) | set(grants.GATEWAY_UPDATES)
    shared = {name for name in columns if name not in table_level}
    assert shared == {"coordination_keyed_locks"}
    assert set(columns) == set(grants.SPEECH_UPDATES) | set(grants.GATEWAY_UPDATES) | shared
    for granted in (
        grants.SPEECH_UPDATES,
        grants.GATEWAY_UPDATES,
        grants.SPEECH_NARROW_SELECT,
        grants.GATEWAY_NARROW_SELECT,
    ):
        for table, listed in granted.items():
            assert set(listed.split()) <= columns[table], (table, listed)
    control_plane_only = {
        "workspace_quotas": {"max_attempts", "policy_revision"},
        "host_nodes": {"memory_architecture", "topology_digest", "quarantine_threshold_ppm"},
        "engine_instances": {"max_slots", "realtime_reserved_slots", "binding_revision_id"},
    }
    for table, protected in control_plane_only.items():
        writable = set(grants.SPEECH_UPDATES.get(table, "").split()) | set(
            grants.GATEWAY_UPDATES.get(table, "").split()
        )
        assert not protected & writable, table
    for dialect in ("postgresql", "mysql"):
        statements = grants.statements(
            dialect, "sn_grants_test", "sn_speech_test", "sn_gateway_test"
        )
        assert all("allocatable_" not in statement for statement in statements)
        for statement in statements:
            if "request_document" in statement:
                # Only the owning role may touch private command text, and only to erase it.
                assert statement.startswith("GRANT UPDATE ("), statement
                assert "submit_intents" in statement, statement
        assert any(
            statement.startswith("GRANT SELECT (") and "submit_intents" in statement
            for statement in statements
        )

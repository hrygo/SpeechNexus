"""Durable intent facts survive a controller restart without becoming a second authority."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from tests.fake.controller import (
    FIXED_NOW,
    SAMPLE_INSTANCE_ID,
    build_request,
)

from speechnexus_node_controller.domain.intents import (
    InstanceHead,
    InstanceObservation,
    MemoryHold,
    NativeRuntimeEvidence,
    NativeRuntimeIdentity,
    ObservedInstanceState,
    RuntimeActionKind,
    RuntimeInstanceIntent,
    RuntimeIntentErrorCode,
    RuntimeIntentState,
    RuntimeStopEvidence,
)
from speechnexus_node_controller.domain.payloads import (
    intent_record_payload,
    intent_response_payload,
    parse_intent_record,
    request_payload,
)
from speechnexus_node_controller.infrastructure.sqlite_intent_store import (
    SCHEMA_VERSION,
    IntentStoreError,
    SqliteIntentStore,
)


def _store(tmp_path: Path, name: str = "runtime-intents.sqlite3") -> SqliteIntentStore:
    return SqliteIntentStore(tmp_path / name)


def _intent(**overrides: object) -> RuntimeInstanceIntent:
    request_fields: dict[str, object] = {}
    intent_fields: dict[str, object] = {}
    for key, value in overrides.items():
        if key in {
            "intent_state",
            "observed_instance_state",
            "memory_hold",
            "stop_evidence",
            "observed_peak_memory",
            "error_code",
            "version",
        }:
            intent_fields[key] = value
        else:
            request_fields[key] = value
    return RuntimeInstanceIntent(
        request=build_request(**request_fields),
        created_at=FIXED_NOW,
        updated_at=FIXED_NOW,
        **intent_fields,  # type: ignore[arg-type]
    )


def test_a_recorded_intent_round_trips_through_the_store(tmp_path: Path) -> None:
    store = _store(tmp_path)
    intent = _intent()
    store.add(intent)

    loaded = store.get("intent-1")

    assert loaded is not None
    assert loaded.request == intent.request
    assert loaded.intent_state is RuntimeIntentState.PENDING
    assert loaded.memory_hold is MemoryHold.PEAK
    assert loaded.version == 1
    store.close()


def test_intent_facts_survive_a_controller_restart(tmp_path: Path) -> None:
    first = _store(tmp_path)
    first.add(_intent())
    first.close()

    restarted = _store(tmp_path)
    loaded = restarted.get("intent-1")

    assert loaded is not None
    assert loaded.request == _intent().request
    restarted.close()


def test_native_ready_evidence_survives_restart_without_private_data(tmp_path: Path) -> None:
    evidence = NativeRuntimeEvidence(
        "sha256:" + "1" * 64,
        "sha256:" + "2" * 64,
        "sha256:" + "3" * 64,
        "vllm_api_key_v1",
        FIXED_NOW,
    )
    intent = RuntimeInstanceIntent(
        request=build_request(),
        created_at=FIXED_NOW,
        updated_at=FIXED_NOW,
        intent_state=RuntimeIntentState.SUCCEEDED,
        observed_instance_state=ObservedInstanceState.READY,
        memory_hold=MemoryHold.STEADY,
        native_runtime_evidence=evidence,
        native_runtime_identity=NativeRuntimeIdentity(
            "synthetic-pod-uid", "containerd://synthetic-id", "2026-12-02T10:49:13.123456789Z"
        ),
    )
    first = _store(tmp_path)
    first.add(intent)
    first.close()
    restarted = _store(tmp_path)
    try:
        loaded = restarted.get("intent-1")
        assert loaded is not None and loaded.native_runtime_evidence == evidence
        assert loaded.native_runtime_identity == intent.native_runtime_identity
        record = intent_record_payload(loaded)
        assert "VLLM_API_KEY" not in json.dumps(record)
        assert "synthetic-pod-uid" not in json.dumps(
            intent_response_payload(loaded, include_native=True)
        )
        del record["state"]["native_runtime_identity"]
        legacy = parse_intent_record(record)
        assert legacy.native_runtime_evidence == evidence
        assert legacy.native_runtime_identity is None
    finally:
        restarted.close()
    intent.mark_observed(
        InstanceObservation(
            instance_id=intent.instance_id,
            instance_generation=intent.instance_generation,
            approved_template_id=intent.request.approved_template_id,
            config_digest=intent.request.config_digest,
            observed_instance_state=ObservedInstanceState.QUARANTINED,
        ),
        at=FIXED_NOW,
    )
    assert intent.native_runtime_evidence is None
    assert intent.native_runtime_identity is None


def test_a_succeeded_stop_keeps_its_verified_evidence(tmp_path: Path) -> None:
    store = _store(tmp_path)
    intent = _intent(
        intent_id="intent-stop-1",
        action=RuntimeActionKind.STOP,
        intent_state=RuntimeIntentState.SUCCEEDED,
        observed_instance_state=ObservedInstanceState.STOPPED,
        stop_evidence=RuntimeStopEvidence(
            verified_at=FIXED_NOW, exit_code=143, runtime_container_id="container-1"
        ),
    )
    store.add(intent)

    loaded = store.get("intent-stop-1")

    assert loaded is not None
    assert loaded.stop_evidence is not None
    assert loaded.stop_evidence.exit_code == 143
    assert loaded.memory_hold is MemoryHold.NONE
    store.close()


def test_a_losing_updater_cannot_overwrite_a_recorded_intent(tmp_path: Path) -> None:
    store = _store(tmp_path)
    intent = _intent()
    store.add(intent)
    intent.quarantine(RuntimeIntentErrorCode.UNTRACKED_INSTANCE_OBSERVED, at=FIXED_NOW)
    store.save(intent, expected_version=1)

    with pytest.raises(ValueError, match="version"):
        store.save(intent, expected_version=1)

    stored = store.get("intent-1")
    assert stored is not None
    assert stored.version == 2
    assert stored.intent_state is RuntimeIntentState.QUARANTINED
    store.close()


def test_the_same_intent_identity_is_never_stored_twice(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.add(_intent())

    with pytest.raises(ValueError, match="already stored"):
        store.add(_intent())

    store.close()


def test_intents_are_listed_in_recording_order_per_instance(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.add(_intent(intent_id="intent-1"))
    store.add(_intent(intent_id="intent-2", instance_generation=2, fencing_token=2))
    store.add(_intent(intent_id="intent-other", instance_id="instance-other"))

    listed = store.list_for_instance(SAMPLE_INSTANCE_ID)

    assert [intent.intent_id for intent in listed] == ["intent-1", "intent-2"]
    assert store.list_for_instance("instance-unknown") == []
    store.close()


def test_an_unusable_store_file_fails_instead_of_serving_partial_state(tmp_path: Path) -> None:
    path = tmp_path / "runtime-intents.sqlite3"
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE runtime_intent_store_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )
    connection.execute(
        "INSERT INTO runtime_intent_store_meta (key, value) VALUES ('schema_version', '999')"
    )
    connection.commit()
    connection.close()

    with pytest.raises(IntentStoreError, match="schema version"):
        SqliteIntentStore(path)


def test_a_corrupted_record_is_reported_instead_of_guessed(tmp_path: Path) -> None:
    path = tmp_path / "runtime-intents.sqlite3"
    store = SqliteIntentStore(path)
    store.add(_intent())
    store.close()

    connection = sqlite3.connect(path)
    connection.execute(
        "UPDATE runtime_instance_intents SET record = ? WHERE intent_id = ?",
        (json.dumps({"request": {"intent_id": "intent-1"}}), "intent-1"),
    )
    connection.commit()
    connection.close()

    reopened = SqliteIntentStore(path)
    with pytest.raises(IntentStoreError, match="record shape"):
        reopened.get("intent-1")
    reopened.close()


def test_the_record_carries_the_full_request_and_the_store_schema_is_versioned(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    store.add(_intent())
    store.probe()

    connection = sqlite3.connect(store.path)
    version = connection.execute(
        "SELECT value FROM runtime_intent_store_meta WHERE key = 'schema_version'"
    ).fetchone()
    record = connection.execute(
        "SELECT record FROM runtime_instance_intents WHERE intent_id = 'intent-1'"
    ).fetchone()
    connection.close()

    assert version == (SCHEMA_VERSION,)
    assert record is not None
    stored = json.loads(record[0])
    assert stored["request"] == request_payload(build_request())
    assert stored == intent_record_payload(_intent())
    store.close()


def test_unresolved_pages_exclude_terminals_and_survive_reopening(tmp_path: Path) -> None:
    store = _store(tmp_path)
    for suffix, state in (
        ("c", RuntimeIntentState.QUARANTINED),
        ("a", RuntimeIntentState.PENDING),
        ("b", RuntimeIntentState.RECONCILING),
        ("done", RuntimeIntentState.SUCCEEDED),
    ):
        store.add(
            _intent(
                intent_id="intent-" + suffix,
                intent_state=state,
                observed_instance_state=(
                    ObservedInstanceState.READY
                    if state is RuntimeIntentState.SUCCEEDED
                    else ObservedInstanceState.LOADING
                ),
            )
        )
    first = store.list_unresolved(after_intent_id=None, limit=2)
    assert [intent.intent_id for intent in first] == ["intent-a", "intent-b"]
    store.close()
    reopened = _store(tmp_path)
    try:
        second = reopened.list_unresolved(after_intent_id=first[-1].intent_id, limit=2)
        assert [intent.intent_id for intent in second] == ["intent-c"]
        assert reopened.list_unresolved(after_intent_id="intent-c", limit=2) == []
    finally:
        reopened.close()


@pytest.mark.parametrize("limit", (0, 501, True, 1.5))
def test_the_store_refuses_an_unbounded_observation_query(tmp_path: Path, limit: int) -> None:
    store = _store(tmp_path)
    try:
        with pytest.raises(ValueError, match="limit within"):
            store.list_unresolved(after_intent_id=None, limit=limit)
    finally:
        store.close()


def test_a_preflight_refusal_survives_a_restart(tmp_path: Path) -> None:
    """The escape hatch is only useful if the fact outlives this process (#1262)."""
    store = _store(tmp_path)
    intent = _intent()
    intent.mark_observed(
        InstanceObservation(
            instance_id=intent.instance_id,
            instance_generation=intent.instance_generation,
            approved_template_id=intent.request.approved_template_id,
            config_digest=intent.request.config_digest,
            observed_instance_state=ObservedInstanceState.FAILED,
            error_code=RuntimeIntentErrorCode.GPU_BUDGET_UNDECLARED,
            nothing_was_created=True,
        ),
        at=FIXED_NOW,
    )
    store.add(intent)
    store.close()

    reopened = _store(tmp_path)
    loaded = reopened.get("intent-1")
    reopened.close()

    assert loaded is not None
    assert loaded.nothing_was_created
    assert InstanceHead.derive(loaded.instance_id, [loaded]).is_drained


def test_a_record_without_the_flag_reads_as_a_run_that_created_something(
    tmp_path: Path,
) -> None:
    """Records written before the field existed must not gain an escape hatch."""
    store = _store(tmp_path)
    store.add(_intent())
    store.close()

    connection = sqlite3.connect(store.path)
    record = connection.execute(
        "SELECT record FROM runtime_instance_intents WHERE intent_id = 'intent-1'"
    ).fetchone()
    stored = json.loads(record[0])
    del stored["state"]["nothing_was_created"]
    connection.execute(
        "UPDATE runtime_instance_intents SET record = ? WHERE intent_id = ?",
        (json.dumps(stored), "intent-1"),
    )
    connection.commit()
    connection.close()

    reopened = _store(tmp_path)
    loaded = reopened.get("intent-1")
    reopened.close()

    assert loaded is not None
    assert not loaded.nothing_was_created

"""Reviewed runtime intent entry point through PostgreSQL and native HTTPS delivery."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo
from tests.fake.controller import ScriptedNodeRuntime
from tests.fake.kubernetes_cluster import (
    NAMESPACE,
    POD_UID,
    FakeClock,
    FakeKubernetesCluster,
    api_for,
)
from tests.fake.runtime_controller import TLS_COMMAND, TLS_HOST, TLS_PLAN
from tests.integration.test_realtime_sessions_pg import Database
from tests.integration.test_realtime_sessions_pg import database as database
from tests.integration.test_runtime_observations import _command
from tests.support import runtime_controller_tls
from tests.support.runtime_controller_tls import LiveController, TLSFiles, controller_server
from tests.support.runtime_controller_tls import controller_tls as controller_tls

from speechnexus_backend.speech.domain.public_jobs import canonical_digest
from speechnexus_backend.speech.domain.runtime_intents import RuntimeDeadline, RuntimeIntent
from speechnexus_backend.speech.domain.runtime_observations import VerifiedRuntimeReadiness
from speechnexus_backend.speech.infrastructure.coordination_grants import DIMENSIONS
from speechnexus_backend.speech.infrastructure.postgres_pool import speech_pool
from speechnexus_backend.speech.infrastructure.runtime_codec import decode_record, request_to_wire
from speechnexus_backend.speech.infrastructure.runtime_delivery_schema import (
    runtime_delivery_grants,
)
from speechnexus_backend.speech.infrastructure.runtime_observation_sql import (
    managed_runtime_stop_grants,
)
from speechnexus_backend.speech.infrastructure.runtime_postgres import PostgresRuntimeTransactions
from speechnexus_backend.speech.infrastructure.runtime_sql import managed_runtime_intent_grants
from speechnexus_node_controller.infrastructure.kubernetes_runtime import (
    KubernetesNodeRuntime,
    KubernetesRuntimeSettings,
)
from speechnexus_node_controller.infrastructure.sqlite_intent_store import SqliteIntentStore
from speechnexus_portable_sql.clock import to_epoch_us

pytestmark = pytest.mark.integration
_OWNER = TLS_COMMAND.owner_id
_PASSWORD = "synthetic_managed_runtime_intent_test"
_FENCE = TLS_COMMAND.request.fencing_token


@contextmanager
def _login(
    database: Database, suffix: str, grants: Callable[[str, str], tuple[str, ...]]
) -> Iterator[str]:
    role = f"{database.schema}_{suffix}"
    user = sql.Identifier(role)
    database.admin.execute(
        sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(user, sql.Literal(_PASSWORD))
    )
    try:
        for statement in grants(database.schema, role):
            database.admin.execute(statement)
        yield make_conninfo(
            os.environ["SPEECHNEXUS_TEST_DATABASE_URL"], user=role, password=_PASSWORD
        )
    finally:
        database.admin.execute(sql.SQL("DROP OWNED BY {}").format(user))
        database.admin.execute(sql.SQL("DROP ROLE {}").format(user))


def _call(database: Database, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "speechnexus_backend.ops.managed_runtime_intent",
            "--database-schema",
            database.schema,
            *args,
        ],
        env={**os.environ, **env},
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )


def _run_worker(env: dict[str, str]) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "speechnexus_backend.workers.runtime_delivery_worker", "--once"],
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)


def _recipe(path: Path, lane: str, now: datetime, request: RuntimeIntent) -> str:
    plan = replace(TLS_PLAN, binding=request.binding, loading_policy="resident")
    binding = plan.binding
    expiry = to_epoch_us(now + timedelta(minutes=10))
    document: dict[str, Any] = {
        "protocol": f"realtime_{lane}_admission_v1",
        "workspace_id": "test-workspace",
        "workspace_policy_revision": "1",
        "recipe_revision": "1",
        "binding_revision_id": binding.binding_revision_id,
        "manifest_id": binding.manifest_id,
        "manifest_digest": binding.config_digest,
        "report_id": "test-report",
        "report_digest": plan.qualification_digest,
        "config_bundle_digest": binding.config_digest,
        "qualified_at_us": to_epoch_us(now - timedelta(minutes=1)),
        "qualification_expires_at_us": expiry,
        "admission_expires_at_us": expiry,
        "policy_revision_id": "test-policy",
        "quota_dimensions": ["concurrent_attempts"],
        "topology_digest": plan.topology_digest,
        "host_node_id": binding.target_node_id,
        "stages": [
            {
                "stage_id": "main-stage",
                "stage_role": "asr_review" if lane == "asr" else "tts_talker",
                "instance_id": request.instance_id,
                "minimum_slots": 1,
                "model_digest": binding.config_digest,
                "engine_kind": "vllm",
                "image_digest": binding.config_digest,
                "runtime_version": "test",
                "runtime_plan": asdict(plan),
            }
        ],
    }
    if lane == "tts":
        document["tts"] = {
            "voice_id": "test-voice",
            "voice_revision": "1",
            "voice_revision_id": "test-voice-1",
            "gateway_policy_digest": binding.config_digest,
            "max_output_audio_ms": 10_000,
        }
    recipe_digest = canonical_digest(document)
    path.touch(mode=0o600)
    path.write_text(json.dumps({**document, "recipe_digest": recipe_digest}))
    return recipe_digest


def _file_recipe(path: Path, now: datetime, request: RuntimeIntent, *, asr: bool) -> str:
    plan = replace(
        TLS_PLAN,
        binding=request.binding,
        service_class="batch" if asr else "interactive",
        loading_policy="resident",
    )
    document: dict[str, Any] = {
        "protocol": "transcription_admission_v1" if asr else "tts_admission_v1",
        "model_id": "test-file-asr" if asr else "test-file-tts",
        "binding_revision_id": request.binding.binding_revision_id,
        "manifest_id": request.binding.manifest_id,
        "policy_revision_id": "test-policy",
        "service_class": plan.service_class,
        "admission_expires_at_us": to_epoch_us(now + timedelta(minutes=10)),
        "quota_dimensions": ["concurrent_attempts"],
        "stage": {
            "instance_id": request.instance_id,
            "stage_id": "main-stage",
            "minimum_slots": 1,
            "reserved_slots": 1,
        },
        "runtime_plan": asdict(plan),
    }
    if asr:
        document["binding_publication_id"] = request.binding.binding_revision_id
        document["asr"] = {
            "silence_duration_ms": 500,
            "preview_interval_ms": 250,
            "temperature": 0.0,
            "auxiliary_deadline_ms": 3000,
            "final_deadline_ms": 10000,
        }
    recipe_digest = canonical_digest(document)
    path.touch(mode=0o600)
    path.write_text(json.dumps({**document, "recipe_digest": recipe_digest}))
    return recipe_digest


def _seed(database: Database, request: RuntimeIntent, now: datetime, *, service_class: str) -> None:
    host = TLS_HOST
    database.admin.execute(
        "INSERT INTO resource_pools (pool_id, service_class, pool_state, owner_id, "
        "fencing_token, owner_state, owner_expires_at_us) VALUES "
        "(%s, %s, 'active', %s, %s, 'active', %s)",
        (
            request.binding.pool_id,
            service_class,
            _OWNER,
            _FENCE,
            to_epoch_us(now + timedelta(minutes=10)),
        ),
    )
    database.admin.execute(
        sql.SQL("INSERT INTO host_nodes ({}) VALUES ({})").format(
            sql.SQL(", ").join(
                map(
                    sql.Identifier,
                    (
                        "host_node_id",
                        "memory_architecture",
                        "node_state",
                        "topology_digest",
                        *("allocatable_" + dimension for dimension in DIMENSIONS),
                    ),
                )
            ),
            sql.SQL(", ").join(sql.Placeholder() for _ in range(4 + len(DIMENSIONS))),
        ),
        (
            host.node_id,
            host.memory_architecture,
            host.node_state,
            host.topology_digest,
            *host.capacity.values,
        ),
    )


def _settle_stop(
    database: Database,
    controller: LiveController[KubernetesNodeRuntime | ScriptedNodeRuntime],
    stop_digest: str,
    *,
    checkpointed: bool,
) -> None:
    db = database.admin
    active_instance = db.execute("SELECT version FROM engine_instances").fetchone()
    active_stop = db.execute(
        "SELECT version FROM runtime_instance_intents WHERE intent_id = 'stop-reviewed'"
    ).fetchone()
    assert active_instance is not None and active_stop is not None
    instance_version = active_instance["version"]
    intent_version = active_stop["version"]
    common = (
        "settle-stop",
        "--target-node-id",
        controller.endpoint.node_id,
        "--intent-id",
        "stop-reviewed",
        "--request-digest",
        stop_digest,
    )
    apply = (
        *common,
        "--expected-instance-version",
        str(instance_version),
        "--expected-intent-version",
        str(intent_version),
        "--controller-address",
        controller.endpoint.address,
        "--controller-port",
        str(controller.endpoint.port),
        "--controller-ca-file",
        str(controller.tls.certificate),
    )
    with _login(database, "settle", managed_runtime_stop_grants) as dsn:
        with psycopg.connect(dsn, autocommit=True) as observer:
            observer.execute(
                sql.SQL("SET search_path TO {}, pg_catalog").format(sql.Identifier(database.schema))
            )
            for forbidden in (
                "UPDATE engine_instances SET ready_at_us = 1",
                "UPDATE runtime_instance_intents SET readiness_document = '{}'",
                "UPDATE runtime_intent_deliveries SET delivery_phase = 'acknowledged'",
                "UPDATE resource_pools SET fencing_token = 123",
                "INSERT INTO coordination_outbox (event_id) VALUES ('forbidden')",
                "UPDATE admission_leases SET lease_state = 'released'",
            ):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    observer.execute(forbidden)
        query_env = {
            "SPEECHNEXUS_MANAGED_STOP_DATABASE_URL": dsn,
            "SPEECHNEXUS_MANAGED_INTENT_OWNER_ID": "",
            "SPEECHNEXUS_MANAGED_STOP_CONTROLLER_TOKEN": "",
        }
        apply_env = {
            **query_env,
            "SPEECHNEXUS_MANAGED_INTENT_OWNER_ID": _OWNER,
            "SPEECHNEXUS_MANAGED_STOP_CONTROLLER_TOKEN": controller.endpoint.bearer_token,
        }
        requests = len(controller.methods)
        before = _call(database, query_env, *common, "--query-only")
        assert before.returncode == 3, (before.stdout, before.stderr)
        pending = json.loads(before.stdout)
        assert pending["base_budget_released"] is False
        assert pending["instance_version"] == instance_version
        assert pending["intent_version"] == intent_version
        assert len(controller.methods) == requests

        result = _call(database, apply_env, *apply)
        assert controller.methods[requests:] == ["GET"]
        assert result.returncode == (0 if checkpointed else 3), (result.stdout, result.stderr)
        output = json.loads(result.stdout)
        instance = db.execute(
            "SELECT base_budget_kind, stopped_at_us, version FROM engine_instances"
        ).fetchone()
        stop = db.execute(
            "SELECT intent_state, stop_evidence_document FROM runtime_instance_intents "
            "WHERE intent_id = 'stop-reviewed'"
        ).fetchone()
        held = db.execute("SELECT held_cpu_decode_millicores FROM host_nodes").fetchone()
        assert instance is not None and stop is not None and held is not None
        if not checkpointed:
            assert output["error_code"] == "reconciliation_required"
            assert instance == {
                "base_budget_kind": "peak",
                "stopped_at_us": None,
                "version": instance_version,
            }
            assert stop == {"intent_state": "pending", "stop_evidence_document": None}
            assert held["held_cpu_decode_millicores"] == TLS_PLAN.peak.cpu_decode_millicores
            return

        assert output["base_budget_released"] is True and output["outcome"] == "committed"
        assert stop["intent_state"] == "succeeded"
        evidence = json.loads(stop["stop_evidence_document"])
        assert evidence["runtime_container_id"] == POD_UID and evidence["exit_code"] == 143
        assert instance["base_budget_kind"] == "released" and instance["stopped_at_us"] is not None
        assert instance["version"] == instance_version + 1
        assert held["held_cpu_decode_millicores"] == 0
        for command, env in ((apply, apply_env), ((*common, "--query-only"), query_env)):
            replay = _call(database, env, *command)
            assert replay.returncode == 0, (replay.stdout, replay.stderr)
            assert json.loads(replay.stdout)["base_budget_released"] is True
        assert controller.methods[requests:] == ["GET"]
        assert db.execute("SELECT version FROM engine_instances").fetchone() == {
            "version": instance["version"],
        }


@pytest.mark.parametrize(
    "lane,checkpointed",
    [("asr", True), ("tts", True), ("tts", False), ("file-tts", True), ("file-asr", True)],
)
def test_reviewed_intent_queues_original_and_stop_uses_ledger(
    database: Database,
    controller_tls: TLSFiles,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lane: str,
    checkpointed: bool,
) -> None:
    db = database.admin
    db.execute(sql.SQL("SET search_path TO {}, pg_catalog").format(sql.Identifier(database.schema)))
    now = datetime.now(UTC)
    file_lane = {
        "file-asr": ("asr-batch", "batch", "SPEECHNEXUS_TRANSCRIPTION_RECIPE_FILE"),
        "file-tts": ("tts-batch", "interactive", "SPEECHNEXUS_SPEECH_RECIPE_FILE"),
    }.get(lane)
    pool_id, service_class, recipe_variable = file_lane or (
        f"{lane}-realtime",
        "realtime",
        f"SPEECHNEXUS_REALTIME_{lane.upper()}_RECIPE_FILE",
    )
    original = replace(
        TLS_COMMAND.request,
        binding=replace(TLS_PLAN.binding, pool_id=pool_id),
        intent_id="prepare-reviewed",
    )
    _seed(database, original, now, service_class=service_class)
    recipe_path = tmp_path / "recipe.json"
    recipe_digest = (
        _file_recipe(recipe_path, now, original, asr=lane == "file-asr")
        if file_lane
        else _recipe(recipe_path, lane, now, original)
    )
    prepare_args = (
        "prepare",
        "--lane",
        lane,
        "--stage-id",
        "main-stage",
        "--recipe-digest",
        recipe_digest,
        "--fencing-token",
        str(_FENCE),
        "--deadline-at",
        (now + timedelta(minutes=5)).isoformat(),
    )
    args = (*prepare_args, "--generation", "1", "--intent-id", original.intent_id)
    owner_env = {"SPEECHNEXUS_MANAGED_INTENT_OWNER_ID": _OWNER}
    env = {
        **owner_env,
        recipe_variable: str(recipe_path),
        "SPEECHNEXUS_MANAGED_INTENT_DATABASE_URL": "",
    }
    preview = _call(database, env, *args, "--preview")
    assert preview.returncode == 0, (preview.stdout, preview.stderr)
    previewed = json.loads(preview.stdout)
    node, request_digest = previewed["target_node_id"], previewed["request_digest"]
    assert previewed["outcome"] == "preview"
    assert db.execute("SELECT * FROM runtime_instance_intents").fetchall() == []
    if file_lane:
        foreign_recipe = tmp_path / "foreign-recipe.json"
        foreign_pool = "tts-batch" if lane == "file-asr" else "asr-batch"
        foreign_request = replace(original, binding=replace(original.binding, pool_id=foreign_pool))
        foreign_digest = _file_recipe(foreign_recipe, now, foreign_request, asr=lane == "file-asr")
        foreign_args = tuple(foreign_digest if arg == recipe_digest else arg for arg in args)
        foreign_preview = _call(
            database, {**env, recipe_variable: str(foreign_recipe)}, *foreign_args, "--preview"
        )
        assert foreign_preview.returncode == 2, (foreign_preview.stdout, foreign_preview.stderr)
    monkeypatch.setattr(runtime_controller_tls, "REQUEST", original)

    with (
        _login(database, "create", managed_runtime_intent_grants) as writer_dsn,
        ExitStack() as stack,
    ):
        env["SPEECHNEXUS_MANAGED_INTENT_DATABASE_URL"] = writer_dsn
        with psycopg.connect(writer_dsn, autocommit=True) as writer:
            writer.execute(
                sql.SQL("SET search_path TO {}, pg_catalog").format(sql.Identifier(database.schema))
            )
            for forbidden in (
                "UPDATE resource_pools SET owner_id = 'forbidden'",
                "UPDATE engine_instances SET ready_at_us = 1",
                "UPDATE runtime_instance_intents SET readiness_document = '{}'",
                "UPDATE runtime_intent_deliveries SET delivery_phase = 'acknowledged'",
                "SELECT request_document FROM submit_intents",
                "DELETE FROM runtime_instance_intents",
            ):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    writer.execute(forbidden)
        env["SPEECHNEXUS_MANAGED_INTENT_OWNER_ID"] = "old-owner"
        rejected = _call(database, env, *args, "--request-digest", request_digest)
        assert (
            rejected.returncode == 3
            and json.loads(rejected.stdout)["error_code"] == "stale_fencing_token"
        )
        assert db.execute("SELECT * FROM runtime_instance_intents").fetchall() == []
        assert db.execute("SELECT * FROM coordination_outbox").fetchall() == []
        env.update(owner_env)

        if lane == "file-asr":
            db.execute(
                "UPDATE resource_pools SET owner_expires_at_us = %s",
                (to_epoch_us(now - timedelta(seconds=1)),),
            )
            expired_owner = _call(database, env, *args, "--request-digest", request_digest)
            assert expired_owner.returncode == 3
            assert json.loads(expired_owner.stdout)["error_code"] == "stale_fencing_token"
            db.execute(
                "UPDATE resource_pools SET owner_expires_at_us = %s",
                (to_epoch_us(now + timedelta(minutes=10)),),
            )

            db.execute("UPDATE host_nodes SET topology_digest = %s", ("sha256:" + "e" * 64,))
            stale_topology = _call(database, env, *args, "--request-digest", request_digest)
            assert stale_topology.returncode == 3
            assert json.loads(stale_topology.stdout)["error_code"] == "recipe_mismatch"
            db.execute("UPDATE host_nodes SET topology_digest = %s", (TLS_HOST.topology_digest,))

            db.execute(
                "UPDATE host_nodes SET allocatable_unified_physical_memory_bytes = %s",
                (TLS_PLAN.peak.unified_physical_memory_bytes - 1,),
            )
            shortfall = _call(database, env, *args, "--request-digest", request_digest)
            assert shortfall.returncode == 3
            assert json.loads(shortfall.stdout)["error_code"] == "capacity_exhausted"
            db.execute(
                "UPDATE host_nodes SET allocatable_unified_physical_memory_bytes = %s",
                (TLS_HOST.capacity.unified_physical_memory_bytes,),
            )
            assert db.execute("SELECT * FROM runtime_instance_intents").fetchall() == []
            assert db.execute("SELECT * FROM coordination_outbox").fetchall() == []
            assert db.execute(
                "SELECT held_unified_physical_memory_bytes FROM host_nodes"
            ).fetchone() == {"held_unified_physical_memory_bytes": 0}

        # Inject a denied final write after the earlier statements have executed.
        role = sql.Identifier(f"{database.schema}_create")
        delivery = sql.Identifier(database.schema, "runtime_intent_deliveries")
        db.execute(sql.SQL("REVOKE INSERT (event_id) ON {} FROM {}").format(delivery, role))
        denied = _call(database, env, *args, "--request-digest", request_digest)
        assert denied.returncode == 3
        assert db.execute("SELECT * FROM runtime_instance_intents").fetchall() == []
        assert db.execute("SELECT * FROM runtime_instance_heads").fetchall() == []
        assert db.execute("SELECT * FROM coordination_outbox").fetchall() == []
        assert db.execute("SELECT held_cpu_decode_millicores FROM host_nodes").fetchall() == [
            {"held_cpu_decode_millicores": 0}
        ]
        db.execute(sql.SQL("GRANT INSERT (event_id) ON {} TO {}").format(delivery, role))

        original_write = _call(database, env, *args, "--request-digest", request_digest)
        assert original_write.returncode == 0, (original_write.stdout, original_write.stderr)
        assert json.loads(original_write.stdout)["outcome"] == "committed"
        assert db.execute("SELECT held_cpu_decode_millicores FROM host_nodes").fetchall() == [
            {"held_cpu_decode_millicores": TLS_PLAN.peak.cpu_decode_millicores}
        ]
        assert db.execute("SELECT delivery_phase FROM runtime_intent_deliveries").fetchall() == [
            {"delivery_phase": "unsent"}
        ]
        # Query the original from a fresh process without access to the recipe.
        query_env = {**env, recipe_variable: "", "SPEECHNEXUS_MANAGED_INTENT_OWNER_ID": ""}
        query = _call(
            database,
            query_env,
            "query",
            "--target-node-id",
            node,
            "--intent-id",
            original.intent_id,
            "--request-digest",
            request_digest,
        )
        assert query.returncode == 0 and json.loads(query.stdout)["outcome"] == "replayed"

        delivery_dsn = stack.enter_context(_login(database, "delivery", runtime_delivery_grants))
        cluster = FakeKubernetesCluster()
        cluster.pods_after_delete = 2
        cluster.exit_code_on_delete = 143
        clock = FakeClock()
        api = api_for(tmp_path, cluster)
        stack.callback(api.close)

        def runtime(store: SqliteIntentStore) -> KubernetesNodeRuntime:
            return KubernetesNodeRuntime(
                api=api,
                node_id=node,
                stop_checkpoints=store,
                settings=KubernetesRuntimeSettings(namespace=NAMESPACE),
                monotonic=clock.monotonic,
                sleep=clock.sleep,
            )

        controller = stack.enter_context(
            controller_server(
                tmp_path / "controller",
                controller_tls,
                runtime_factory=runtime if checkpointed else None,
            )
        )
        worker_env = {
            **os.environ,
            "SPEECHNEXUS_PROCESS_ROLE": "job-worker",
            "SPEECHNEXUS_NODE_ID": "application-test",
            "SPEECHNEXUS_INSTANCE_ID": "delivery-test",
            "SPEECHNEXUS_RUNTIME_DELIVERY_DATABASE_URL": delivery_dsn,
            "SPEECHNEXUS_RUNTIME_DELIVERY_DATABASE_SCHEMA": database.schema,
            "SPEECHNEXUS_RUNTIME_DELIVERY_TARGET_NODE_ID": node,
            "SPEECHNEXUS_RUNTIME_DELIVERY_CONTROLLER_ADDRESS": controller.endpoint.address,
            "SPEECHNEXUS_RUNTIME_DELIVERY_CONTROLLER_PORT": str(controller.endpoint.port),
            "SPEECHNEXUS_RUNTIME_DELIVERY_CONTROLLER_TOKEN": controller.endpoint.bearer_token,
            "SPEECHNEXUS_RUNTIME_DELIVERY_CA_FILE": str(controller_tls.certificate),
        }
        _run_worker(worker_env)
        assert controller.methods.count("POST") == 1
        assert json.loads(controller.request_bodies[0])["intent_id"] == original.intent_id
        assert db.execute("SELECT delivery_phase FROM runtime_intent_deliveries").fetchall() == [
            {"delivery_phase": "acknowledged"}
        ]
        assert db.execute("SELECT intent_state FROM runtime_instance_intents").fetchall() == [
            {"intent_state": "pending"}
        ]

        with speech_pool(
            os.environ["SPEECHNEXUS_TEST_DATABASE_URL"], schema=database.schema
        ) as pool:
            port = PostgresRuntimeTransactions(pool)
            fact = port.query_runtime_intent(original.identity, request_digest=request_digest).fact
            assert fact is not None
            failed = request_to_wire(fact.request)
            del failed["deadline_at"]
            failed.update(
                intent_state="failed",
                observed_instance_state="failed",
                error_code="runtime_start_failed",
                created_at=now.isoformat(),
                updated_at=now.isoformat(),
            )
            assert port.observe_runtime(_command(failed)).outcome == "committed"
        stop_args = (
            "stop",
            "--target-node-id",
            node,
            "--prepare-intent-id",
            original.intent_id,
            "--prepare-request-digest",
            request_digest,
            "--intent-id",
            "stop-reviewed",
            "--fencing-token",
            str(_FENCE),
            "--expected-head-version",
            "1",
            "--deadline-at",
            (now + timedelta(minutes=5)).isoformat(),
        )
        no_recipe = {**env, recipe_variable: ""}
        if lane == "file-tts":
            db.execute(
                "UPDATE engine_instances SET management_mode = 'external' WHERE instance_id = %s",
                (original.instance_id,),
            )
            external_stop = _call(database, no_recipe, *stop_args, "--preview")
            assert (
                external_stop.returncode == 3
                and json.loads(external_stop.stdout)["error_code"] == "reconciliation_required"
            )
            assert db.execute(
                "SELECT current_stop_intent_id FROM runtime_instance_heads"
            ).fetchall() == [{"current_stop_intent_id": None}]
            db.execute(
                "UPDATE engine_instances SET management_mode = 'managed' WHERE instance_id = %s",
                (original.instance_id,),
            )
        stop_preview = _call(database, no_recipe, *stop_args, "--preview")
        assert stop_preview.returncode == 0, (stop_preview.stdout, stop_preview.stderr)
        stop_digest = json.loads(stop_preview.stdout)["request_digest"]
        stopped = _call(database, no_recipe, *stop_args, "--request-digest", stop_digest)
        assert stopped.returncode == 0, (stopped.stdout, stopped.stderr)
        assert json.loads(stopped.stdout)["intent_state"] == "pending"
        _run_worker(worker_env)
        assert controller.methods.count("POST") == 2
        delivered_stop = json.loads(controller.request_bodies[1])
        assert (delivered_stop["action"], delivered_stop["intent_id"]) == ("stop", "stop-reviewed")
        for key in ("instance_id", "instance_generation", "reserved_memory", "binding_revision_id"):
            assert delivered_stop[key] == failed[key]
        assert (
            db.execute("SELECT delivery_phase FROM runtime_intent_deliveries").fetchall()
            == [{"delivery_phase": "acknowledged"}] * 2
        )
        assert db.execute(
            "SELECT instance_state, base_budget_kind FROM engine_instances"
        ).fetchall() == [{"instance_state": "draining", "base_budget_kind": "peak"}]
        assert db.execute("SELECT held_cpu_decode_millicores FROM host_nodes").fetchall() == [
            {"held_cpu_decode_millicores": TLS_PLAN.peak.cpu_decode_millicores}
        ]
        if checkpointed:
            assert [call["body"]["preconditions"] for call in cluster.deletes] == [{"uid": POD_UID}]
            assert not cluster.pods
        else:
            legacy = controller.store.get("stop-reviewed")
            assert legacy is not None and legacy.intent_state.value == "succeeded"
        _settle_stop(database, controller, stop_digest, checkpointed=checkpointed)

        if lane == "file-asr":
            head = db.execute("SELECT version FROM runtime_instance_heads").fetchone()
            assert head is not None
            successor = (
                *prepare_args,
                "--generation",
                "2",
                "--intent-id",
                "prepare-successor",
                "--expected-head-version",
                str(head["version"]),
            )
            next_preview = _call(database, env, *successor, "--preview")
            assert next_preview.returncode == 0, (next_preview.stdout, next_preview.stderr)
            next_digest = json.loads(next_preview.stdout)["request_digest"]
            next_write = _call(database, env, *successor, "--request-digest", next_digest)
            assert next_write.returncode == 0, (next_write.stdout, next_write.stderr)
            assert json.loads(next_write.stdout)["outcome"] == "committed"
            assert db.execute(
                "SELECT instance_generation, base_budget_kind FROM engine_instances"
                " ORDER BY instance_generation"
            ).fetchall() == [
                {"instance_generation": 1, "base_budget_kind": "released"},
                {"instance_generation": 2, "base_budget_kind": "peak"},
            ]


def test_file_asr_stop_preserves_the_original_generation_and_budget(database: Database) -> None:
    db = database.admin
    db.execute(sql.SQL("SET search_path TO {}, pg_catalog").format(sql.Identifier(database.schema)))
    now = datetime.now(UTC) - timedelta(seconds=1)
    deadline = RuntimeDeadline((now + timedelta(minutes=5)).isoformat())
    binding = replace(TLS_PLAN.binding, pool_id="asr-batch")
    plan = replace(
        TLS_PLAN,
        binding=binding,
        service_class="batch",
        loading_policy="resident",
        realtime_reserved_slots=0,
    )
    original = replace(
        TLS_COMMAND.request,
        binding=binding,
        instance_generation=11,
        intent_id="prepare-asr-batch",
        deadline=deadline,
    )
    _seed(database, original, now, service_class=plan.service_class)
    with speech_pool(os.environ["SPEECHNEXUS_TEST_DATABASE_URL"], schema=database.schema) as pool:
        port = PostgresRuntimeTransactions(pool)
        created = port.create_runtime_intent(
            replace(TLS_COMMAND, request=original, approved_plan=plan)
        )
        assert created.outcome == "committed" and created.fact is not None
        wire = request_to_wire(original)
        del wire["deadline_at"]
        wire.update(
            intent_state="succeeded",
            observed_instance_state="ready",
            created_at=now.isoformat(),
            updated_at=now.isoformat(),
        )
        receipt = VerifiedRuntimeReadiness(
            binding,
            original.instance_id,
            original.instance_generation,
            original.fencing_token,
            plan.topology_digest,
            plan.qualification_digest,
            "sha256:" + "e" * 64,
            to_epoch_us(now),
            to_epoch_us(now + timedelta(minutes=5)),
        )
        ready = port.observe_runtime(_command(wire, receipt=receipt))
        assert ready.outcome == "committed"

    stop_args = (
        "stop",
        "--target-node-id",
        binding.target_node_id,
        "--prepare-intent-id",
        original.intent_id,
        "--prepare-request-digest",
        created.fact.request_digest,
        "--intent-id",
        "stop-asr-batch",
        "--fencing-token",
        str(original.fencing_token),
        "--expected-head-version",
        "1",
        "--deadline-at",
        deadline.text,
    )
    with _login(database, "asr_stop", managed_runtime_intent_grants) as dsn:
        env = {
            "SPEECHNEXUS_MANAGED_INTENT_DATABASE_URL": dsn,
            "SPEECHNEXUS_MANAGED_INTENT_OWNER_ID": _OWNER,
        }
        preview = _call(database, env, *stop_args, "--preview")
        assert preview.returncode == 0, (preview.stdout, preview.stderr)
        previewed = json.loads(preview.stdout)
        assert previewed["outcome"] == "preview"
        assert db.execute(
            "SELECT current_stop_intent_id FROM runtime_instance_heads"
        ).fetchall() == [{"current_stop_intent_id": None}]
        committed = _call(
            database, env, *stop_args, "--request-digest", previewed["request_digest"]
        )
        assert committed.returncode == 0, (committed.stdout, committed.stderr)
        assert json.loads(committed.stdout)["intent_state"] == "pending"

    recorded = db.execute(
        "SELECT request_document FROM runtime_instance_intents WHERE intent_id = 'stop-asr-batch'"
    ).fetchone()
    assert recorded is not None
    stop, original_plan, _ = decode_record(recorded["request_document"])
    assert stop.request == replace(original, intent_id="stop-asr-batch", action="stop")
    assert original_plan == plan
    assert db.execute(
        "SELECT instance_state, base_budget_kind FROM engine_instances"
    ).fetchall() == [{"instance_state": "draining", "base_budget_kind": "steady"}]
    host = db.execute("SELECT * FROM host_nodes").fetchone()
    assert host is not None
    assert tuple(host["held_" + dimension] for dimension in DIMENSIONS) == plan.steady.values

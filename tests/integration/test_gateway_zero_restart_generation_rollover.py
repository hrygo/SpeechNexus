"""Real-PostgreSQL zero-restart generation rollover and write-barrier integration tests (S2.1)."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo
from pydantic import SecretStr
from tests.fake.execution import ScriptedAbort, ScriptedEngine
from tests.integration.test_coordination_foundation import DIGEST, Foundation
from tests.integration.test_gateway_submit_http import HEADERS, SUBMIT_PATH, TOKEN, contract_command
from tests.integration.test_publications_storage import DEFINITION, create_binding
from tests.support.execution_reader_database import ReaderFoundation
from tests.support.execution_reader_database import reader_foundation as reader_foundation

from speechnexus_backend.speech.infrastructure.gateway_abort_intent_schema import (
    gateway_abort_grants,
    gateway_binding_barrier_grants,
)
from speechnexus_backend.speech.infrastructure.gateway_query_grants import (
    gateway_keyed_lock_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_session_fence_schema import (
    gateway_realtime_fence_grants,
)
from speechnexus_gateway.app import _build_control, create_app
from speechnexus_gateway.application.abort_execution import ExecutionAbortService
from speechnexus_gateway.application.submit_execution import SubmitExecutionService
from speechnexus_gateway.domain.canonical import command_digest
from speechnexus_gateway.infrastructure.submit_sql import to_unix_micros
from speechnexus_gateway.settings import Settings
from speechnexus_node_controller.infrastructure.engine_credentials import (
    derive_generation_api_key,
    derive_target_key,
)

pytestmark = pytest.mark.integration

ROOT_KEY_HEX = "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f"
SERVED_MODEL = "qwen3-asr-06b-test"
BINDING_REV = "binding-test"


@contextmanager
def _mock_v2_engine_server() -> Iterator[tuple[int, dict[str, str]]]:
    """Local loopback HTTP server enforcing active Tier-2 Bearer authentication."""
    expected = {"token": ""}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path != "/v1/models":
                self.send_response(404)
                self.end_headers()
                return
            auth = self.headers.get("Authorization", "")
            if auth != f"Bearer {expected['token']}":
                body = b'{"error":"unauthorized"}'
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            payload = json.dumps(
                {"object": "list", "data": [{"object": "model", "id": SERVED_MODEL}]}
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield int(server.server_address[1]), expected
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _prepare_gateway_writer_grants(foundation: Foundation) -> None:
    db = foundation.database
    create_binding(db.admin, DEFINITION)
    db.query(f"UPDATE speech_binding_revisions SET revision_id='{BINDING_REV}'")
    db.query(
        "INSERT INTO speech_publications (kind,object_id,revision,revision_id,published_at_us) "
        f"VALUES ('binding','tts-quality','1','{BINDING_REV}',1)"
    )
    for statement in (
        *gateway_binding_barrier_grants(db.schema, foundation.gateway_role),
        *gateway_keyed_lock_grants(db.schema, foundation.gateway_role),
        *gateway_realtime_fence_grants(db.schema, foundation.gateway_role),
        *gateway_abort_grants(db.schema, foundation.gateway_role),
    ):
        db.query(statement)


def _seed_generation_and_lease(
    foundation: Foundation,
    *,
    generation: int,
    lease_id: str,
    attempt_id: str,
    ready_at_us: int = 1_000_000,
    pool_id: str = "tts-realtime",
) -> datetime:
    db = foundation.database
    deadline = datetime.now(UTC) + timedelta(minutes=10)
    deadline_us = to_unix_micros(deadline)
    db.query("UPDATE workspace_quotas SET max_attempts = 20")
    db.query(
        "UPDATE host_nodes SET allocatable_unified_physical_memory_bytes = 100 "
        "WHERE host_node_id = 'host-test'"
    )
    existing = db.query(
        "SELECT 1 FROM engine_instances "
        "WHERE instance_id='instance-test' AND instance_generation=%s",
        (generation,),
    )
    if not existing:
        db.query(
            "INSERT INTO engine_instances (instance_id, instance_generation, host_node_id, "
            "pool_id, gateway_id, binding_revision_id, manifest_id, approved_template_id, "
            "management_mode, loading_policy, config_digest, instance_state, max_slots, "
            "held_slots, ready_at_us) VALUES ('instance-test', %s, 'host-test', %s, "
            "'gateway-test', %s, 'manifest-test', 'template-test', 'managed', 'on_demand', "
            "%s, 'ready', 8, 1, %s)",
            (generation, pool_id, BINDING_REV, DIGEST, ready_at_us),
        )
    db.query(
        "UPDATE runtime_instance_heads SET current_generation = %s, "
        "generation_high_water = GREATEST(generation_high_water, %s) "
        "WHERE instance_id = 'instance-test'",
        (generation, generation),
    )
    db.query(
        "INSERT INTO admission_attempts (operation_id, attempt_id, workspace_id, "
        "binding_revision_id, manifest_id, recipe_digest, policy_revision_id, service_class, "
        "request_digest, required_stage_ids) VALUES ('operation-test', %s, 'workspace-test', "
        "%s, 'manifest-test', %s, 'policy-test', 'realtime', %s, '[\"stage-main\"]')",
        (attempt_id, BINDING_REV, DIGEST, DIGEST),
    )
    db.query(
        "INSERT INTO admission_leases (lease_id, operation_id, attempt_id, stage_id, "
        "host_node_id, instance_id, instance_generation, pool_id, gateway_id, fencing_token, "
        "reserved_slots, deadline_at_us, reserved_unified_physical_memory_bytes) VALUES "
        "(%s, 'operation-test', %s, 'stage-main', 'host-test', 'instance-test', %s, "
        "%s, 'gateway-test', 1, 1, %s, 1)",
        (lease_id, attempt_id, generation, pool_id, deadline_us),
    )
    return deadline


def _submit_payload(
    *,
    submit_intent_id: str,
    lease_id: str,
    attempt_id: str,
    generation: int,
    deadline: datetime,
    pool_id: str = "tts-realtime",
) -> dict[str, Any]:
    command = contract_command()
    return {
        "submit_intent_id": submit_intent_id,
        "lease_id": lease_id,
        "operation_id": "operation-test",
        "attempt_id": attempt_id,
        "stage_id": "stage-main",
        "workspace_id": "workspace-test",
        "pool_id": pool_id,
        "host_node_id": "host-test",
        "gateway_id": "gateway-test",
        "instance_id": "instance-test",
        "instance_generation": generation,
        "binding_revision_id": BINDING_REV,
        "policy_revision_id": "policy-test",
        "voice_revision_id": None,
        "fencing_token": 1,
        "command_digest": command_digest(command),
        "command": command,
        "deadline_at": deadline.isoformat(),
        "max_output_audio_ms": 2000,
        "sample_rate_hz": 24000,
    }


def test_zero_restart_generation_rollover_readiness_void_barrier_and_fail_closed_503(
    reader_foundation: ReaderFoundation,
    tmp_path: Path,
) -> None:
    foundation = reader_foundation.foundation
    db = foundation.database
    _prepare_gateway_writer_grants(foundation)
    query_dsn = reader_foundation.query_database_url.get_secret_value()
    writer_dsn = make_conninfo(
        db.url, user=foundation.gateway_role, password="synthetic_foundation_test"
    )
    # 1. Part A: Live ASGI v2 credential-free descriptor + /engine-readiness rollover 13 -> 14
    db.query(
        "INSERT INTO resource_pools (pool_id, service_class, pool_state) "
        "VALUES ('asr-realtime', 'realtime', 'active')"
    )
    target_key_asr = derive_target_key(
        ROOT_KEY_HEX,
        host_node_id="host-test",
        gateway_id="gateway-test",
        pool_id="asr-realtime",
        instance_id="instance-asr-v2",
    )
    db.query(
        "INSERT INTO engine_instances (instance_id, instance_generation, host_node_id, "
        "pool_id, gateway_id, binding_revision_id, manifest_id, approved_template_id, "
        "management_mode, loading_policy, config_digest, instance_state, max_slots, "
        "held_slots, ready_at_us) VALUES ('instance-asr-v2', 13, 'host-test', "
        "'asr-realtime', 'gateway-test', %s, 'manifest-test', "
        "'template-test', 'managed', "
        "'on_demand', %s, 'ready', 4, 0, 1000)",
        (BINDING_REV, DIGEST),
    )
    db.query(
        "INSERT INTO runtime_instance_heads "
        "(instance_id, current_generation, generation_high_water) "
        "VALUES ('instance-asr-v2', 13, 13)"
    )

    with _mock_v2_engine_server() as (engine_port, expected_engine_token):
        expected_engine_token["token"] = derive_generation_api_key(
            target_key_asr,
            instance_generation=13,
            binding_revision_id=BINDING_REV,
        )
        v2_endpoint_path = tmp_path / "realtime-asr-v2.json"
        v2_endpoint_path.write_text(
            json.dumps(
                {
                    "protocol": "vllm_api_key_v2",
                    "target": {
                        "host_node_id": "host-test",
                        "gateway_id": "gateway-test",
                        "pool_id": "asr-realtime",
                        "instance_id": "instance-asr-v2",
                        "binding_revision_id": BINDING_REV,
                    },
                    "address": "127.0.0.1",
                    "port": engine_port,
                    "served_model": SERVED_MODEL,
                }
            ),
            encoding="utf-8",
        )
        v2_endpoint_path.chmod(0o600)
        lock_dir_a = tmp_path / "ingress-a"
        lock_dir_a.mkdir()

        live_settings = Settings(
            control_database_url=SecretStr(writer_dsn),
            control_query_database_url=SecretStr(query_dsn),
            control_schema=db.schema,
            node_id="host-test",
            gateway_id="gateway-test",
            component_token=SecretStr(TOKEN),
            ingress_lock_directory=lock_dir_a,
            instance_target_key=SecretStr(target_key_asr),
            realtime_asr_endpoint_file=v2_endpoint_path,
        )
        live_app = create_app(settings=live_settings)
        with TestClient(live_app) as client:
            r13 = client.get(
                "/internal/v1/realtime-readiness-observation/asr-realtime",
                headers=HEADERS,
            )
            assert r13.status_code == 200, r13.text
            assert r13.json()["instance_generation"] == 13

            # Advance ledger 13 -> 14 and switch mock engine key; DO NOT restart gateway!
            db.query(
                "INSERT INTO engine_instances (instance_id, instance_generation, host_node_id, "
                "pool_id, gateway_id, binding_revision_id, manifest_id, approved_template_id, "
                "management_mode, loading_policy, config_digest, instance_state, max_slots, "
                "held_slots, ready_at_us) VALUES ('instance-asr-v2', 14, 'host-test', "
                "'asr-realtime', 'gateway-test', %s, 'manifest-test', "
                "'template-test', 'managed', "
                "'on_demand', %s, 'ready', 4, 0, 2000)",
                (BINDING_REV, DIGEST),
            )
            db.query(
                "UPDATE runtime_instance_heads "
                "SET current_generation = 14, generation_high_water = 14 "
                "WHERE instance_id = 'instance-asr-v2'"
            )
            expected_engine_token["token"] = derive_generation_api_key(
                target_key_asr,
                instance_generation=14,
                binding_revision_id=BINDING_REV,
            )
            # Trigger projector refresh via generation 14 projection -> zero restart!
            live_app.state.generation_projector.verify_and_project(
                "instance-asr-v2",
                requested_generation=14,
                requested_binding_revision_id=BINDING_REV,
            )
            r14 = client.get(
                "/internal/v1/realtime-readiness-observation/asr-realtime",
                headers=HEADERS,
            )
            assert r14.status_code == 200, r14.text
            assert r14.json()["instance_generation"] == 14

    # 2. Part B: Full HTTP submit pre-filter rollover (13 -> 14), stale 13 rejection,
    # write-transaction runtime_readiness_voids barrier (even with PINNED_GENERATION_OVERRIDE!),
    # and fail-closed 503 when sn_gateway_query is unreachable.
    target_key_tts = derive_target_key(
        ROOT_KEY_HEX,
        host_node_id="host-test",
        gateway_id="gateway-test",
        pool_id="tts-realtime",
        instance_id="instance-test",
    )
    deadline_13 = _seed_generation_and_lease(
        foundation,
        generation=13,
        lease_id="lease-gen-13",
        attempt_id="attempt-gen-13",
        ready_at_us=1_000_000,
    )
    lock_dir_b = tmp_path / "ingress-b"
    lock_dir_b.mkdir()
    submit_settings = Settings(
        control_database_url=SecretStr(writer_dsn),
        control_query_database_url=SecretStr(query_dsn),
        control_schema=db.schema,
        node_id="host-test",
        gateway_id="gateway-test",
        component_token=SecretStr(TOKEN),
        ingress_lock_directory=lock_dir_b,
        instance_target_key=SecretStr(target_key_tts),
    )
    (
        barrier_svc,
        query_svc,
        drain_svc,
        ownership,
        pools,
        worker,
        ingress,
        ledger,
    ) = _build_control(submit_settings)
    assert pools.projector is not None
    projector = pools.projector
    engine = ScriptedEngine()
    abort = ScriptedAbort()
    submit_svc = SubmitExecutionService(
        ledger=ledger,
        ingress=ingress,
        dispatch=engine,
        observation=engine,
        generation_projector=projector,
        projected_instances=frozenset({"instance-test"}),
    )
    abort_svc = ExecutionAbortService(
        ingress=ingress,
        ledger=ledger,
        abort=abort,
        durable_abort_enabled=True,
    )
    submit_app = create_app(
        settings=submit_settings,
        barrier_control=barrier_svc,
        execution_query=query_svc,
        instance_drain=drain_svc,
        submit_execution=submit_svc,
        abort_execution=abort_svc,
    )
    try:
        with TestClient(submit_app) as client:
            # Submit at generation 13 succeeds and populates the 5s projector cache.
            resp_13 = client.post(
                SUBMIT_PATH,
                headers=HEADERS,
                json=_submit_payload(
                    submit_intent_id="submit-gen-13-ok",
                    lease_id="lease-gen-13",
                    attempt_id="attempt-gen-13",
                    generation=13,
                    deadline=deadline_13,
                ),
            )
            assert resp_13.status_code == 200, resp_13.text
            assert engine.dispatch_count == 1

            # Advance ledger 13 -> 14 inside the 5s cache window (zero restart!).
            deadline_14 = _seed_generation_and_lease(
                foundation,
                generation=14,
                lease_id="lease-gen-14-a",
                attempt_id="attempt-gen-14-a",
                ready_at_us=2_000_000,
            )
            resp_14 = client.post(
                SUBMIT_PATH,
                headers=HEADERS,
                json=_submit_payload(
                    submit_intent_id="submit-gen-14-ok",
                    lease_id="lease-gen-14-a",
                    attempt_id="attempt-gen-14-a",
                    generation=14,
                    deadline=deadline_14,
                ),
            )
            assert resp_14.status_code == 200, resp_14.text
            assert engine.dispatch_count == 2

            # Delayed stale generation 13 submit is rejected by pre-filter with 409!
            resp_stale = client.post(
                SUBMIT_PATH,
                headers=HEADERS,
                json=_submit_payload(
                    submit_intent_id="submit-gen-13-stale",
                    lease_id="lease-gen-13",
                    attempt_id="attempt-gen-13",
                    generation=13,
                    deadline=deadline_13,
                ),
            )
            assert resp_stale.status_code == 409, resp_stale.text
            assert "stale_instance_generation" in resp_stale.json()["error"]["message"]
            assert (
                db.query(
                    "SELECT count(*) AS n FROM submit_intents "
                    "WHERE submit_intent_id='submit-gen-13-stale'"
                )[0]["n"]
                == 0
            )

            # Insert runtime_readiness_voids for gen 14 -> write transaction rejects immediately
            # inside the 5s projector cache window AND even with pinned_generation_override!
            deadline_14_void = _seed_generation_and_lease(
                foundation,
                generation=14,
                lease_id="lease-gen-14-void",
                attempt_id="attempt-gen-14-void",
                ready_at_us=2_000_000,
            )
            db.query(
                "INSERT INTO runtime_readiness_voids (instance_id, instance_generation, "
                "observed_generation, void_source, reason, voided_at_us, document) VALUES "
                "('instance-test', 14, 15, 'readiness_renewal', 'generation_mismatch', "
                "2500000, '{\"synthetic_void\":true}')"
            )
            pinned_override = parse_override_for_test()
            projector._pinned.update(pinned_override)
            try:
                resp_voided = client.post(
                    SUBMIT_PATH,
                    headers=HEADERS,
                    json=_submit_payload(
                        submit_intent_id="submit-gen-14-voided",
                        lease_id="lease-gen-14-void",
                        attempt_id="attempt-gen-14-void",
                        generation=14,
                        deadline=deadline_14_void,
                    ),
                )
                assert resp_voided.status_code == 409, resp_voided.text
                assert resp_voided.json()["error"]["code"] == "instance_draining"
                assert (
                    db.query(
                        "SELECT count(*) AS n FROM submit_intents "
                        "WHERE submit_intent_id='submit-gen-14-voided'"
                    )[0]["n"]
                    == 0
                )

                # A newer engine_readiness_renewals receipt lifts the active readiness void.
                db.query(
                    "INSERT INTO runtime_instance_intents "
                    "(target_node_id, intent_id, instance_id, "
                    "instance_generation, action, request_digest, "
                    "request_document, intent_state) VALUES "
                    "('host-test', 'prepare-14', 'instance-test', 14, "
                    "'prepare', %s, '{}', 'succeeded')",
                    (DIGEST,),
                )
                db.query(
                    "INSERT INTO engine_readiness_renewals (renewal_id, instance_id, "
                    "instance_generation, renewal_seq, target_node_id, "
                    "initial_prepare_intent_id, "
                    "previous_receipt_digest, verified_at_us, request_digest, "
                    "request_document, "
                    "receipt_document) VALUES ('renewal-14-1', 'instance-test', 14, 1, "
                    "'host-test', 'prepare-14', %s, 3000000, %s, '{}', '{}')",
                    (DIGEST, DIGEST),
                )
                resp_renewed = client.post(
                    SUBMIT_PATH,
                    headers=HEADERS,
                    json=_submit_payload(
                        submit_intent_id="submit-gen-14-renewed",
                        lease_id="lease-gen-14-void",
                        attempt_id="attempt-gen-14-void",
                        generation=14,
                        deadline=deadline_14_void,
                    ),
                )
                assert resp_renewed.status_code == 200, resp_renewed.text
            finally:
                projector._pinned.clear()

            # Close reader pool and request gen 15 -> fail-closed 503 (0 writes).
            voids_before = db.query("SELECT count(*) AS n FROM runtime_readiness_voids")[0]["n"]
            submits_before = db.query("SELECT count(*) AS n FROM submit_intents")[0]["n"]
            pools._reader.close()
            resp_503 = client.post(
                SUBMIT_PATH,
                headers=HEADERS,
                json=_submit_payload(
                    submit_intent_id="submit-gen-15-unavailable",
                    lease_id="lease-gen-14-void",
                    attempt_id="attempt-gen-14-void",
                    generation=15,
                    deadline=deadline_14_void,
                ),
            )
            assert resp_503.status_code == 503, resp_503.text
            assert resp_503.json()["error"]["code"] == "control_store_unavailable"
            assert (
                db.query("SELECT count(*) AS n FROM runtime_readiness_voids")[0]["n"]
                == voids_before
            )
            assert (
                db.query("SELECT count(*) AS n FROM submit_intents")[0]["n"] == submits_before
            )
    finally:
        if worker is not None:
            worker.close()
        pools.close()
        ownership.close()


def parse_override_for_test() -> dict[str, Any]:
    from speechnexus_gateway.domain.target_credentials import parse_pinned_generation_overrides

    return parse_pinned_generation_overrides(
        json.dumps(
            {
                "instance-test": {
                    "instance_generation": 14,
                    "binding_revision_id": BINDING_REV,
                }
            }
        )
    )

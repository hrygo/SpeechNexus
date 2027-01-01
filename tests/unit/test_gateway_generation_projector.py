"""Unit tests for WS-4 / S2.1 two-tier HMAC-SHA256 derivation and LedgerGenerationProjector."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from speechnexus_gateway.application.generation_projector import (
    LedgerGenerationHead,
    LedgerGenerationProjector,
    StaleInstanceGenerationError,
)
from speechnexus_gateway.domain.asr import AsrExecutionTarget
from speechnexus_gateway.domain.submission import (
    InstanceDrainingError,
    InstanceGenerationMismatchError,
)
from speechnexus_gateway.domain.target_credentials import (
    TargetKeyRing,
    TargetKeySlot,
    derive_generation_api_key,
    load_target_key_slots_file,
    parse_pinned_generation_overrides,
)
from speechnexus_gateway.infrastructure.private_engine_endpoint import (
    bind_endpoint_projector,
    load_controlled_endpoint_descriptor,
    unbind_endpoint_projector,
)
from speechnexus_gateway.infrastructure.submit_sql import create_submit_in_transaction
from speechnexus_gateway.infrastructure.vllm_asr import (
    VllmAsrEndpoint,
    load_controlled_asr_endpoint,
)
from speechnexus_gateway.infrastructure.vllm_readiness import probe_model_directory
from speechnexus_node_controller.domain.intents import (
    MemoryArchitecture,
    RuntimeActionKind,
    RuntimeInstanceIntentRequest,
    RuntimeMemoryReservation,
    RuntimeMemoryVector,
)
from speechnexus_node_controller.domain.templates import EngineAuthKind
from speechnexus_node_controller.infrastructure.engine_credentials import (
    EngineCredentials,
    derive_target_key,
)
from speechnexus_node_controller.infrastructure.engine_credentials import (
    derive_generation_api_key as controller_derive_generation_api_key,
)
from tests.unit.gateway.test_submit_ledger_sql import INTENT, NOW, StubCursor, authority_row

ROOT = Path(__file__).resolve().parents[2]
RENDER_ENDPOINT = ROOT / "deploy/cluster/render-endpoint.py"
RENDER_GATEWAY_ENDPOINT = ROOT / "deploy/cluster/render-gateway-endpoint.py"

ROOT_KEY_HEX = "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f"
EXPECTED_TIER1_TARGET_KEY = "cb2e792091e9c38d62cfc6c6d771f4a3d3da1e7871e04fdf6de566ff8fd0512b"
EXPECTED_TIER2_VLLM_API_KEY = "91d37a1f6bfc4121fe2553e73ae7afb675119d25e9aaff09ba3837bae43c00ee"
EXPECTED_LEGACY_V1_KEY = "706124da577c4464b5bff275d2c777a6b574038cf90a39e5d84def24ad860ee9"


def _load_render_endpoint() -> Any:
    spec = importlib.util.spec_from_file_location("render_endpoint_s21", RENDER_ENDPOINT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_two_tier_cryptographic_vectors_match_ws4_spec() -> None:
    target_key_hex = derive_target_key(
        ROOT_KEY_HEX,
        host_node_id="node-megacube-gb10",
        gateway_id="gw-compute-1",
        pool_id="realtime_asr_pool",
        instance_id="instance-asr-1",
    )
    assert target_key_hex == EXPECTED_TIER1_TARGET_KEY

    controller_v2 = controller_derive_generation_api_key(
        target_key_hex,
        instance_generation=14,
        binding_revision_id="brev-asr-06b-r1",
    )
    gateway_v2 = derive_generation_api_key(
        target_key_hex,
        instance_generation=14,
        binding_revision_id="brev-asr-06b-r1",
    )
    assert controller_v2 == EXPECTED_TIER2_VLLM_API_KEY
    assert gateway_v2 == EXPECTED_TIER2_VLLM_API_KEY

    assert (
        EngineCredentials("00" * 32).for_target(
            host_node_id="node-local-1",
            gateway_id="gateway-local-1",
            pool_id="asr-batch",
            instance_id="instance-asr-1",
            instance_generation=1,
            binding_revision_id="binding-asr-v1",
        )
        == EXPECTED_LEGACY_V1_KEY
    )
    creds = EngineCredentials(ROOT_KEY_HEX)
    request = RuntimeInstanceIntentRequest(
        intent_id="intent-s21-1",
        target_node_id="node-megacube-gb10",
        pool_id="asr-realtime",
        gateway_id="gw-compute-1",
        instance_id="instance-asr-1",
        instance_generation=14,
        approved_template_id="tpl-asr-1",
        binding_revision_id="brev-asr-06b-r1",
        manifest_id="manifest-asr-1",
        config_digest="sha256:" + "a" * 64,
        action=RuntimeActionKind.PREPARE,
        fencing_token=1,
        reserved_memory=RuntimeMemoryReservation(
            architecture=MemoryArchitecture.UNIFIED_MEMORY,
            peak=RuntimeMemoryVector(unified_memory_bytes=1024),
            steady=RuntimeMemoryVector(unified_memory_bytes=512),
        ),
        deadline_at=datetime.now(UTC) + timedelta(minutes=5),
    )
    expected_asr_rt = derive_generation_api_key(
        creds.target_key_for(
            host_node_id="node-megacube-gb10",
            gateway_id="gw-compute-1",
            pool_id="asr-realtime",
            instance_id="instance-asr-1",
        ),
        instance_generation=14,
        binding_revision_id="brev-asr-06b-r1",
    )
    assert creds.for_instance(request, auth_kind=EngineAuthKind.VLLM_API_KEY_V2) == expected_asr_rt


def test_projector_ttl_cache_immediate_singleflight_rollover_and_dos_throttle() -> None:
    now = [100.0]
    barrier = threading.Event()
    entered = threading.Event()
    generation = [13]
    reads = [0]
    block = [False]

    class FakeReader:
        def read_head(self, instance_id: str) -> LedgerGenerationHead | None:
            reads[0] += 1
            if block[0]:
                entered.set()
                barrier.wait(timeout=2.0)
            return LedgerGenerationHead(
                instance_id=instance_id,
                current_generation=generation[0],
                binding_revision_id="brev-asr-06b-r1",
            )

    ring = TargetKeyRing({"instance-asr-1": TargetKeySlot(current=EXPECTED_TIER1_TARGET_KEY)})
    projector = LedgerGenerationProjector(
        reader=FakeReader(),
        key_ring=ring,
        ttl_seconds=5.0,
        min_refresh_interval_seconds=0.2,
        clock=lambda: now[0],
    )

    first = projector.verify_and_project(
        "instance-asr-1",
        requested_generation=13,
        requested_binding_revision_id="brev-asr-06b-r1",
    )
    assert first.instance_generation == 13
    assert reads[0] == 1

    # Within 5s TTL, another gen=13 request hits cache with zero DB reads.
    now[0] = 102.0
    second = projector.verify_and_project(
        "instance-asr-1",
        requested_generation=13,
        requested_binding_revision_id="brev-asr-06b-r1",
    )
    assert second == first
    assert reads[0] == 1

    # Ledger advances 13 -> 14 inside the 5s cache window; 4 callers coalesce into 1 read.
    generation[0] = 14
    block[0] = True
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [
            pool.submit(
                projector.verify_and_project,
                "instance-asr-1",
                requested_generation=14,
                requested_binding_revision_id="brev-asr-06b-r1",
            )
            for _ in range(4)
        ]
        assert entered.wait(timeout=1.0)
        barrier.set()
        results = [future.result(timeout=2.0) for future in futures]

    block[0] = False
    assert reads[0] == 2
    for projected in results:
        assert projected.instance_generation == 14
        assert projected.bearer_token == EXPECTED_TIER2_VLLM_API_KEY

    # Stale generation 13 now fails immediately without touching the reader.
    with pytest.raises(StaleInstanceGenerationError) as exc_info:
        projector.verify_and_project(
            "instance-asr-1",
            requested_generation=13,
            requested_binding_revision_id="brev-asr-06b-r1",
        )
    assert exc_info.value.code == "stale_instance_generation"
    assert reads[0] == 2

    # Unadvanced speculative generation 99 triggers at most 1 refresh per 200ms window.
    with pytest.raises(InstanceGenerationMismatchError):
        projector.verify_and_project("instance-asr-1", requested_generation=99)
    assert reads[0] == 3
    now[0] = 102.05
    with pytest.raises(InstanceGenerationMismatchError):
        projector.verify_and_project("instance-asr-1", requested_generation=99)
    assert reads[0] == 3
    now[0] = 102.30
    with pytest.raises(InstanceGenerationMismatchError):
        projector.verify_and_project("instance-asr-1", requested_generation=99)
    assert reads[0] == 4


def test_dual_slot_target_key_rotation_remembers_previous_slot_on_model_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    new_target_key = "11" * 32
    old_target_key = EXPECTED_TIER1_TARGET_KEY
    keys_file = tmp_path / "target-keys.json"
    keys_file.write_text(
        json.dumps(
            {
                "instance-asr-1": {
                    "current": new_target_key,
                    "previous": old_target_key,
                }
            }
        ),
        encoding="utf-8",
    )
    keys_file.chmod(0o600)
    slots = load_target_key_slots_file(keys_file)
    ring = TargetKeyRing(slots)

    class StaticHeadReader:
        def __init__(self, generation: int) -> None:
            self.generation = generation

        def read_head(self, instance_id: str) -> LedgerGenerationHead:
            return LedgerGenerationHead(
                instance_id=instance_id,
                current_generation=self.generation,
                binding_revision_id="brev-asr-06b-r1",
            )

    reader = StaticHeadReader(14)
    projector = LedgerGenerationProjector(reader=reader, key_ring=ring)

    descriptor_path = tmp_path / "asr-v2-endpoint.json"
    descriptor_path.write_text(
        json.dumps(
            {
                "protocol": "vllm_api_key_v2",
                "target": {
                    "host_node_id": "node-megacube-gb10",
                    "gateway_id": "gw-compute-1",
                    "pool_id": "asr-batch",
                    "instance_id": "instance-asr-1",
                    "binding_revision_id": "brev-asr-06b-r1",
                },
                "address": "127.0.0.1",
                "port": 18190,
                "served_model": "qwen3-asr-0.6b",
            }
        ),
        encoding="utf-8",
    )
    descriptor_path.chmod(0o600)
    endpoint = load_controlled_asr_endpoint(descriptor_path)
    assert endpoint.auth_protocol == "vllm_api_key_v2"
    assert endpoint.bearer_token is None

    seen_auth: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("Authorization")
        seen_auth.append(auth)
        if auth == f"Bearer {EXPECTED_TIER2_VLLM_API_KEY}":
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                json={"object": "list", "data": [{"object": "model", "id": "qwen3-asr-0.6b"}]},
            )
        return httpx.Response(401, json={"error": "unauthorized"})

    real_async_client = httpx.AsyncClient

    def patched_client(**kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_async_client(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", patched_client)
    bind_endpoint_projector(endpoint, projector)
    try:
        assert asyncio.run(probe_model_directory(endpoint)) is True
        # Anonymous (None), then current (401), then previous (200) -> remembered!
        assert len(seen_auth) == 3
        primary_after, _, gen_after = endpoint.resolve_outbound_auth(use_context=False)
        assert gen_after == 14
        assert primary_after == EXPECTED_TIER2_VLLM_API_KEY

        # Generation 15 was prepared after rotation, so it defaults back to `current`.
        reader.generation = 15
        projected_15 = projector.project_current("instance-asr-1", force_refresh=True)
        assert projected_15.bearer_token == derive_generation_api_key(
            new_target_key,
            instance_generation=15,
            binding_revision_id="brev-asr-06b-r1",
        )
    finally:
        unbind_endpoint_projector(endpoint)


def test_pinned_override_parsing_and_submit_sql_readiness_void_barrier() -> None:
    overrides = parse_pinned_generation_overrides(
        json.dumps(
            {
                "instance-asr-1": {
                    "instance_generation": 14,
                    "binding_revision_id": "brev-asr-06b-r1",
                }
            }
        )
    )
    assert overrides["instance-asr-1"].instance_generation == 14

    cursor = StubCursor(
        {
            "FROM admission_leases": [authority_row()],
            "FROM runtime_readiness_voids": [{"1": 1}],
        }
    )
    with pytest.raises(InstanceDrainingError, match="voided"):
        create_submit_in_transaction(cursor, INTENT, "{}", clock=lambda: NOW)
    assert not any(stmt.startswith("INSERT INTO submit_intents") for stmt in cursor.calls)


def test_render_endpoint_and_render_gateway_endpoint_support_vllm_api_key_v2(
    tmp_path: Path,
) -> None:
    render_ep = _load_render_endpoint()
    v2_doc = {
        "protocol": "vllm_api_key_v2",
        "target": {
            "host_node_id": "node-megacube-1",
            "gateway_id": "gateway-megacube-1",
            "pool_id": "asr-realtime",
            "instance_id": "instance-asr-1",
            "binding_revision_id": "brev-asr-06b-r1",
        },
        "address": "127.0.0.1",
        "port": 18190,
        "served_model": "qwen3-asr-0.6b",
    }
    assert render_ep.disagreements(v2_doc, 14) == []
    rewritten = render_ep.with_generation(v2_doc, 14)
    assert "instance_generation" not in rewritten["target"]

    with_token = {**v2_doc, "bearer_token": "a" * 64}
    assert render_ep.disagreements(with_token, 14) == [
        "vllm_api_key_v2 descriptors must not carry bearer_token"
    ]

    endpoint_file = tmp_path / "gateway-realtime-asr-v2.json"
    endpoint_file.write_text(json.dumps(v2_doc), encoding="utf-8")
    endpoint_file.chmod(0o600)
    values_file = tmp_path / "compute.env"
    values_file.write_text(
        "PYTHON_IMAGE=speechnexus-python:test\nREALTIME_ASR_ENGINE_ADDRESS=10.43.25.120:18190\n",
        encoding="utf-8",
    )

    svc = subprocess.run(
        [
            sys.executable,
            str(RENDER_GATEWAY_ENDPOINT),
            "--kind",
            "asr-realtime",
            "--service-manifest",
            "--file",
            str(endpoint_file),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert svc.returncode == 0, svc.stderr
    manifest = json.loads(svc.stdout)
    assert "speechnexus.io/generation" not in manifest["spec"]["selector"]
    assert manifest["spec"]["selector"]["speechnexus.io/instance-id"] == "instance-asr-1"

    write_res = subprocess.run(
        [
            sys.executable,
            str(RENDER_GATEWAY_ENDPOINT),
            "--kind",
            "asr-realtime",
            "--file",
            str(endpoint_file),
            "--values",
            str(values_file),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert write_res.returncode == 0, write_res.stderr
    loaded = load_controlled_endpoint_descriptor(endpoint_file)
    assert loaded.protocol == "vllm_api_key_v2"
    assert loaded.bearer_token is None
    assert loaded.address == "10.43.25.120"

    # Also verify VllmAsrEndpoint hashability & asdict compatibility in v2 mode.
    v2_ep = VllmAsrEndpoint(
        address="127.0.0.1",
        port=18190,
        served_model="qwen3-asr-0.6b",
        binding_revision_id="brev-asr-06b-r1",
        bearer_token=None,
        auth_protocol="vllm_api_key_v2",
        execution_target=AsrExecutionTarget(
            host_node_id="node-megacube-1",
            gateway_id="gateway-megacube-1",
            pool_id="asr-batch",
            instance_id="instance-asr-1",
            instance_generation=1,
            binding_revision_id="brev-asr-06b-r1",
        ),
    )
    assert len(dict.fromkeys([v2_ep, v2_ep])) == 1

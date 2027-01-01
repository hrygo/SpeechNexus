"""PostgreSQL coverage of the operator health renewal provenance boundary."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from typing import Any, TypedDict

import psycopg
import pytest
from tests.integration.test_engine_registration_pg import engine_origin as engine_origin
from tests.integration.test_operator_attested_qualification_pg import pg as pg

from speechnexus_backend.ops.controller_head import NodeInstanceHead
from speechnexus_backend.ops.engine_registration import (
    RegistrationError,
    RegistrationSpec,
    register_engine,
)
from speechnexus_backend.ops.generation_adoption import adopt_generation
from speechnexus_backend.speech.domain.capacity import PhysicalResources
from speechnexus_backend.speech.domain.runtime_intents import ApprovedRuntimePlan, RuntimeBinding
from speechnexus_backend.speech.infrastructure.runtime_observation_codec import prepare_observation

pytestmark = pytest.mark.integration

DIGEST = "sha256:" + "a" * 64
INSTANCE = "instance-health-tts"
NODE = "node-health-tts"
PLAN = ApprovedRuntimePlan(
    RuntimeBinding(
        NODE, "tts-batch", "gateway-tts", "template-tts", "binding-tts", "manifest-tts", DIGEST
    ),
    DIGEST,
    DIGEST,
    "discrete_device_memory",
    "batch",
    "resident",
    1,
    0,
    PhysicalResources(0, 2, 0, 0, 0, 0),
    PhysicalResources(0, 1, 0, 0, 0, 0),
    PhysicalResources(0, 1, 0, 0, 0, 0),
)
SPEC = RegistrationSpec(
    "tts-customvoice",
    "workspace-health",
    "policy-health",
    INSTANCE,
    1,
    PLAN,
    PhysicalResources(0, 10, 0, 0, 0, 0),
    4,
)


class RegistrationEndpoint(TypedDict):
    database_url: str
    schema: str
    engine_url: str


@pytest.mark.parametrize(
    ("observation_source", "force_renew", "error_code"),
    [
        ("native", True, "native_readiness_requires_controller"),
        ("native", False, "native_readiness_requires_controller"),
        ("malformed", True, "reconciliation_required"),
    ],
)
def test_health_renewal_preserves_managed_or_unverifiable_receipts(
    pg: tuple[psycopg.Connection[dict[str, Any]], str, str],
    engine_origin: str,
    observation_source: str,
    force_renew: bool,
    error_code: str,
) -> None:
    database, schema, _role = pg
    common: RegistrationEndpoint = {
        "database_url": os.environ["SPEECHNEXUS_TEST_DATABASE_URL"],
        "schema": schema,
        "engine_url": engine_origin,
    }
    registered = register_engine(**common, spec=SPEC)
    row = database.execute("SELECT observation_document FROM runtime_instance_intents").fetchone()
    assert row is not None
    wire = json.loads(row["observation_document"])
    wire["native_runtime_evidence"] = {
        "image_digest": DIGEST,
        "template_digest": DIGEST,
        "controller_artifact_digest": DIGEST,
        "native_auth_kind": "vllm_api_key_v1",
        "observed_at": wire["updated_at"],
    }
    observation = prepare_observation(wire).document if observation_source == "native" else "{}"
    database.execute(
        "UPDATE runtime_instance_intents SET observation_document = %s WHERE intent_id = %s",
        (observation, registered.intent_id),
    )
    # The legacy bootstrap reaches both of these writable rows before inspecting
    # the prepare. Refusal must roll back those writes as well as preserve the receipt.
    database.execute("UPDATE resource_pools SET owner_expires_at_us = 1")
    readiness_rows = (
        "SELECT i.*, e.ready_at_us, e.version AS instance_version, p.owner_expires_at_us, "
        "p.version AS pool_version FROM runtime_instance_intents AS i "
        "JOIN engine_instances AS e USING (instance_id, instance_generation) "
        "JOIN resource_pools AS p USING (pool_id)"
    )
    before = database.execute(readiness_rows).fetchall()

    with pytest.raises(RegistrationError) as caught:
        register_engine(
            **common,
            spec=replace(SPEC, workspace_id="workspace-refused"),
            renew_readiness=force_renew,
        )

    assert caught.value.code == error_code
    assert database.execute(readiness_rows).fetchall() == before
    assert database.execute("SELECT workspace_id FROM workspace_quotas").fetchall() == [
        {"workspace_id": SPEC.workspace_id}
    ]


@pytest.mark.parametrize(
    ("pool", "adopt"), [("asr-batch", False), ("tts-batch", False), ("tts-batch", True)]
)
def test_operator_health_can_renew_after_registration_or_adoption(
    pg: tuple[psycopg.Connection[dict[str, Any]], str, str],
    engine_origin: str,
    pool: str,
    adopt: bool,
) -> None:
    _database, schema, _role = pg
    common: RegistrationEndpoint = {
        "database_url": os.environ["SPEECHNEXUS_TEST_DATABASE_URL"],
        "schema": schema,
        "engine_url": engine_origin,
    }
    spec = replace(SPEC, plan=replace(PLAN, binding=replace(PLAN.binding, pool_id=pool)))
    registered = register_engine(**common, spec=spec)
    generation = 2 if adopt else 1
    previous_verified_at = registered.readiness_verified_at_us
    if adopt:
        adopted = adopt_generation(
            **common,
            instance_id=INSTANCE,
            node_id=NODE,
            node_head=NodeInstanceHead(
                INSTANCE,
                generation,
                generation,
                stopped_generations=(1,),
                last_fencing_token=registered.fencing_token + 1,
            ),
        )
        assert adopted.outcome == "adopted"
        assert adopted.readiness_verified_at_us is not None
        previous_verified_at = adopted.readiness_verified_at_us

    renewed = register_engine(
        **common, spec=replace(spec, generation=generation), renew_readiness=True
    )

    assert renewed.readiness_renewed is True
    assert renewed.readiness_verified_at_us > previous_verified_at

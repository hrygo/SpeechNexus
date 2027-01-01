"""The production API factory uses a restricted PostgreSQL session and admission role."""

import json
import os
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import pytest
from fastapi.testclient import TestClient
from psycopg import connect, sql
from psycopg.conninfo import make_conninfo
from psycopg.errors import InsufficientPrivilege
from pydantic import AnyHttpUrl, SecretStr
from tests.integration.test_realtime_duplex_atomic_pg import DuplexAdmission
from tests.integration.test_realtime_duplex_atomic_pg import (
    public_duplex_admission as public_duplex_admission,
)
from tests.integration.test_realtime_session_admission_pg import (
    _DEPLOYMENT,
    _POLICY_REVISION,
    _RUNTIME_BINDING,
    _RUNTIME_PLAN,
    _STAGE_PINS,
    _WORKSPACE,
    _seed_ready_runtime,
)
from tests.integration.test_realtime_sessions_http_pg import (
    _BINDING,
    _DIGEST,
    _PATH,
    _PROFILE,
    _seed_reviewed_catalogue,
)
from tests.integration.test_realtime_sessions_pg import Database
from tests.integration.test_realtime_sessions_pg import database as database
from tests.integration.test_realtime_tts_public_admission_pg import (
    realtime_tts_admission as realtime_tts_admission,
)

from speechnexus_backend.composition.app import create_app
from speechnexus_backend.composition.realtime_session_runtime import RealtimeSessionRuntime
from speechnexus_backend.runtimes.settings import Settings
from speechnexus_backend.speech.domain.public_jobs import canonical_digest
from speechnexus_backend.speech.domain.realtime_sessions import SessionRejectedError
from speechnexus_backend.speech.infrastructure.realtime_session_grants import (
    realtime_session_grants,
)
from speechnexus_portable_sql.clock import to_epoch_us

pytestmark = pytest.mark.integration


def _settings(
    database: Database, dsn: str, recipe: Path, *, enabled: Literal["true", "false"] = "true"
) -> Settings:
    local = AnyHttpUrl("http://127.0.0.1:9")
    return Settings(
        _env_file=None,
        environment="test",
        database_url=SecretStr("postgresql://unused@127.0.0.1:9/unused"),
        database_schema=database.schema,
        object_storage_endpoint=local,
        object_storage_healthcheck_url=local,
        object_storage_bucket="unused-test",
        realtime_asr_enabled=enabled,
        realtime_session_database_url=SecretStr(dsn),
        realtime_deployment_id=_DEPLOYMENT,
        realtime_asr_recipe_file=recipe,
        execution_gateway_base_url=AnyHttpUrl("https://127.0.0.1:9"),
        execution_gateway_component_credential=SecretStr("synthetic-gateway-credential"),
    )


def _recipe(path: Path, now: datetime, expiry: datetime) -> None:
    review = next(pin for pin in _STAGE_PINS if pin.stage_role == "asr_review")
    document = {
        "protocol": "realtime_asr_admission_v1",
        "workspace_id": _WORKSPACE,
        "workspace_policy_revision": "1",
        "recipe_revision": "7",
        "binding_revision_id": _RUNTIME_BINDING.binding_revision_id,
        "manifest_id": _RUNTIME_BINDING.manifest_id,
        "manifest_digest": _DIGEST,
        "report_id": "reviewed-release",
        "report_digest": _DIGEST,
        "config_bundle_digest": _RUNTIME_BINDING.config_digest,
        "qualified_at_us": to_epoch_us(now - timedelta(minutes=1)),
        "qualification_expires_at_us": to_epoch_us(expiry),
        "admission_expires_at_us": to_epoch_us(expiry),
        "policy_revision_id": _POLICY_REVISION,
        "quota_dimensions": ["concurrent_attempts"],
        "topology_digest": _RUNTIME_PLAN.topology_digest,
        "host_node_id": _RUNTIME_BINDING.target_node_id,
        "stages": [
            {
                **asdict(review),
                "minimum_slots": 1,
                "model_digest": _DIGEST,
                "engine_kind": "vllm",
                "image_digest": _DIGEST,
                "runtime_version": "synthetic",
                "runtime_plan": asdict(_RUNTIME_PLAN),
            }
        ],
    }
    path.touch(mode=0o600)
    path.write_text(json.dumps({**document, "recipe_digest": canonical_digest(document)}))


def test_factory_enables_sessions_and_admission_with_the_declared_runtime_role(
    database: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    test_dsn = os.environ.get("SPEECHNEXUS_TEST_DATABASE_URL")
    if not test_dsn:
        pytest.fail("Configure an isolated PostgreSQL DSN; skip is not migration evidence")
    now = datetime.now(UTC)
    expiry = now + timedelta(minutes=5)
    _seed_reviewed_catalogue(database, stage_roles=("asr_review",))
    _seed_ready_runtime(database, test_dsn, now, expiry)
    role = database.role + "_api"
    password = "synthetic-realtime-assembly-role"
    dsn = make_conninfo(test_dsn, user=role, password=password)
    recipe = tmp_path / "recipe.json"
    _recipe(recipe, now, expiry)

    captured: list[RealtimeSessionRuntime] = []
    open_runtime = RealtimeSessionRuntime.open

    def track_runtime(runtime: RealtimeSessionRuntime) -> None:
        open_runtime(runtime)
        captured.append(runtime)

    monkeypatch.setattr(RealtimeSessionRuntime, "open", track_runtime)
    request = {"profile": _PROFILE, "modalities": ["asr"], "models": {"asr": _BINDING}}
    database.admin.execute(
        sql.SQL("CREATE ROLE {} LOGIN NOINHERIT PASSWORD {}").format(
            sql.Identifier(role), sql.Literal(password)
        )
    )
    try:
        for grant in realtime_session_grants(database.schema, role):
            database.admin.execute(grant)
        with connect(dsn, autocommit=True) as connection:
            for table, column in (
                ("submit_intents", "request_document"),
                ("gateway_realtime_asr_segments", "wire_pcm_digest"),
            ):
                statement = sql.SQL("SELECT {} FROM {}").format(
                    sql.Identifier(column), sql.Identifier(database.schema, table)
                )
                with pytest.raises(InsufficientPrivilege):
                    connection.execute(statement)
        with TestClient(
            create_app(settings=_settings(database, dsn, recipe, enabled="false")),
            base_url="http://localhost",
        ) as disabled:
            response = disabled.post(_PATH, json=request)
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "realtime_feature_disabled"
        assert captured == []

        app = create_app(settings=_settings(database, dsn, recipe))
        with TestClient(app, base_url="http://localhost") as client:
            created = client.post(_PATH, json=request, headers={"Idempotency-Key": "assembly-key"})
            assert created.status_code == 201, created.text
            session_id = created.json()["id"]
            session_url = f"{_PATH}/{session_id}"
            assert client.get(session_url).json() == created.json()
            [runtime] = captured
            assert runtime.store is not None
            original = runtime.store.reserve_connection(_DEPLOYMENT, session_id, "conn-assembly")
            handoff = runtime.store.read_stream_handoff(_DEPLOYMENT, session_id, "conn-assembly")
            assert handoff.operation_id == original.fact.identity.operation_id
            operation = runtime.store.get_operation(_DEPLOYMENT, handoff.operation_id)
            assert (operation.session_id, operation.status, operation.cleanup_state) == (
                session_id,
                "accepted",
                "pending",
            )
            assert [(stage.stage_role, stage.gateway_id) for stage in handoff.stages] == [
                ("asr_review", _RUNTIME_BINDING.gateway_id)
            ]
            closing = client.post(f"{session_url}/cancellations", json={"mode": "drain"})
            assert closing.status_code == 202, closing.text
            assert closing.json()["status"] == "draining"
        assert runtime.sessions is None

        database.admin.execute(
            sql.SQL("GRANT UPDATE (settled_at) ON {} TO {}").format(
                sql.Identifier(database.schema, "speech_realtime_session_closures"),
                sql.Identifier(role),
            )
        )
        with (
            pytest.raises(ValueError, match=r"speech_realtime_session_closures\.settled_at"),
            TestClient(app, base_url="http://localhost"),
        ):
            pytest.fail("The serving identity must never settle a closure")
    finally:
        database.admin.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
        database.admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


def test_factory_requires_exact_reviewed_duplex_approval(
    public_duplex_admission: DuplexAdmission, tmp_path: Path
) -> None:
    duplex = public_duplex_admission
    database = duplex.setup.database
    asr_path, tts_path, duplex_path = duplex.recipe_paths
    test_dsn = os.environ.get("SPEECHNEXUS_TEST_DATABASE_URL")
    if not test_dsn:
        pytest.fail("Configure an isolated PostgreSQL DSN; skip is not migration evidence")
    role = sql.Identifier(database.role + "_api")
    password = "synthetic-duplex-assembly-role"
    dsn = make_conninfo(test_dsn, user=database.role + "_api", password=password)
    settings = _settings(database, dsn, asr_path).model_copy(
        update={"realtime_tts_enabled": "true", "realtime_tts_recipe_file": tts_path}
    )
    request = duplex.intent.request

    def refuse_pending_session(new_settings: Settings, session_id: str) -> None:
        changed = RealtimeSessionRuntime(new_settings)
        changed.open()
        try:
            assert changed.store is not None
            with pytest.raises(SessionRejectedError, match=r"^recipe_mismatch$"):
                changed.store.reserve_connection(_DEPLOYMENT, session_id, "conn-old-approval")
        finally:
            changed.close()
        assert duplex.snapshot()["admission_leases"] == []

    database.admin.execute(
        sql.SQL("CREATE ROLE {} LOGIN NOINHERIT PASSWORD {}").format(role, sql.Literal(password))
    )
    try:
        for grant in realtime_session_grants(database.schema, database.role + "_api"):
            database.admin.execute(grant)
        with TestClient(create_app(settings=settings), base_url="http://localhost") as client:
            denied = client.post(_PATH, json=request)
            assert denied.status_code == 422
            assert denied.json()["error"]["code"] == "model_binding_task_not_supported"
        approval = json.loads(duplex_path.read_text())
        changed_approval = tmp_path / "changed-approval.json"
        changed_approval.touch(mode=0o600)
        changed_settings = settings.model_copy(
            update={"realtime_duplex_recipe_file": changed_approval}
        )
        changed_approval.write_text(
            json.dumps({**approval, "tts_recipe_digest": "sha256:" + "0" * 64})
        )
        with pytest.raises(ValueError, match="SPEECHNEXUS_REALTIME_DUPLEX_RECIPE_FILE"):
            create_app(settings=changed_settings)

        enabled = settings.model_copy(update={"realtime_duplex_recipe_file": duplex_path})
        with TestClient(create_app(settings=enabled), base_url="http://localhost") as client:
            wrong_profile = {**request, "profile": {"id": "unapproved-duplex", "revision": "1"}}
            denied = client.post(_PATH, json=wrong_profile)
            assert denied.status_code == 422
            assert denied.json()["error"]["code"] == "profile_not_eligible"
            created = client.post(_PATH, json={**request, "modalities": ["tts", "asr"]})
            assert created.status_code == 201, created.text
            session_id = created.json()["id"]
            assert created.json()["effective_configuration"]["profile"] == request["profile"]
            assert created.json()["effective_configuration"]["models"] == request["models"]

        changed_approval.write_text(
            json.dumps({**approval, "profile": duplex.setup.request["profile"]})
        )
        refuse_pending_session(changed_settings, session_id)

        changed_asr = tmp_path / "changed-asr.json"
        changed_asr.touch(mode=0o600)
        asr_document = json.loads(asr_path.read_text())
        asr_document.pop("recipe_digest")
        asr_document["admission_expires_at_us"] += 1000
        asr_digest = canonical_digest(asr_document)
        changed_asr.write_text(json.dumps({**asr_document, "recipe_digest": asr_digest}))
        changed_approval.write_text(json.dumps({**approval, "asr_recipe_digest": asr_digest}))
        refuse_pending_session(
            changed_settings.model_copy(update={"realtime_asr_recipe_file": changed_asr}),
            session_id,
        )
    finally:
        database.admin.execute(sql.SQL("DROP OWNED BY {}").format(role))
        database.admin.execute(sql.SQL("DROP ROLE {}").format(role))

"""Prepare both original duplex leases through the production private Gateway route."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from pydantic import SecretStr
from sqlalchemy.engine import make_url
from tests.integration.test_realtime_duplex_atomic_pg import DuplexAdmission
from tests.integration.test_realtime_duplex_atomic_pg import duplex_admission as duplex_admission
from tests.integration.test_realtime_sessions_pg import Database
from tests.integration.test_realtime_sessions_pg import database as session_database
from tests.integration.test_realtime_tts_public_admission_pg import _dsn
from tests.integration.test_realtime_tts_public_admission_pg import (
    realtime_tts_admission as realtime_tts_admission,
)
from tests.support.execution_reader_database import isolated_reader_database

from speechnexus_backend.speech.infrastructure.coordination_grants import (
    coordination_runtime_grants,
)
from speechnexus_backend.speech.infrastructure.gateway_abort_intent_schema import (
    gateway_binding_barrier_grants,
)
from speechnexus_backend.speech.infrastructure.gateway_query_grants import (
    gateway_query_grants,
    gateway_query_target_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_session_fence_schema import (
    gateway_realtime_fence_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_submit import build_realtime_submit_requests
from speechnexus_backend.speech.infrastructure.realtime_tts_profile_schema import (
    realtime_tts_profile_grants,
)
from speechnexus_gateway.app import create_app
from speechnexus_gateway.domain.file_execution import FileExecutionRuntime
from speechnexus_gateway.settings import Settings

pytestmark = pytest.mark.integration

_CONNECTION = "conn-private-prepare"
_PATH = "/internal/v1/executions/realtime/prepare"
_TOKEN = "synthetic-duplex-gateway-token"
_PASSWORD = "synthetic_duplex_prepare_test"


@pytest.fixture
def database(monkeypatch: pytest.MonkeyPatch) -> Iterator[Database]:
    # The production Gateway checks the query principal's database-wide privileges.
    root_url = _dsn()
    base: Callable[[], Iterator[Database]] = cast(Any, session_database).__wrapped__
    with isolated_reader_database(root_url) as isolated, monkeypatch.context() as env:
        name = conninfo_to_dict(isolated)["dbname"]
        assert isinstance(name, str)
        url = make_url(root_url).set(database=name).render_as_string(hide_password=False)
        env.setenv("SPEECHNEXUS_TEST_DATABASE_URL", url)
        yield from base()


def _login(stack: ExitStack, db: Database, role: str, grants: tuple[str, ...]) -> SecretStr:
    name = sql.Identifier(role)
    db.admin.execute(
        sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(name, sql.Literal(_PASSWORD))
    )
    stack.callback(db.admin.execute, sql.SQL("DROP ROLE {}").format(name))
    stack.callback(db.admin.execute, sql.SQL("DROP OWNED BY {}").format(name))
    for statement in grants:
        db.admin.execute(statement)
    return SecretStr(make_conninfo(_dsn(), user=role, password=_PASSWORD))


def test_duplex_original_stages_prepare_on_their_pinned_gateways(
    duplex_admission: DuplexAdmission, tmp_path: Path
) -> None:
    duplex = duplex_admission
    db = duplex.setup.database
    store = duplex.store()
    session = store.create(duplex.intent)
    address = (session.deployment_id, session.session_id, _CONNECTION)
    receipt = store.reserve_connection(*address)
    requests = build_realtime_submit_requests(store.read_stream_handoff(*address))
    runtime = Mock(spec=FileExecutionRuntime, max_command_bytes=65_536)

    with ExitStack() as stack:
        reader = f"{db.schema}_prepare_reader"
        query_dsn = _login(stack, db, reader, gateway_query_grants(db.schema, reader))
        for incoming in requests:
            lane = incoming["command"]["kind"]
            writer = f"{db.schema}_{lane}_prepare"
            control_dsn = _login(
                stack,
                db,
                writer,
                (
                    *coordination_runtime_grants(
                        db.schema, speech_role=db.role, gateway_role=writer
                    ),
                    *gateway_query_target_grants(db.schema, writer),
                    *gateway_binding_barrier_grants(db.schema, writer),
                    *gateway_realtime_fence_grants(db.schema, writer),
                    *realtime_tts_profile_grants(db.schema, writer),
                ),
            )
            app = create_app(
                settings=Settings(
                    _env_file=None,
                    environment="test",
                    control_database_url=control_dsn,
                    control_query_database_url=query_dsn,
                    control_schema=db.schema,
                    node_id=incoming["host_node_id"],
                    gateway_id=incoming["gateway_id"],
                    component_token=SecretStr(_TOKEN),
                    ingress_lock_directory=tmp_path,
                ),
                file_execution_factory=lambda _ingress, _ledger: runtime,
            )
            with TestClient(app) as http:
                response = http.post(
                    _PATH, headers={"Authorization": f"Bearer {_TOKEN}"}, json=incoming
                )
                assert response.status_code == 200, (lane, response.text)
                assert response.json()["submit_intent_id"] == incoming["submit_intent_id"]
    runtime.dispatch.assert_not_called()
    runtime.start.assert_not_called()

    persisted = db.admin.execute(
        "SELECT submit_intent_id, lease_id, operation_id, attempt_id, request_document, "
        "dispatched_at_us, engine_request_id FROM submit_intents"
    ).fetchall()
    assert len(persisted) == 2
    by_submit = {row["submit_intent_id"]: row for row in persisted}
    tokens = {
        row["lease_id"]: row["fencing_token"]
        for row in db.admin.execute("SELECT lease_id, fencing_token FROM admission_leases")
    }
    bindings = {
        pin.stage_id: recipe.release.binding_revision_id
        for recipe in (duplex.recipe.asr, duplex.recipe.tts)
        for pin in recipe.stage_pins
    }
    for incoming in requests:
        row = by_submit[incoming["submit_intent_id"]]
        original = json.loads(row["request_document"])["execution_request"]
        assert row["lease_id"] == incoming["lease_id"]
        assert (row["operation_id"], row["attempt_id"]) == (
            receipt.fact.identity.operation_id,
            receipt.fact.identity.attempt_id,
        )
        assert original["binding_revision_id"] == bindings[incoming["stage_id"]]
        assert original["fencing_token"] == tokens[row["lease_id"]]
        assert row["dispatched_at_us"] is None and row["engine_request_id"] is None

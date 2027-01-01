"""Realtime session HTTP through the production app and an isolated PostgreSQL schema."""

from __future__ import annotations

import os
from typing import Any

import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.rows import dict_row
from pydantic import AnyHttpUrl, SecretStr
from starlette.websockets import WebSocketDisconnect
from tests.integration.test_realtime_sessions_pg import Database
from tests.integration.test_realtime_sessions_pg import database as database
from tests.support.portable_pg import connect as portable_pg_connect
from tests.unit.backend.test_realtime_session_policy import CatalogueCursor

from speechnexus_backend.composition.app import create_app
from speechnexus_backend.runtimes.settings import Settings
from speechnexus_backend.speech.application.binding_documents import (
    encode_document as encode_binding,
)
from speechnexus_backend.speech.application.profile_documents import (
    encode_document as encode_profile,
)
from speechnexus_backend.speech.application.realtime_sessions import RealtimeSessions
from speechnexus_backend.speech.domain.binding_publication_evidence import (
    BindingPublicationEvidence,
)
from speechnexus_backend.speech.domain.configuration import document_digest
from speechnexus_backend.speech.domain.publications import Publication
from speechnexus_backend.speech.infrastructure import realtime_session_policy
from speechnexus_backend.speech.infrastructure.binding_publication_evidence_sql import (
    insert_evidence,
)
from speechnexus_backend.speech.infrastructure.model_catalog_sql import read_catalog_state
from speechnexus_backend.speech.infrastructure.profile_drafts_sql import ProfileCursor
from speechnexus_backend.speech.infrastructure.publications_sql import append_publication
from speechnexus_backend.speech.infrastructure.realtime_session_policy import (
    PostgresRealtimeSessionPolicy,
)
from speechnexus_backend.speech.infrastructure.realtime_sessions_postgres import (
    PostgresRealtimeSessions,
)

pytestmark = pytest.mark.integration

_PATH = "/v1/nexus/realtime/sessions"
_CREATE_KEY = {"Idempotency-Key": "create-realtime-key"}
_CANCEL_KEY = {"Idempotency-Key": "close-realtime-key"}
_DIGEST = "sha256:" + "a" * 64
_PROFILE = {"id": "manual-asr", "revision": "3"}
_BINDING = {"id": "stream-asr", "revision": "8"}
_COORDINATION_TABLES = ("admission_operations", "admission_leases", "coordination_outbox")
_POLICY_RELATIONS = (
    "speech_workspaces",
    "speech_publications",
    "speech_publication_heads",
    "speech_publication_retirements",
    "speech_published_binding_revisions",
    "speech_catalog_state",
    "speech_profile_publications",
    "speech_profile_revisions",
    "speech_binding_publication_evidence",
)


def _seed_reviewed_catalogue(
    database: Database, *, stage_roles: tuple[str, ...] = ("asr_preview", "asr_review")
) -> None:
    """Install synthetic reviewed records; never connect to a model or release authority."""
    definitions = CatalogueCursor()
    definitions.binding["execution_recipe"]["stage_roles"] = list(stage_roles)
    binding = encode_binding(
        {**definitions.binding, "binding_id": _BINDING["id"], "logical_model": _BINDING["id"]}
    )
    profile = encode_profile(definitions.profile)
    validation = encode_profile(
        {
            "profile_id": _PROFILE["id"],
            "revision": _PROFILE["revision"],
            "validation_report_id": "reviewed-profile",
            "validated_at": "2026-12-02T00:00:00Z",
            "status": "production",
            "evidence_digest": _DIGEST,
        }
    )
    url = os.environ.get("SPEECHNEXUS_TEST_DATABASE_URL")
    if not url:
        pytest.fail("Configure an isolated PostgreSQL DSN; skip is not migration evidence")
    with (
        portable_pg_connect(url, row_factory=dict_row, autocommit=True) as admin,
        admin.transaction(),
        admin.cursor() as cursor,
    ):
        admin.execute(
            sql.SQL("SET LOCAL search_path TO {}, pg_catalog").format(
                sql.Identifier(database.schema)
            )
        )
        admin.execute(
            "INSERT INTO speech_profile_families (profile_id, latest_revision) VALUES (%s, %s)",
            (_PROFILE["id"], _PROFILE["revision"]),
        )
        admin.execute(
            "INSERT INTO speech_profile_revisions "
            "(profile_id, revision, definition_json, definition_digest, "
            "request_digest, created_at_us) "
            "VALUES (%s, %s, %s, %s, %s, 0)",
            (
                _PROFILE["id"],
                _PROFILE["revision"],
                profile.decode(),
                document_digest(profile),
                _DIGEST,
            ),
        )
        admin.execute(
            "INSERT INTO speech_profile_publications "
            "(profile_id, revision, validation_json, validation_digest, authority_digest, "
            "published_at_us, status) VALUES (%s, %s, %s, %s, %s, 1, 'published')",
            (
                _PROFILE["id"],
                _PROFILE["revision"],
                validation.decode(),
                document_digest(validation),
                _DIGEST,
            ),
        )
        admin.execute(
            "INSERT INTO speech_binding_families (binding_id, latest_revision) VALUES (%s, %s)",
            (_BINDING["id"], _BINDING["revision"]),
        )
        admin.execute(
            "INSERT INTO speech_binding_commands "
            "(key_digest, binding_id, document_version, intent_json, request_digest) "
            "VALUES (%s, %s, 1, '{}', %s)",
            (_DIGEST, _BINDING["id"], _DIGEST),
        )
        admin.execute(
            "INSERT INTO speech_binding_revisions "
            "(binding_id, revision, revision_id, key_digest, document_version, definition_json, "
            "definition_digest, request_digest, created_at_us) "
            "VALUES (%s, %s, %s, %s, 1, %s, %s, %s, 1)",
            (
                _BINDING["id"],
                _BINDING["revision"],
                "binding-stream-asr-8",
                _DIGEST,
                binding.decode(),
                document_digest(binding),
                _DIGEST,
            ),
        )
        assert append_publication(
            cursor,
            Publication("binding", _BINDING["id"], 8, "binding-stream-asr-8", 2),
            expected_current_revision=None,
            verify_catalog=False,
        )
        assert insert_evidence(
            cursor,
            BindingPublicationEvidence(
                _BINDING["id"],
                8,
                "binding-stream-asr-8",
                "manifest-realtime",
                "reviewed-release",
                "operator_cli",
                2,
                _DIGEST,
                _DIGEST,
            ),
        )
        admin.execute(
            sql.SQL("GRANT SELECT ON {} TO {}").format(
                sql.SQL(", ").join(
                    sql.Identifier(database.schema, name) for name in _POLICY_RELATIONS
                ),
                sql.Identifier(database.role),
            )
        )


def _client(database: Database, deployment_id: str) -> TestClient:
    policy = PostgresRealtimeSessionPolicy()
    sessions = RealtimeSessions(
        PostgresRealtimeSessions(
            database.pool, policy.resolve, check_workspace=policy.check_workspace
        ),
        deployment_id=deployment_id,
        default_workspace_id="workspace-default",
    )
    local = AnyHttpUrl("http://127.0.0.1:9")
    settings = Settings(
        _env_file=None,
        environment="test",
        database_url=SecretStr("postgresql://unused@127.0.0.1:9/unused"),
        database_schema=database.schema,
        object_storage_endpoint=local,
        object_storage_healthcheck_url=local,
        object_storage_bucket="unused-test",
    )
    return TestClient(
        create_app(settings=settings, realtime_sessions=sessions), base_url="http://localhost"
    )


def _coordination_counts(database: Database) -> list[dict[str, Any] | None]:
    query = sql.SQL("SELECT count(*) AS row_count FROM {}")
    return [
        database.admin.execute(query.format(sql.Identifier(database.schema, table))).fetchone()
        for table in _COORDINATION_TABLES
    ]


def test_realtime_session_http_persists_and_replays_original_without_admission(
    database: Database,
) -> None:
    _seed_reviewed_catalogue(database)
    counts = _coordination_counts(database)
    payload = {
        "profile": _PROFILE,
        "modalities": ["asr"],
        "models": {"asr": _BINDING},
        "overrides": {"asr": {"language": "zh", "max_segment_ms": 8500}},
    }
    with _client(database, "test-deployment") as http:
        invalid = http.post(_PATH, json={**payload, "overrides": {"asr": {"language": "fr"}}})
        assert invalid.status_code == 422
        assert invalid.json()["error"]["code"] == "unsupported_parameter"

        created = http.post(_PATH, json=payload, headers=_CREATE_KEY)
        assert created.status_code == 201, created.json()
        original = created.json()
        session_id = original["id"]
        location = f"{_PATH}/{session_id}"
        assert created.headers["location"] == location
        assert original["status"] == "created"
        assert original["connection_url"] == f"/v1/realtime?session_id={session_id}"
        assert original["effective_configuration"]["profile"] == _PROFILE
        assert original["effective_configuration"]["models"] == {"asr": _BINDING}
        assert original["effective_configuration"]["parameters"]["asr"]["language"] == "zh"
        assert original["limits"]["max_segment_ms"] == 8500
        assert "command" not in original
        assert http.get(original["connection_url"]).status_code == 503
        with (
            pytest.raises(WebSocketDisconnect),
            http.websocket_connect(original["connection_url"]),
        ):
            pytest.fail("A created session must not upgrade before admission is implemented")

        stored = database.admin.execute(
            sql.SQL("SELECT workspace_id, command FROM {} WHERE session_id = %s").format(
                sql.Identifier(database.schema, "speech_realtime_sessions")
            ),
            (session_id,),
        ).fetchone()
        assert stored is not None
        assert stored["workspace_id"] == "workspace-default"
        assert stored["command"]["binding_revision_id"] == "binding-stream-asr-8"
        assert stored["command"]["qualification_report_digest"] == _DIGEST

        read = http.get(location)
        assert read.status_code == 200
        assert read.json() == original

        cancel_path = location + "/cancellations"
        malformed = http.post(cancel_path, json={"mode": "stop"}, headers=_CANCEL_KEY)
        assert malformed.status_code == 400
        assert malformed.json()["error"]["code"] == "invalid_realtime_request"
        assert http.get(location).json() == original

        with _client(database, "other-deployment") as other:
            assert other.get(location).status_code == 404
            assert (
                other.post(cancel_path, json={"mode": "abort"}, headers=_CANCEL_KEY).status_code
                == 404
            )

        closed = http.post(cancel_path, json={"mode": "abort"}, headers=_CANCEL_KEY)
        assert closed.status_code == 200
        terminal = closed.json()
        assert terminal["status"] == "closed"
        assert terminal["closed_at"] is not None
        assert terminal["connection_url"] is None
        assert terminal["cleanup_state"] == "not_required"
        assert terminal["terminal_operations"] == []
        assert http.get(location).json() == terminal

    database.admin.execute(
        sql.SQL("UPDATE {} SET status = 'retired', retired_at_us = 3 WHERE profile_id = %s").format(
            sql.Identifier(database.schema, "speech_profile_publications")
        ),
        (_PROFILE["id"],),
    )
    with _client(database, "test-deployment") as restarted:
        denied = restarted.post(
            _PATH, json=payload, headers={"Idempotency-Key": "new-after-retire"}
        )
        assert denied.status_code == 422
        assert denied.json()["error"]["code"] == "profile_not_published"
        replayed = restarted.post(_PATH, json=payload, headers=_CREATE_KEY)
        assert replayed.status_code == 201
        assert replayed.headers["location"] == location
        assert replayed.json() == original
        repeated_close = restarted.post(cancel_path, json={"mode": "abort"}, headers=_CANCEL_KEY)
        assert repeated_close.status_code == 200
        assert repeated_close.json() == terminal

    persisted = database.admin.execute(
        sql.SQL("SELECT count(*) AS row_count FROM {}").format(
            sql.Identifier(database.schema, "speech_realtime_sessions")
        )
    ).fetchone()
    assert persisted == {"row_count": 1}
    assert _coordination_counts(database) == counts


def test_create_during_a_catalogue_change_leaves_no_session(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_reviewed_catalogue(database)
    changed = False

    def advance_after_first_read(cursor: ProfileCursor) -> dict[str, Any]:
        nonlocal changed
        fact = read_catalog_state(cursor)
        if not changed:
            changed = True
            database.admin.execute(
                sql.SQL("UPDATE {} SET revision = revision + 1 WHERE singleton IS TRUE").format(
                    sql.Identifier(database.schema, "speech_catalog_state")
                )
            )
        return fact

    monkeypatch.setattr(realtime_session_policy, "read_catalog_state", advance_after_first_read)
    payload = {"profile": _PROFILE, "modalities": ["asr"], "models": {"asr": _BINDING}}
    with _client(database, "test-deployment") as http:
        concurrent_change = http.post(_PATH, json=payload, headers=_CREATE_KEY)
        assert changed
        assert concurrent_change.status_code == 503
        assert concurrent_change.json()["error"]["code"] == "realtime_session_unavailable"
        assert concurrent_change.headers["X-Should-Retry"] == "true"
        for table in ("speech_realtime_sessions", "speech_realtime_session_receipts"):
            rows = database.admin.execute(
                sql.SQL("SELECT count(*) AS count FROM {}").format(
                    sql.Identifier(database.schema, table)
                )
            ).fetchone()
            assert rows == {"count": 0}
        assert http.post(_PATH, json=payload, headers=_CREATE_KEY).status_code == 201

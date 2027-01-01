"""Read the renewal ledger through actual PostgreSQL roles and admission entry points."""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from dataclasses import replace

import pytest
from alembic import command
from alembic.config import Config
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool
from tests.integration.test_coordination_foundation import foundation as foundation
from tests.integration.test_production_admission import AdmissionDatabase
from tests.integration.test_production_admission import admission_database as admission_database
from tests.integration.test_production_jobs import JobDatabase
from tests.integration.test_production_runtime_intents import runtime_database as runtime_database
from tests.integration.test_public_job_admission_http_pg import (
    INSTANCE,
    WORKSPACE,
    _readiness_document,
    _rewrite_receipt,
)
from tests.integration.test_public_job_atomic_admission_pg import _job, _seed, _store
from tests.support.migrations import ROOT

from speechnexus_backend.ops import engine_readiness
from speechnexus_backend.speech.infrastructure.effective_readiness import readiness_receipt_digest
from speechnexus_backend.speech.infrastructure.jobs_postgres import (
    PostgresJobTransactions,
    job_pool,
)
from speechnexus_backend.speech.infrastructure.runtime_observation_codec import (
    readiness_from_document,
    readiness_to_document,
)
from speechnexus_portable_sql.psycopg_driver import connect

pytestmark = pytest.mark.integration


@pytest.fixture
def database() -> Iterator[JobDatabase]:
    url = os.environ.get("SPEECHNEXUS_TEST_DATABASE_URL")
    if not url:
        pytest.fail("Configure an isolated PostgreSQL DSN in SPEECHNEXUS_TEST_DATABASE_URL")
    schema = "sn_receipt_" + uuid.uuid4().hex[:12]
    engine = create_engine(
        url.replace("postgresql://", "postgresql+psycopg://", 1),
        poolclass=NullPool,
        hide_parameters=True,
    )
    config = Config(str(ROOT / "alembic.ini"))
    config.attributes["schema"] = schema
    admin = connect(url, row_factory=dict_row, autocommit=True)
    # The reused coordination fixtures provision and use separate runtime roles.
    pool = job_pool(url, schema=schema)
    try:
        with engine.connect() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
        admin.execute(f'SET search_path TO "{schema}", pg_catalog')
        yield JobDatabase("postgresql", url, schema, "", admin, PostgresJobTransactions(pool), pool)
    finally:
        pool.close()
        admin.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        admin.close()
        engine.dispose()


@pytest.mark.parametrize(
    ("tip", "reported", "error_code"),
    [
        ("initial", "valid", None),
        ("expired-initial", "expired", "engine_not_ready"),
        ("fresh", "valid", None),
        ("expired", "expired", "engine_not_ready"),
        ("malformed", "invalid", "engine_state_mismatch"),
        ("wrong-fence", "invalid", "engine_state_mismatch"),
        ("wrong-lineage", "invalid", "engine_state_mismatch"),
        ("wrong-predecessor", "invalid", "engine_state_mismatch"),
        ("wrong-recorded-time", "invalid", "engine_state_mismatch"),
        ("future", "invalid", "engine_state_mismatch"),
        ("voided", "invalid", "engine_state_mismatch"),
        ("older-void", "valid", None),
    ],
)
def test_admission_and_reports_take_the_latest_receipt(
    admission_database: AdmissionDatabase,
    tip: str,
    reported: str,
    error_code: str | None,
) -> None:
    _seed(admission_database)
    db = admission_database.runtime.foundation.database
    now_us = admission_database.runtime.now()
    long_window = now_us + 60_000_000_000
    _rewrite_receipt(
        db,
        verified_at_us=now_us - 5_000_000,
        expires_at_us=now_us - 3_000_000 if tip in {"fresh", "expired-initial"} else long_window,
    )
    initial = readiness_from_document(_readiness_document(db))
    previous = replace(initial, verified_at_us=now_us - 2_000_000, expires_at_us=long_window)
    latest = replace(
        initial,
        verified_at_us=now_us + 60_000_000 if tip == "future" else now_us - 1_000_000,
        expires_at_us=now_us - 1 if tip == "expired" else long_window,
        fencing_token=initial.fencing_token + int(tip == "wrong-fence"),
    )
    immutable_prepare = (
        "SELECT i.observation_document, i.readiness_document, e.ready_at_us "
        "FROM runtime_instance_intents AS i JOIN engine_instances AS e "
        "ON e.instance_id = i.instance_id AND e.instance_generation = i.instance_generation "
        "WHERE i.intent_id = 'runtime-new'"
    )
    initial_facts = db.query(immutable_prepare)
    statement = (
        "INSERT INTO engine_readiness_renewals "
        "(target_node_id, initial_prepare_intent_id, renewal_id, instance_id, instance_generation, "
        "renewal_seq, previous_receipt_digest, request_digest, request_document, "
        "receipt_document, verified_at_us) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, '{}', %s, %s)"
    )
    request_digest = initial.evidence_digest
    renewals = (
        ()
        if tip in {"initial", "expired-initial"}
        else ((1, previous, initial), (2, latest, previous))
    )
    for seq, receipt, predecessor in renewals:
        is_tip = seq == 2
        db.query(
            statement,
            (
                initial.binding.target_node_id,
                "runtime-test" if is_tip and tip == "wrong-lineage" else "runtime-new",
                f"synthetic-renewal-{seq}",
                *INSTANCE,
                seq,
                request_digest
                if is_tip and tip == "wrong-predecessor"
                else readiness_receipt_digest(predecessor),
                request_digest,
                "{}" if is_tip and tip == "malformed" else readiness_to_document(receipt),
                receipt.verified_at_us + int(is_tip and tip == "wrong-recorded-time"),
            ),
        )
    if tip in {"voided", "older-void"}:
        voided_at_us = latest.verified_at_us + (1 if tip == "voided" else -1)
        db.query(
            "INSERT INTO runtime_readiness_voids "
            "(instance_id, instance_generation, observed_generation, reason, void_source, "
            "voided_at_us, document) VALUES (%s, %s, 9, 'instance_generation_mismatch', "
            "'renewal', %s, '{}')",
            (*INSTANCE, voided_at_us),
        )

    role_dsn = make_conninfo(
        db.url, user=admission_database.admission_role, password="synthetic_foundation_test"
    )
    rows = engine_readiness._queried_rows(role_dsn, db.schema, connect_timeout_seconds=3)
    cli = engine_readiness.readiness_report(
        rows, now_us=admission_database.runtime.now(), warn_within_us=0
    )
    cli_row = next(row for row in cli if row["instance_id"] == INSTANCE[0])
    assert cli_row["readiness_state"] == reported
    http_report = _store(admission_database).admission_readiness(WORKSPACE)
    assert http_report.status == ("admitting" if error_code is None else "degraded")
    public_row = next(row for row in http_report.instances if row.instance_id == INSTANCE[0])
    assert public_row.readiness_state == reported
    effective = latest if renewals else initial
    if reported in {"valid", "expired"}:
        assert cli_row["readiness_receipt_digest"] == readiness_receipt_digest(effective)
    if reported == "valid":
        assert public_row.readiness_expires_at_us == effective.expires_at_us
        assert cli_row["observed_at_us"] == effective.verified_at_us

    created = _store(admission_database).create(_job())
    assert created.outcome == ("created" if error_code is None else "rejected")
    assert created.error_code == error_code
    assert db.query(immutable_prepare) == initial_facts

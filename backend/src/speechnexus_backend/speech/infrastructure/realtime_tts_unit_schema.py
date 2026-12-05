"""Gateway-private realtime TTS synthesis unit and validated native done facts."""

from speechnexus_backend.speech.domain.job_dispatch import VERIFIED_STOP_EVIDENCE_KINDS
from speechnexus_backend.speech.domain.owners import REALTIME_TTS_POOL
from speechnexus_backend.speech.domain.realtime_sessions import (
    REALTIME_DUPLEX_TASK_KIND,
    realtime_duplex_operation_suffix,
)
from speechnexus_backend.speech.infrastructure.execution_release_schema import RELEASE_GUARD_VIEW
from speechnexus_backend.speech.infrastructure.job_schema import checked_sql_name
from speechnexus_backend.speech.infrastructure.realtime_tts_profile_schema import (
    REALTIME_TTS_PROFILE_VIEW,
)
from speechnexus_portable_sql.command_redaction import submit_command_tombstone_sql
from speechnexus_portable_sql.realtime_tts_unit import (
    REALTIME_TTS_DELIVERY_TABLE,
    REALTIME_TTS_RETIREMENT_TABLE,
    REALTIME_TTS_TERMINAL_TABLE,
    REALTIME_TTS_UNIT_INSERT_COLUMNS,
    REALTIME_TTS_UNIT_TABLE,
)
from speechnexus_portable_sql.vendor import sql

REALTIME_TTS_SNAPSHOT_KEY = "gateway_realtime_tts"
_UNITS = REALTIME_TTS_UNIT_TABLE
_TERMINALS = REALTIME_TTS_TERMINAL_TABLE
_FACTS = "speech_realtime_tts_deletion_facts(text,text,text,boolean)"
_REDACT = "speech_redact_realtime_tts_units(text)"

REALTIME_TTS_UNIT_DDL = (
    f"""
    CREATE TABLE IF NOT EXISTS {_UNITS} (
        submit_intent_id VARCHAR(128) COLLATE "C" NOT NULL
            REFERENCES gateway_realtime_stream_claims (submit_intent_id),
        text_seq BIGINT NOT NULL CHECK (text_seq BETWEEN 0 AND 9007199254740991),
        stream_id VARCHAR(128) COLLATE "C" NOT NULL,
        stream_epoch BIGINT NOT NULL CHECK (stream_epoch BETWEEN 1 AND 4294967295),
        request_id VARCHAR(68) COLLATE "C" NOT NULL UNIQUE,
        request_document TEXT NOT NULL CHECK (octet_length(request_document) BETWEEN 1 AND 65536),
        request_digest VARCHAR(71) COLLATE "C" NOT NULL CHECK (length(request_digest) = 71),
        policy_digest VARCHAR(71) COLLATE "C" NOT NULL CHECK (length(policy_digest) = 71),
        start_sample BIGINT NOT NULL CHECK (start_sample >= 0),
        recorded_at_us BIGINT NOT NULL CHECK (recorded_at_us > 0),
        PRIMARY KEY (submit_intent_id, text_seq)
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS {_TERMINALS} (
        submit_intent_id VARCHAR(128) COLLATE "C" NOT NULL,
        text_seq BIGINT NOT NULL,
        sample_count BIGINT NOT NULL CHECK (sample_count > 0),
        sample_rate_hz INTEGER NOT NULL CHECK (sample_rate_hz BETWEEN 1 AND 384000),
        observed_at_us BIGINT NOT NULL CHECK (observed_at_us > 0),
        recorded_at_us BIGINT NOT NULL CHECK (recorded_at_us > 0),
        PRIMARY KEY (submit_intent_id, text_seq),
        FOREIGN KEY (submit_intent_id, text_seq)
            REFERENCES {_UNITS} (submit_intent_id, text_seq)
    )
    """,
)

REALTIME_TTS_COMPLETION_DDL = (
    f"""
    CREATE TABLE IF NOT EXISTS {REALTIME_TTS_RETIREMENT_TABLE} (
        submit_intent_id VARCHAR(128) COLLATE "C" NOT NULL,
        text_seq BIGINT NOT NULL,
        observed_at_us BIGINT NOT NULL CHECK (observed_at_us > 0),
        PRIMARY KEY (submit_intent_id, text_seq),
        FOREIGN KEY (submit_intent_id, text_seq)
            REFERENCES {_UNITS} (submit_intent_id, text_seq)
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS {REALTIME_TTS_DELIVERY_TABLE} (
        submit_intent_id VARCHAR(128) COLLATE "C" PRIMARY KEY
            REFERENCES gateway_realtime_stream_claims (submit_intent_id),
        text_seq BIGINT NOT NULL CHECK (text_seq BETWEEN 0 AND 9007199254740991),
        end_sample BIGINT NOT NULL CHECK (end_sample > 0),
        recorded_at_us BIGINT NOT NULL CHECK (recorded_at_us > 0),
        FOREIGN KEY (submit_intent_id, text_seq)
            REFERENCES gateway_realtime_tts_text_events (submit_intent_id, text_seq)
    )
    """,
)


def gateway_realtime_tts_unit_grants(schema: str, role: str) -> tuple[str, ...]:
    """Only the Gateway writer can read or append these TTS facts."""
    schema, role = checked_sql_name(schema), checked_sql_name(role)
    columns = ", ".join(REALTIME_TTS_UNIT_INSERT_COLUMNS)
    return (
        f'REVOKE INSERT ON "{schema}".{_UNITS} FROM "{role}"',
        f'GRANT SELECT, INSERT ({columns}) ON "{schema}".{_UNITS} TO "{role}"',
        sql.SQL("GRANT SELECT, INSERT ON {} TO {}")
        .format(sql.Identifier(schema, _TERMINALS), sql.Identifier(role))
        .as_string(),
        sql.SQL("GRANT SELECT, INSERT ON {} TO {}")
        .format(sql.Identifier(schema, REALTIME_TTS_RETIREMENT_TABLE), sql.Identifier(role))
        .as_string(),
        sql.SQL("GRANT SELECT, INSERT ON {} TO {}")
        .format(sql.Identifier(schema, REALTIME_TTS_DELIVERY_TABLE), sql.Identifier(role))
        .as_string(),
    )


def realtime_tts_deletion_grants(schema: str, role: str) -> tuple[str, ...]:
    """Allow the existing confirmed Speech deletion writer to call the two narrow ports."""
    schema, role = checked_sql_name(schema), checked_sql_name(role)
    return tuple(
        f'GRANT EXECUTE ON FUNCTION "{schema}".{signature} TO "{role}"'
        for signature in (_FACTS, _REDACT)
    )


def realtime_tts_unit_redaction_ddl(schema: str) -> tuple[str, ...]:
    """Install owner-written, fixed-scope ports without granting access to original bodies."""
    schema = checked_sql_name(schema)
    return (
        f"""ALTER TABLE {_UNITS}
            ALTER COLUMN request_document DROP NOT NULL,
            ADD COLUMN IF NOT EXISTS command_redacted_at_us BIGINT,
            ADD COLUMN IF NOT EXISTS command_deletion_job_id VARCHAR(128) COLLATE "C",
            ADD COLUMN IF NOT EXISTS command_deletion_evidence_digest VARCHAR(71) COLLATE "C"
        """,
        f"""ALTER TABLE {_UNITS} DROP CONSTRAINT IF EXISTS realtime_tts_unit_body_tombstone""",
        f"""ALTER TABLE {_UNITS} ADD CONSTRAINT realtime_tts_unit_body_tombstone CHECK (
            (request_document IS NOT NULL AND command_redacted_at_us IS NULL
                AND command_deletion_job_id IS NULL AND command_deletion_evidence_digest IS NULL)
            OR (request_document IS NULL AND command_redacted_at_us IS NOT NULL
                AND command_redacted_at_us >= recorded_at_us
                AND command_deletion_job_id IS NOT NULL
                AND command_deletion_job_id ~ '^[a-z0-9][a-z0-9._:-]{{1,126}}[a-z0-9]$'
                AND command_deletion_evidence_digest IS NOT NULL
                AND command_deletion_evidence_digest ~ '^sha256:[0-9a-f]{{64}}$')
        )""",
        realtime_tts_deletion_facts_ddl(schema, include_duplex=False),
        _redaction_ddl(schema),
        f'REVOKE ALL ON FUNCTION "{schema}".{_FACTS} FROM PUBLIC',
        f'REVOKE ALL ON FUNCTION "{schema}".{_REDACT} FROM PUBLIC',
    )


def realtime_tts_deletion_facts_ddl(schema: str, *, include_duplex: bool) -> str:
    """Replace the existing port in place so the runtime EXECUTE grants survive."""
    schema = checked_sql_name(schema)
    verified_stop_kinds = ", ".join(f"'{kind}'" for kind in sorted(VERIFIED_STOP_EVIDENCE_KINDS))
    target_scope = "(c.operation_id = p_operation AND r.command->>'task_kind' = 'tts_realtime')"
    duplex_proof = ""
    if include_duplex:
        suffix = realtime_duplex_operation_suffix("tts")
        target_scope += f"""
            OR (right(p_operation, {len(suffix)}) = '{suffix}'
                AND c.operation_id = left(p_operation, -{len(suffix)})
                AND r.command->>'task_kind' = '{REALTIME_DUPLEX_TASK_KIND}')"""
        duplex_proof = f"""
        IF pin.duplex THEN
            -- The Gateway profile proves the original stage map and frozen talker command.
            -- Resolve it after locking the original lease and submit, including on replay.
            BEGIN
                SELECT p.command_digest INTO STRICT expected_command_digest
                FROM {REALTIME_TTS_PROFILE_VIEW} p WHERE p.lease_id = current_fact.lease_id;
            EXCEPTION WHEN no_data_found THEN
                RETURN NULL;
            END;
            IF expected_command_digest IS NULL OR (
                current_fact.submit_intent_id IS NOT NULL AND (
                    current_fact.command_digest IS DISTINCT FROM expected_command_digest
                    OR NOT EXISTS (
                        SELECT 1 FROM submit_intents s
                        WHERE s.submit_intent_id = current_fact.submit_intent_id
                            AND (s.request_document IS NULL OR s.request_digest = 'sha256:' ||
                                encode(sha256(convert_to(s.request_document, 'UTF8')), 'hex'))
                    )
                )
            ) THEN
                RETURN NULL;
            END IF;
        END IF;
"""
    return f"""CREATE OR REPLACE FUNCTION "{schema}".speech_realtime_tts_deletion_facts(
        p_deployment text, p_workspace text, p_operation text, p_lock boolean
    ) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER
        SET search_path TO pg_catalog, "{schema}", pg_temp AS $$
    DECLARE
        pin record;
        lease_key record;
        current_fact record;
        expected_command_digest text;
        unit_history jsonb;
        units_consistent boolean;
        stopped boolean;
        eligible boolean;
    BEGIN
        -- The pin is immutable. A second result is an inconsistent authority;
        -- STRICT fails closed instead of picking an arbitrary attempt.
        BEGIN
            SELECT c.session_id, c.connection_id, c.stream_epoch, c.attempt_id, c.operation_id,
                r.command->>'task_kind' = '{REALTIME_DUPLEX_TASK_KIND}' AS duplex
            INTO STRICT pin
            FROM speech_realtime_session_connections c
            JOIN speech_realtime_sessions r USING (deployment_id, session_id)
            WHERE c.deployment_id = p_deployment AND r.workspace_id = p_workspace
                AND ({target_scope});
        EXCEPTION WHEN no_data_found THEN
            RETURN NULL;
        END;

        SELECT l.lease_id, l.pool_id INTO STRICT lease_key
        FROM admission_leases l
        WHERE l.operation_id = pin.operation_id AND l.attempt_id = pin.attempt_id
            AND (NOT pin.duplex OR l.pool_id = '{REALTIME_TTS_POOL}');
        IF p_lock THEN
            -- Match the Gateway redaction lock order and block a new original submit.
            PERFORM pool_id FROM resource_pools WHERE pool_id = lease_key.pool_id FOR UPDATE;
            PERFORM lease_id FROM admission_leases WHERE lease_id = lease_key.lease_id FOR UPDATE;
            PERFORM submit_intent_id FROM submit_intents
                WHERE lease_id = lease_key.lease_id FOR UPDATE;
        END IF;
        SELECT a.request_digest AS target_digest, a.version AS admission_version,
            a.current_attempt_id, t.version AS attempt_version, t.quota_state, t.service_class,
            l.lease_id, l.pool_id, l.stage_id, l.version AS lease_version, l.instance_id,
            l.instance_generation,
            l.host_node_id, l.gateway_id, l.fencing_token, l.budget_released_at_us,
            l.lease_state, l.cleanup_state AS lease_cleanup,
            s.submit_intent_id, s.version AS submit_version, s.request_digest AS submit_digest,
            s.command_digest, s.execution_state, s.cleanup_state, s.dispatched_at_us,
            s.terminated_at_us, s.recorded_at_us, s.command_redacted_at_us,
            s.command_deletion_job_id, s.command_deletion_evidence_digest,
            v.no_dispatch_metadata_absent, e.evidence_kind, e.evidence_digest, e.observed_at_us,
            e.execution_stopped, e.resources_released
        INTO STRICT current_fact
        FROM admission_leases l
        JOIN admission_attempts t USING (operation_id, attempt_id)
        JOIN admission_operations a USING (operation_id)
        LEFT JOIN submit_intents s USING (lease_id, operation_id, attempt_id)
        LEFT JOIN {RELEASE_GUARD_VIEW} v USING (submit_intent_id)
        LEFT JOIN execution_stop_evidence e USING (submit_intent_id)
        WHERE l.lease_id = lease_key.lease_id AND l.pool_id = lease_key.pool_id
            AND l.operation_id = pin.operation_id AND l.attempt_id = pin.attempt_id
            AND t.workspace_id = p_workspace;
{duplex_proof}
        SELECT COALESCE(jsonb_agg(jsonb_build_object(
                'text_seq', u.text_seq, 'request_id', u.request_id,
                'request_digest', u.request_digest, 'policy_digest', u.policy_digest,
                'start_sample', u.start_sample, 'recorded_at_us', u.recorded_at_us
            ) ORDER BY u.text_seq), '[]'::jsonb),
            COALESCE(bool_and(u.stream_id = pin.connection_id AND u.stream_epoch = pin.stream_epoch
                AND (u.request_document IS NULL OR u.request_digest = 'sha256:' ||
                    encode(sha256(convert_to(u.request_document, 'UTF8')), 'hex'))
                AND u.command_redacted_at_us IS NOT DISTINCT FROM
                    current_fact.command_redacted_at_us
                AND u.command_deletion_job_id IS NOT DISTINCT FROM
                    current_fact.command_deletion_job_id
                AND u.command_deletion_evidence_digest IS NOT DISTINCT FROM
                    current_fact.command_deletion_evidence_digest), true)
        INTO unit_history, units_consistent
        FROM {_UNITS} u WHERE u.submit_intent_id = current_fact.submit_intent_id;

        -- A durable unit is a possible send even when no native done fact exists.
        -- Only the original verified stop and released lease can settle that case.
        stopped := current_fact.submit_intent_id IS NULL OR (
            current_fact.execution_state = 'failed' AND current_fact.cleanup_state = 'not_required'
            AND current_fact.no_dispatch_metadata_absent = 1
            AND current_fact.evidence_kind IS NULL AND unit_history = '[]'::jsonb
        ) OR (
            current_fact.execution_state IN ('failed', 'aborted', 'succeeded')
            AND current_fact.cleanup_state = 'complete'
            AND current_fact.evidence_kind IN ({verified_stop_kinds})
            AND (current_fact.execution_state <> 'succeeded'
                OR current_fact.evidence_kind = 'engine_terminal_response')
            AND (current_fact.evidence_kind <> 'not_dispatched' OR (
                current_fact.no_dispatch_metadata_absent = 1 AND unit_history = '[]'::jsonb))
            AND current_fact.execution_stopped = 1 AND current_fact.resources_released = 1
            AND current_fact.observed_at_us = current_fact.terminated_at_us
            AND current_fact.observed_at_us >= COALESCE(
                current_fact.dispatched_at_us, current_fact.recorded_at_us)
            AND current_fact.observed_at_us <= current_fact.budget_released_at_us
        );
        eligible := COALESCE(stopped AND units_consistent
            AND current_fact.current_attempt_id = pin.attempt_id
            AND current_fact.pool_id = '{REALTIME_TTS_POOL}'
            AND current_fact.service_class = 'realtime'
            AND current_fact.lease_state = 'released' AND current_fact.lease_cleanup = 'complete'
            AND current_fact.quota_state = 'released'
            AND current_fact.budget_released_at_us > 0
            AND current_fact.budget_released_at_us
                <= EXTRACT(EPOCH FROM clock_timestamp()) * 1000000,
            false);
        RETURN jsonb_build_object(
            'deployment_id', p_deployment, 'workspace_id', p_workspace,
            'operation_id', p_operation, 'attempt_id', pin.attempt_id,
            'session_id', pin.session_id, 'stream_id', pin.connection_id,
            'stream_epoch', pin.stream_epoch, 'target_revision', 1,
            'target_digest', current_fact.target_digest,
            'admission_version', current_fact.admission_version,
            'attempt_version', current_fact.attempt_version,
            'lease_id', current_fact.lease_id, 'lease_version', current_fact.lease_version,
            'pool_id', current_fact.pool_id, 'node_id', current_fact.host_node_id,
            'gateway_id', current_fact.gateway_id, 'instance_id', current_fact.instance_id,
            'instance_generation', current_fact.instance_generation,
            'fencing_token', current_fact.fencing_token,
            'submit_intent_id', current_fact.submit_intent_id,
            'submit_version', current_fact.submit_version,
            'submit_digest', current_fact.submit_digest,
            'command_digest', current_fact.command_digest,
            'stop_evidence_digest', current_fact.evidence_digest,
            'budget_released_at_us', current_fact.budget_released_at_us,
            'units', unit_history, 'eligible', eligible,
            'already_redacted', current_fact.command_redacted_at_us IS NOT NULL
        ) || CASE WHEN pin.duplex THEN jsonb_build_object(
            'admission_operation_id', pin.operation_id, 'stage_id', current_fact.stage_id
        ) ELSE '{{}}'::jsonb END;
    END;
    $$"""


def _redaction_ddl(schema: str) -> str:
    redact_submit = submit_command_tombstone_sql(
        at="redacted_at",
        job="p_deletion",
        evidence="permit.digest",
        submit="submit_id",
        version="expected_version",
    )
    return f"""CREATE OR REPLACE FUNCTION "{schema}".speech_redact_realtime_tts_units(
        p_deletion text
    ) RETURNS text LANGUAGE plpgsql SECURITY DEFINER
        SET search_path TO pg_catalog, "{schema}", pg_temp AS $$
    DECLARE
        permit record;
        current_facts jsonb;
        submit_id text;
        expected_version bigint;
        redacted_at bigint;
        changed_units bigint;
    BEGIN
        -- Only the confirmed Speech ledger row authorizes one immutable plan scope.
        SELECT d.workspace_id, d.target_id, d.plan_digest AS digest,
            (EXTRACT(EPOCH FROM d.completed_at) * 1000000)::bigint AS redacted_at,
            snapshot.facts
        INTO permit
        FROM speech_deletion_ledger d JOIN speech_deletion_plans p
            ON p.id = d.plan_id AND p.workspace_id = d.workspace_id
            AND p.plan_revision = d.plan_revision AND p.plan_digest = d.plan_digest
            AND p.target_owner = d.target_owner AND p.target_kind = d.target_kind
            AND p.target_id = d.target_id AND p.target_revision = d.target_revision
        CROSS JOIN LATERAL (
            SELECT p.content_snapshot->'{REALTIME_TTS_SNAPSHOT_KEY}' AS facts
        ) snapshot
        WHERE d.id = p_deletion AND d.target_owner = 'speech'
            AND d.target_kind = 'operation_content' AND d.target_revision = '1'
            AND d.status = 'succeeded' AND d.cleanup_state = 'complete'
            AND d.created_at >= p.created_at AND d.created_at < p.expires_at
            AND d.completed_at >= d.created_at AND d.completed_at <= clock_timestamp()
            AND p.dependencies = '[]'::jsonb
            AND d.deleted = jsonb_build_array(jsonb_build_array(
                d.target_owner, d.target_kind, d.target_id, d.target_revision))
            AND d.retained = '[]'::jsonb
            AND snapshot.facts->'eligible' = 'true'::jsonb
            AND snapshot.facts->'already_redacted' = 'false'::jsonb
            AND snapshot.facts->>'target_digest' = p.target_digest;
        IF NOT FOUND THEN
            RETURN 'unauthorized';
        END IF;

        current_facts := speech_realtime_tts_deletion_facts(
            permit.facts->>'deployment_id', permit.workspace_id, permit.target_id, true);
        IF current_facts IS NULL THEN
            RETURN 'changed';
        ELSIF current_facts->'eligible' <> 'true'::jsonb THEN
            RETURN 'blocked';
        END IF;
        submit_id := current_facts->>'submit_intent_id';
        expected_version := (permit.facts->>'submit_version')::bigint;
        IF current_facts->'already_redacted' = 'true'::jsonb THEN
            IF current_facts || jsonb_build_object(
                'already_redacted', false, 'submit_version', expected_version
            ) = permit.facts AND EXISTS (
                SELECT 1 FROM submit_intents s WHERE s.submit_intent_id = submit_id
                    AND s.version - 1 = expected_version
                    AND s.command_redacted_at_us = permit.redacted_at
                    AND s.command_deletion_job_id = p_deletion
                    AND s.command_deletion_evidence_digest = permit.digest
            ) THEN
                RETURN 'replayed';
            END IF;
            RETURN 'changed';
        ELSIF submit_id IS NULL OR current_facts <> permit.facts THEN
            RETURN 'changed';
        END IF;

        redacted_at := permit.redacted_at;
        IF NOT EXISTS (SELECT 1 FROM submit_intents s WHERE s.submit_intent_id = submit_id
            AND s.updated_at_us <= redacted_at AND s.version < 9223372036854775807) THEN
            RETURN 'changed';
        END IF;
        {redact_submit};
        IF NOT FOUND THEN
            RETURN 'changed';
        END IF;

        UPDATE {_UNITS} SET request_document = NULL, command_redacted_at_us = redacted_at,
            command_deletion_job_id = p_deletion, command_deletion_evidence_digest = permit.digest
        WHERE submit_intent_id = submit_id AND request_document IS NOT NULL;
        GET DIAGNOSTICS changed_units = ROW_COUNT;
        IF changed_units <> jsonb_array_length(permit.facts->'units') THEN
            RAISE EXCEPTION 'realtime TTS deletion inventory changed';
        END IF;
        RETURN 'committed';
    END;
    $$"""

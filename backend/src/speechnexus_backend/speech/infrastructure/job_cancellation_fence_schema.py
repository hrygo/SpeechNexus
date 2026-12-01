"""Durable cancellation fence and bounded reconciliation schedule.

The fence is the gateway-readable projection of an accepted cancellation. The
authoritative acceptance remains ``speech_job_cancellations``; the fence omits
operation/attempt/digest columns so the gateway role needs only job_id,
request_id and acceptance time. It is not stop evidence and never releases
capacity. The gateway reads it before creating an execution; acceptance writes
both rows in one transaction. The reconciliation row is backend-private retry
bookkeeping for replaying stop confirmation after a restart. The not-submitted
row records that a dispatcher observed the accepted cancellation before it
submitted anything; it is not proof by itself, so reconciliation still requires
the gateway to have no submit intent.

``judged_at_us`` is the audit instant of a **give-up judgment**: the moment the
schedule decided this acceptance would never be retried again (``last_outcome``
became ``exhausted``, which ``claim_due`` skips forever). It exists because the
row's other timestamps could not answer "when was it given up": ``settled_at_us``
is reserved for ``last_outcome = 'settled'`` and the exhausted write leaves it
NULL, so the only "never claim again" marker had no time point (#1323). The
timestamp records a **schedule** decision, not a compute fact: it is not stop
evidence, it never releases a slot, and ``require_completed_releasable`` still
requires the gateway's terminal evidence. A row may therefore carry
``judged_at_us`` while its lease still holds capacity -- that gap is exactly what
an operator is meant to see, not something to paper over by reading the
timestamp as a stop. The column itself is added by ``0073_cancellation_judged_at``,
the same way later columns land on other tables: this module keeps each table's
creation shape, and the migration carries the additive change for installs that
already hold the table.
"""

from speechnexus_backend.speech.infrastructure.gateway_query_grants import (
    CANCELLATION_FENCE_GATEWAY_COLUMNS,
    CANCELLATION_FENCE_TABLE,
    CANCELLATION_FENCE_WORKER_COLUMNS,
)
from speechnexus_backend.speech.infrastructure.job_schema import checked_sql_name
from speechnexus_backend.speech.infrastructure.job_writer_columns import (
    CANCELLATION_FENCE_INSERT_COLUMNS,
    CANCELLATION_NOT_SUBMITTED_INSERT_COLUMNS,
    CANCELLATION_RECONCILIATION_INSERT_COLUMNS,
    CANCELLATION_RECONCILIATION_UPDATE_COLUMNS,
)

TABLE = CANCELLATION_FENCE_TABLE
RECONCILIATION_TABLE = "speech_job_cancellation_reconciliations"
NOT_SUBMITTED_TABLE = "speech_job_cancellation_not_submitted"
#: Storage bound on the ledger's ``attempts`` counter. Exactly one number backs three
#: readers, and none of them restates it: the ``CHECK`` below interpolates this name, the
#: claim clamps with ``LEAST(attempts + 1, ceiling)`` after importing it as
#: ``_MAX_ATTEMPTS``, and the readiness read names a row that reached it (#1038). A row at
#: the bound is not a failed write: the clamp keeps it claimable forever, which is what
#: makes a permanently refused release a bounded-but-endless retry rather than an error.
#:
#: The claim side holds an alias of this object, never its own literal, so the two cannot
#: disagree by omission. That matters because the disagreement is a behaviour bug: a claim
#: ceiling below this one saturates ``attempts`` early, so the read face never says "at
#: attempt ceiling" while the row is already spent (the silent state #1038 removed); one
#: above it makes ``LEAST`` emit 65+, which the ``CHECK`` below rejects, so the claim
#: ``UPDATE`` fails and the row stops being retried at all.
#: ``tests/unit/backend/test_cancellation_ledger_bound.py`` fails if the claim module
#: reintroduces a number of its own, in Python or inside its claim SQL.
ATTEMPT_CEILING = 64

JOB_CANCELLATION_FENCE_DDL = (
    f"""CREATE TABLE {TABLE} (
        job_id VARCHAR(128) COLLATE "C" PRIMARY KEY
            REFERENCES speech_jobs (job_id) ON DELETE RESTRICT,
        accepted_at_us BIGINT NOT NULL
            CHECK (accepted_at_us BETWEEN 0 AND 253402300799999999),
        request_id VARCHAR(128) COLLATE "C" NOT NULL
            CHECK (length(request_id) BETWEEN 1 AND 128)
    )""",
    f"""CREATE TABLE {NOT_SUBMITTED_TABLE} (
        job_id VARCHAR(128) COLLATE "C" PRIMARY KEY
            REFERENCES {TABLE} (job_id) ON DELETE RESTRICT,
        observed_at_us BIGINT NOT NULL
            CHECK (observed_at_us BETWEEN 0 AND 253402300799999999),
        observer VARCHAR(128) COLLATE "C" NOT NULL
            CHECK (length(observer) BETWEEN 1 AND 128)
    )""",
    f"""CREATE TABLE {RECONCILIATION_TABLE} (
        job_id VARCHAR(128) COLLATE "C" PRIMARY KEY
            REFERENCES {TABLE} (job_id) ON DELETE RESTRICT,
        attempts INTEGER NOT NULL DEFAULT 0
            CHECK (attempts BETWEEN 0 AND {ATTEMPT_CEILING}),
        next_check_at_us BIGINT NOT NULL
            CHECK (next_check_at_us BETWEEN 0 AND 253402300799999999),
        last_outcome VARCHAR(24) COLLATE "C"
            CHECK (last_outcome IS NULL OR last_outcome IN (
                'settled', 'not_started', 'pending', 'stop_unconfirmed',
                'terminal_unconfirmed', 'exhausted', 'unavailable'
            )),
        settled_at_us BIGINT
            CHECK (settled_at_us IS NULL
                   OR settled_at_us BETWEEN 0 AND 253402300799999999),
        updated_at_us BIGINT NOT NULL
            CHECK (updated_at_us BETWEEN 0 AND 253402300799999999),
        CHECK (settled_at_us IS NULL OR last_outcome = 'settled')
    )""",
)


def job_cancellation_fence_grants(schema: str, role: str) -> tuple[str, ...]:
    """Acceptance writer: insert/read the projection; no reconciliation writes."""
    schema, role = checked_sql_name(schema), checked_sql_name(role)
    return (
        f'GRANT USAGE ON SCHEMA "{schema}" TO "{role}"',
        f'GRANT SELECT ON "{schema}".{TABLE} TO "{role}"',
        f"GRANT INSERT ({', '.join(CANCELLATION_FENCE_INSERT_COLUMNS)}) "
        f'ON "{schema}".{TABLE} TO "{role}"',
    )


def cancellation_not_submitted_grants(schema: str, role: str) -> tuple[str, ...]:
    """Dispatcher: only append the observed no-submit fact; never settle."""
    schema, role = checked_sql_name(schema), checked_sql_name(role)
    return (
        f'GRANT USAGE ON SCHEMA "{schema}" TO "{role}"',
        f"GRANT INSERT ({', '.join(CANCELLATION_NOT_SUBMITTED_INSERT_COLUMNS)}) "
        f'ON "{schema}".{NOT_SUBMITTED_TABLE} TO "{role}"',
    )


def cancellation_reconciliation_grants(schema: str, role: str) -> tuple[str, ...]:
    """Worker: read the complete fence projection, ledger, and observation."""
    schema, role = checked_sql_name(schema), checked_sql_name(role)
    return (
        f'GRANT USAGE ON SCHEMA "{schema}" TO "{role}"',
        f"GRANT SELECT ({', '.join(CANCELLATION_FENCE_WORKER_COLUMNS)}) "
        f'ON "{schema}".{TABLE} TO "{role}"',
        f'GRANT SELECT ON "{schema}".{RECONCILIATION_TABLE} TO "{role}"',
        f"GRANT INSERT ({', '.join(CANCELLATION_RECONCILIATION_INSERT_COLUMNS)}) "
        f'ON "{schema}".{RECONCILIATION_TABLE} TO "{role}"',
        f"GRANT UPDATE ({', '.join(CANCELLATION_RECONCILIATION_UPDATE_COLUMNS)}) "
        f'ON "{schema}".{RECONCILIATION_TABLE} TO "{role}"',
        f'GRANT SELECT ON "{schema}".{NOT_SUBMITTED_TABLE} TO "{role}"',
        # 判官要读「这次提交到底有没有发出去」: ``submit_intents`` 先存后外发, 因此
        # ``failed`` / ``not_required`` 且 ``dispatched_at_us IS NULL`` 是协调库自己的
        # 「从未外发」事实 (#1248 形状 3)。这台 worker 的授权面只放开这四列。
        f"GRANT SELECT (operation_id, execution_state, cleanup_state, dispatched_at_us, "
        f'updated_at_us) ON "{schema}".submit_intents TO "{role}"',
    )


def cancellation_debt_reader_grants(schema: str, role: str) -> tuple[str, ...]:
    """Optional read-only identity for both readiness debt diagnostics.

    Serves ``cancellation_debt`` (accepted cancellations that cannot return
    capacity) and its sibling ``stop_evidence_debt`` (``running`` Jobs whose gateway
    reported failed/aborted without a verified stop, #917 review M4). They read the
    same tables and are deliberately reported under different prefixes because their
    dispositions differ, so one identity covers both.

    Not granted to any runtime identity by default: the API identity must not be
    able to read the cancellation ledger, the speech owner's leases or the
    gateway's submit intents just to fill a readiness detail (#852 review P1). A
    deployment that wants the full ``Job -> lease -> states`` detail provisions
    this separate role and points ``SPEECHNEXUS_READINESS_CANCELLATION_DSN`` at
    it; without it the probes report ``unavailable (not configured)``.

    Column-level on purpose: no canonical request document, no reconciliation
    writes, no capacity accounting beyond the lease state the detail prints. The
    dispatch-debt probe additionally needs the row's own dispatch proof
    (``cleanup_state``, ``dispatched_at_us``, ``engine_request_id``) to tell "the
    engine was never asked" from "the engine was asked and nothing proved it
    stopped" -- the two shapes the dispatch gate settles and holds respectively.

    The cancellation-debt probe reads the ledger's ``last_outcome``,
    ``next_check_at_us`` and ``attempts`` as well: they are what tell "permanently
    unclaimable" (``exhausted``), "claimable right now" and "on a backoff until T"
    from "never claimed", and what tell a bounded retry from one whose attempt
    counter already reached :data:`ATTEMPT_CEILING` (#1038). Those three columns are
    schedule and retry bookkeeping, not request content, so the identity stays the
    read-only diagnostic it was.
    """
    schema, role = checked_sql_name(schema), checked_sql_name(role)
    return (
        f'GRANT USAGE ON SCHEMA "{schema}" TO "{role}"',
        f'GRANT SELECT (job_id, accepted_at_us) ON "{schema}".{TABLE} TO "{role}"',
        # ``judged_at_us`` is the instant an ``exhausted`` row stopped being claimable
        # (#1323): the readiness report prints it beside the count, so the reader has
        # to see the column or the detail degrades to "unavailable" on a permission
        # error. Still read-only: no reconciliation column here is writable.
        f"GRANT SELECT (job_id, settled_at_us, last_outcome, next_check_at_us, attempts, "
        f'judged_at_us) ON "{schema}".{RECONCILIATION_TABLE} TO "{role}"',
        f'GRANT SELECT (job_id, state, updated_at_us) ON "{schema}".speech_jobs TO "{role}"',
        f"GRANT SELECT (lease_id, operation_id, lease_state) "
        f'ON "{schema}".admission_leases TO "{role}"',
        # ``submit_intent_id`` is the join key to the terminal fact, not the
        # canonical command: it names the intent the gateway answered about.
        f"GRANT SELECT (submit_intent_id, lease_id, execution_state, cleanup_state, "
        f"dispatched_at_us, engine_request_id) "
        f'ON "{schema}".submit_intents TO "{role}"',
        # The subclass label needs the gateway's terminal fact: without it a
        # ``succeeded`` execution that never recorded ``engine_terminal_response``
        # would be labelled with an exit that always refuses it (#338's shape).
        f"GRANT SELECT (submit_intent_id, evidence_kind, execution_stopped, "
        f'resources_released) ON "{schema}".execution_stop_evidence TO "{role}"',
    )


def gateway_cancellation_fence_grants(schema: str, role: str) -> tuple[str, ...]:
    """The gateway only needs the existence key, not acceptance metadata."""
    schema, role = checked_sql_name(schema), checked_sql_name(role)
    return (
        f'GRANT USAGE ON SCHEMA "{schema}" TO "{role}"',
        f"GRANT SELECT ({', '.join(CANCELLATION_FENCE_GATEWAY_COLUMNS)}) "
        f'ON "{schema}".{TABLE} TO "{role}"',
    )


__all__ = [
    "ATTEMPT_CEILING",
    "JOB_CANCELLATION_FENCE_DDL",
    "NOT_SUBMITTED_TABLE",
    "RECONCILIATION_TABLE",
    "TABLE",
    "cancellation_debt_reader_grants",
    "cancellation_not_submitted_grants",
    "cancellation_reconciliation_grants",
    "gateway_cancellation_fence_grants",
    "job_cancellation_fence_grants",
]

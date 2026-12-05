"""Clear only the private command body and append its tombstone in one short transaction."""

from collections.abc import Callable
from datetime import datetime

from speechnexus_gateway.domain.command_redaction import (
    AuthorizedCommandRedaction,
    CommandDeletionTombstone,
    CommandRedactionResult,
)
from speechnexus_gateway.domain.realtime_stream import TTS_REALTIME_POOL_ID
from speechnexus_gateway.domain.submission import (
    InvalidExecutionRequestError,
    LeaseState,
    StaleSubmissionVersionError,
    SubmissionIdentity,
    SubmissionStoreError,
)
from speechnexus_gateway.infrastructure.submit_sql import (
    SubmitCursor,
    declares_realtime_tts,
    from_unix_micros,
    lock_submit_intent,
    to_unix_micros,
)
from speechnexus_portable_sql.command_redaction import submit_command_tombstone_sql


def redact_execution_command_in_transaction(
    cursor: SubmitCursor,
    permit: AuthorizedCommandRedaction,
    *,
    clock: Callable[[], datetime],
    read_realtime_pin: Callable[[SubmitCursor, SubmissionIdentity], bool] | None = None,
) -> CommandRedactionResult:
    request = permit.request
    current = lock_submit_intent(cursor, request.submit_intent_id, lock_lease=True)
    cursor.execute(
        "SELECT l.lease_state, s.request_document, "
        "s.command_redacted_at_us, s.command_deletion_job_id, s.command_deletion_evidence_digest "
        "FROM submit_intents AS s JOIN admission_leases AS l ON l.lease_id = s.lease_id "
        "WHERE s.submit_intent_id = ?",
        (request.submit_intent_id,),
    )
    rows = cursor.fetchall()
    if len(rows) != 1:
        raise SubmissionStoreError("command deletion has no unique authority")
    row = rows[0]
    document = row["request_document"]
    if current.identity.pool_id == TTS_REALTIME_POOL_ID and (
        (read_realtime_pin is not None and read_realtime_pin(cursor, current.identity))
        or (isinstance(document, str) and declares_realtime_tts(document))
    ):
        raise InvalidExecutionRequestError("realtime TTS needs a confirmed operation deletion")
    try:
        fields = (
            row["command_deletion_job_id"],
            row["command_deletion_evidence_digest"],
            row["command_redacted_at_us"],
        )
        if any(field is None for field in fields) and any(field is not None for field in fields):
            raise ValueError("partial command deletion tombstone")
        previous = (
            None
            if fields[0] is None
            else CommandDeletionTombstone(fields[0], fields[1], from_unix_micros(fields[2]))
        )
        lease_state = LeaseState(row["lease_state"])
    except (KeyError, TypeError, ValueError, InvalidExecutionRequestError) as error:
        raise SubmissionStoreError("invalid persisted command deletion facts") from error
    result = permit.apply(
        current,
        lease_state=lease_state,
        document_present=document is not None,
        previous=previous,
        at=clock(),
    )
    if result.replayed:
        return result
    redacted_at_us = to_unix_micros(result.tombstone.redacted_at)
    cursor.execute(
        submit_command_tombstone_sql(),
        (
            redacted_at_us,
            request.deletion_job_id,
            request.deletion_evidence_digest,
            redacted_at_us,
            request.submit_intent_id,
            request.expected_version,
        ),
    )
    if cursor.rowcount != 1:
        raise StaleSubmissionVersionError("command deletion lost its original version")
    return result

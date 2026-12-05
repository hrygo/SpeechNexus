"""Persist command identity and exact acknowledgments under the TTS stream fence."""

from collections.abc import Callable, Mapping
from datetime import datetime

from speechnexus_gateway.application.realtime_tts_text import (
    RealtimeTtsTextAck,
    RealtimeTtsTextCommand,
    RealtimeTtsTextError,
    RealtimeTtsTextReceipt,
)
from speechnexus_gateway.domain.realtime_stream import RealtimeTtsClaim
from speechnexus_gateway.domain.submission import SubmissionStoreError
from speechnexus_gateway.infrastructure.realtime_stream_sql import (
    lock_realtime_tts_stream_in_transaction,
)
from speechnexus_gateway.infrastructure.submit_sql import SubmitCursor

_LATEST = (
    "SELECT text_seq, accepted_codepoints, committed_codepoints, credit_codepoints, finished "
    "FROM gateway_realtime_tts_text_events WHERE submit_intent_id = ? AND text_seq = "
    "(SELECT MAX(text_seq) FROM gateway_realtime_tts_text_events WHERE submit_intent_id = ?)"
)
_ORIGINAL = (
    "SELECT text_seq, event_digest, accepted_codepoints, committed_codepoints, credit_codepoints, "
    "finished FROM gateway_realtime_tts_text_events WHERE submit_intent_id = ? AND text_seq = ?"
)
_INSERT = (
    "INSERT INTO gateway_realtime_tts_text_events (submit_intent_id, text_seq, event_digest, "
    "accepted_codepoints, committed_codepoints, credit_codepoints, finished) "
    "VALUES (?, ?, ?, ?, ?, ?, ?)"
)


def _ack(row: Mapping[str, object]) -> RealtimeTtsTextAck:
    text_seq = row["text_seq"]
    accepted = row["accepted_codepoints"]
    committed = row["committed_codepoints"]
    credit = row["credit_codepoints"]
    finished = row["finished"]
    if (
        not isinstance(text_seq, int)
        or not isinstance(accepted, int)
        or not isinstance(committed, int)
        or not isinstance(credit, int)
        or finished not in (0, 1)
    ):
        raise SubmissionStoreError("Invalid original realtime TTS acknowledgment.")
    return RealtimeTtsTextAck(text_seq, accepted, committed, credit, finished == 1)


def read_realtime_tts_text_checkpoint(
    cursor: SubmitCursor, submit_id: str
) -> RealtimeTtsTextAck | None:
    cursor.execute(_LATEST, (submit_id, submit_id))
    rows = cursor.fetchall()
    return _ack(rows[0]) if rows else None


def accept_realtime_tts_text_in_transaction(
    cursor: SubmitCursor,
    claim: RealtimeTtsClaim,
    command: RealtimeTtsTextCommand,
    *,
    gateway_id: str,
    host_node_id: str,
    clock: Callable[[], datetime],
) -> RealtimeTtsTextReceipt:
    lock_realtime_tts_stream_in_transaction(
        cursor, claim.opening, claim, gateway_id=gateway_id, host_node_id=host_node_id, clock=clock
    )
    digest = command.digest
    qualification = claim.profile.qualification_text
    if qualification is not None:
        authorized = (
            ("stream.text.append", qualification.append_digest),
            (qualification.terminal_kind, qualification.terminal_digest),
        )
        if command.text_seq not in (0, 1) or (command.kind, digest) != authorized[command.text_seq]:
            raise RealtimeTtsTextError("text_conflict", "Text differs from the authorized probe.")
    submit_id = claim.opening.submit_intent_id
    latest = read_realtime_tts_text_checkpoint(cursor, submit_id) or RealtimeTtsTextAck.initial(
        claim.input_credit_codepoints
    )
    if command.text_seq <= latest.text_seq:
        cursor.execute(_ORIGINAL, (submit_id, command.text_seq))
        originals = cursor.fetchall()
        if len(originals) != 1:
            raise SubmissionStoreError("Missing original realtime TTS acknowledgment.")
        if originals[0]["event_digest"] != digest:
            raise RealtimeTtsTextError("text_conflict", "This text sequence has different content.")
        return RealtimeTtsTextReceipt(_ack(originals[0]), replayed=True)
    ack = latest.advance(command)
    cursor.execute(
        _INSERT,
        (
            submit_id,
            ack.text_seq,
            digest,
            ack.accepted,
            ack.committed,
            ack.credit,
            int(ack.finished),
        ),
    )
    return RealtimeTtsTextReceipt(ack, replayed=False)

"""Persist the single child operation of a deferred duplex session."""

from dataclasses import dataclass

from speechnexus_backend.speech.domain.realtime_sessions import (
    RealtimeSession,
    SessionUnavailableError,
)
from speechnexus_backend.speech.domain.runtime_intents import digest, identifier
from speechnexus_backend.speech.infrastructure.postgres_pool import SpeechConnection

DEFERRED_TTS = "speech_realtime_deferred_tts"
DEFERRED_TTS_COLUMNS = (
    "deployment_id",
    "workspace_id",
    "parent_session_id",
    "child_session_id",
    "start_digest",
)


@dataclass(frozen=True, slots=True)
class DeferredTts:
    child_session_id: str
    start_digest: str

    def __post_init__(self) -> None:
        identifier(self.child_session_id)
        digest(self.start_digest)


def read_deferred_tts(connection: SpeechConnection, parent: RealtimeSession) -> DeferredTts | None:
    row = connection.execute(
        "SELECT child_session_id,start_digest FROM speech_realtime_deferred_tts "
        "WHERE deployment_id=? AND workspace_id=? AND parent_session_id=?",
        (parent.deployment_id, parent.workspace_id, parent.session_id),
    ).fetchone()
    if row is None:
        return None
    try:
        return DeferredTts(row["child_session_id"], row["start_digest"])
    except KeyError, TypeError, ValueError:
        raise SessionUnavailableError from None


def record_deferred_tts(
    connection: SpeechConnection, parent: RealtimeSession, link: DeferredTts
) -> None:
    result = connection.execute(
        "INSERT INTO speech_realtime_deferred_tts "
        "(deployment_id,workspace_id,parent_session_id,child_session_id,start_digest) "
        "VALUES (?,?,?,?,?)",
        (
            parent.deployment_id,
            parent.workspace_id,
            parent.session_id,
            link.child_session_id,
            link.start_digest,
        ),
    )
    if result.rowcount != 1:
        raise SessionUnavailableError

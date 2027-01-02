"""Atomic voice revision activation and rollback over speech_publication_heads."""

from __future__ import annotations

from speechnexus_backend.speech.domain.publications import PublicationUnavailableError
from speechnexus_backend.speech.domain.voice_lifecycle import (
    VoiceActivationCommand,
    VoiceActivationConflictError,
    VoiceActivationReceipt,
    VoiceActivationUnavailableError,
    VoiceRevisionNotFoundError,
)
from speechnexus_backend.speech.infrastructure.publications_postgres import PostgresPublications


class PostgresVoiceActivations:
    """Switch or roll back a published voice head pointer under the catalog keyed lock."""

    def __init__(self, publications: PostgresPublications) -> None:
        self._publications = publications

    def activate(self, command: VoiceActivationCommand) -> VoiceActivationReceipt:
        target_revision = int(command.revision)
        try:
            activated_at_us = self._publications.clock_us()
            result = self._publications.activate(
                "voice",
                command.voice_id,
                target_revision,
                expected_current_revision=command.expected_active_revision,
                activated_at_us=activated_at_us,
            )
            return VoiceActivationReceipt(
                voice_id=command.voice_id,
                active_revision=str(result["active_revision"]),
                previous_active_revision=result["previous_active_revision"],
                revision_id=str(result["revision_id"]),
                updated_at_us=int(result["updated_at_us"]),
                replayed=bool(result["replayed"]),
            )
        except (
            VoiceRevisionNotFoundError,
            VoiceActivationConflictError,
            VoiceActivationUnavailableError,
        ):
            raise
        except PublicationUnavailableError:
            raise VoiceActivationUnavailableError from None
        except ValueError, TypeError, KeyError:
            raise VoiceActivationUnavailableError from None

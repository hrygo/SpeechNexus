"""Port for atomic voice family active-revision switches and rollbacks."""

from typing import Protocol

from speechnexus_backend.speech.domain.voice_lifecycle import (
    VoiceActivationCommand,
    VoiceActivationReceipt,
)


class VoiceActivations(Protocol):
    def activate(self, command: VoiceActivationCommand) -> VoiceActivationReceipt: ...

"""Shared native media types and deterministic pure-stdlib acoustic kernels."""

from speechnexus_media.acoustic_health import (
    AcousticHealthReport,
    DecodedMonoAudio,
    analyze_acoustic_health,
    decode_wav_or_pcm16,
)
from speechnexus_media.acoustic_profile import AcousticProfile3D, analyze_acoustic_profile
from speechnexus_media.pause_split import PauseSplitResult, PauseSplitSegment, preview_pause_splits
from speechnexus_media.speaker_continuity import (
    OverlapWarning,
    SpeakerContinuityReport,
    SpeakerMergeSuggestion,
    SpeakerTurnSample,
    analyze_speaker_continuity,
)

__version__ = "0.1.0.dev0"

__all__ = [
    "AcousticHealthReport",
    "AcousticProfile3D",
    "DecodedMonoAudio",
    "OverlapWarning",
    "PauseSplitResult",
    "PauseSplitSegment",
    "SpeakerContinuityReport",
    "SpeakerMergeSuggestion",
    "SpeakerTurnSample",
    "__version__",
    "analyze_acoustic_health",
    "analyze_acoustic_profile",
    "analyze_speaker_continuity",
    "decode_wav_or_pcm16",
    "preview_pause_splits",
]

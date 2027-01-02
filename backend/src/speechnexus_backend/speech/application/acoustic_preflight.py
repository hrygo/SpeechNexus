"""Bounded acoustic health preflight and pause-split preview application service."""

from __future__ import annotations

from typing import Any

from speechnexus_backend.speech.application.assets import AssetService
from speechnexus_backend.speech.domain.assets import AssetError
from speechnexus_media import (
    analyze_acoustic_health,
    analyze_acoustic_profile,
    decode_wav_or_pcm16,
    preview_pause_splits,
)
from speechnexus_media.domain import MediaError, MediaLimitError

_SUPPORTED_MEDIA_TYPES = frozenset({"audio/wav", "audio/pcm"})
_MAX_ACOUSTIC_BYTES = 16 * 1024 * 1024
_MAX_ACOUSTIC_DURATION_MS = 300_000


class AcousticServiceError(ValueError):
    """Typed boundary failure mapped deterministically to HTTP status codes."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class AcousticInspectionService:
    """Runs pure-stdlib deterministic acoustic analysis over ready bounded assets."""

    def __init__(self, assets: AssetService) -> None:
        self._assets = assets

    def _load_ready_audio(self, asset_id: str) -> tuple[bytes, str, int | None, int | None]:
        try:
            asset = self._assets.metadata(asset_id)
        except AssetError as error:
            if error.code == "asset_not_found":
                raise AcousticServiceError("asset_not_found") from None
            if error.code == "asset_unavailable":
                raise AcousticServiceError("asset_not_ready") from None
            raise AcousticServiceError("acoustic_service_unavailable") from None

        if asset.status != "ready":
            raise AcousticServiceError("asset_not_ready")
        if asset.media.media_type not in _SUPPORTED_MEDIA_TYPES:
            raise AcousticServiceError("unsupported_acoustic_media")
        if asset.bytes <= 0 or asset.bytes > _MAX_ACOUSTIC_BYTES:
            raise AcousticServiceError("unsupported_acoustic_media")

        try:
            download = self._assets.download(asset_id)
            chunks: list[bytes] = []
            total = 0
            stream = self._assets.content(download)
            try:
                for chunk in stream:
                    total += len(chunk)
                    if total > _MAX_ACOUSTIC_BYTES:
                        raise AcousticServiceError("unsupported_acoustic_media")
                    chunks.append(chunk)
            finally:
                stream.close()
        except AcousticServiceError:
            raise
        except AssetError as error:
            if error.code == "asset_not_found":
                raise AcousticServiceError("asset_not_found") from None
            if error.code == "asset_unavailable":
                raise AcousticServiceError("asset_not_ready") from None
            raise AcousticServiceError("acoustic_service_unavailable") from None

        return (
            b"".join(chunks),
            asset.media.media_type,
            asset.media.sample_rate_hz,
            asset.media.channels,
        )

    def run_preflight(
        self,
        asset_id: str,
        *,
        min_snr_db: float = 25.0,
        max_peak_dbtp: float = -1.0,
        max_rt60_s: float = 0.40,
        min_speech_ratio: float = 0.75,
    ) -> dict[str, Any]:
        raw, media_type, sample_rate_hz, channels = self._load_ready_audio(asset_id)
        try:
            audio = decode_wav_or_pcm16(
                raw,
                media_type=media_type,
                sample_rate_hz=sample_rate_hz,
                channels=channels,
                max_bytes=_MAX_ACOUSTIC_BYTES,
                max_duration_ms=_MAX_ACOUSTIC_DURATION_MS,
            )
            health = analyze_acoustic_health(
                audio,
                min_snr_db=min_snr_db,
                max_peak_dbtp=max_peak_dbtp,
                max_rt60_s=max_rt60_s,
                min_speech_ratio=min_speech_ratio,
            )
            profile = analyze_acoustic_profile(audio)
        except MediaLimitError, MediaError:
            raise AcousticServiceError("unsupported_acoustic_media") from None

        return {
            "object": "nexus.acoustic_preflight",
            "asset_id": asset_id,
            "duration_ms": health.duration_ms,
            "sample_rate_hz": health.sample_rate_hz,
            "channels": health.channels,
            "overall_status": health.overall_status,
            "metrics": {
                "snr_db": health.snr_db,
                "peak_dbtp": health.peak_dbtp,
                "rt60_s": health.rt60_s,
                "rt60_status": health.rt60_status,
                "speech_ratio": health.speech_ratio,
                "clipping_detected": health.clipping_detected,
            },
            "checks": {
                "snr_passed": health.snr_passed,
                "peak_passed": health.peak_passed,
                "rt60_passed": health.rt60_passed,
                "speech_ratio_passed": health.speech_ratio_passed,
            },
            "suggested_trim_ms": {
                "start_ms": health.suggested_trim_start_ms,
                "end_ms": health.suggested_trim_end_ms,
            },
            "acoustic_profile": {
                "warmth": profile.warmth,
                "brightness": profile.brightness,
                "pace": profile.pace,
            },
            "waveform_peaks": list(health.waveform_peaks),
        }

    def preview_pause_split(
        self,
        asset_id: str,
        *,
        vad_pause_threshold_ms: int,
    ) -> dict[str, Any]:
        raw, media_type, sample_rate_hz, channels = self._load_ready_audio(asset_id)
        try:
            audio = decode_wav_or_pcm16(
                raw,
                media_type=media_type,
                sample_rate_hz=sample_rate_hz,
                channels=channels,
                max_bytes=_MAX_ACOUSTIC_BYTES,
                max_duration_ms=_MAX_ACOUSTIC_DURATION_MS,
            )
            result = preview_pause_splits(audio, vad_pause_threshold_ms=vad_pause_threshold_ms)
        except MediaLimitError, MediaError:
            raise AcousticServiceError("unsupported_acoustic_media") from None

        return {
            "object": "nexus.pause_split_preview",
            "asset_id": asset_id,
            "duration_ms": result.duration_ms,
            "vad_pause_threshold_ms": result.vad_pause_threshold_ms,
            "split_count": result.split_count,
            "segments": [
                {
                    "id": seg.id,
                    "index": seg.index,
                    "start_ms": seg.start_ms,
                    "end_ms": seg.end_ms,
                    "pause_after_ms": seg.pause_after_ms,
                    "split_after": seg.split_after,
                }
                for seg in result.segments
            ],
        }

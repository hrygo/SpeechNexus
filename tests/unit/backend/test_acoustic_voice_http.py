"""End-to-end HTTP tests for acoustic preflight, pause-split preview, v2 voices, and rollback."""

from __future__ import annotations

import io
import math
import struct
import wave
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

from fastapi.testclient import TestClient

from speechnexus_backend.composition.app import create_app
from speechnexus_backend.speech.application.assets import ContentReader
from speechnexus_backend.speech.domain.assets import (
    AssetError,
    AssetRecord,
    MediaFacts,
    VerifiedObject,
)
from speechnexus_backend.speech.domain.voice_lifecycle import (
    VoiceActivationCommand,
    VoiceActivationConflictError,
    VoiceActivationReceipt,
    VoiceRevisionNotFoundError,
)
from tests.unit.backend.test_health import _settings


def _wav_bytes(samples: list[float], *, sr: int = 16000) -> bytes:
    pcm = bytearray()
    for val in samples:
        code = round(max(-1.0, min(1.0, val)) * 32767.0)
        pcm.extend(struct.pack("<h", max(-32768, min(32767, code))))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(sr)
        handle.writeframes(bytes(pcm))
    return buf.getvalue()


def _sine(ms: int, *, amp: float = 0.45, freq: float = 320.0, sr: int = 16000) -> list[float]:
    return [amp * math.sin(2.0 * math.pi * freq * (i / sr)) for i in range((sr * ms) // 1000)]


def _quiet(ms: int, *, amp: float = 0.0005, sr: int = 16000) -> list[float]:
    return [amp * math.sin(i * 1.6180339) for i in range((sr * ms) // 1000)]


class _BytesReader(ContentReader):
    def __init__(self, data: bytes) -> None:
        self._stream = io.BytesIO(data)

    def read(self, size: int) -> bytes:
        return self._stream.read(size)


class _FakeAssets:
    def __init__(self, blobs: dict[str, tuple[AssetRecord, bytes]]) -> None:
        self._blobs = blobs

    def metadata(self, asset_id: str) -> AssetRecord:
        if asset_id not in self._blobs:
            raise AssetError("asset_not_found")
        return self._blobs[asset_id][0]

    def download(self, asset_id: str, range_header: str | None = None) -> Any:
        record, payload = self._blobs[asset_id]
        if record.status != "ready":
            raise AssetError("asset_unavailable")
        proof = VerifiedObject(
            asset_id=asset_id,
            object_key=record.object_key,
            version_id="v1",
            bytes=len(payload),
            sha256=record.sha256,
            writer_id="writer-demo",
        )

        class _Download:
            def __init__(self) -> None:
                self.asset = record
                self.proof = proof
                self.offset = 0
                self.length = len(payload)
                self.partial = False

        return _Download()

    def content(self, download: Any) -> Generator[bytes]:
        payload = self._blobs[download.asset.asset_id][1]
        yield payload

    @contextmanager
    def open(self, proof: VerifiedObject, offset: int, length: int) -> Generator[ContentReader]:
        yield _BytesReader(b"")


class _FakeVoiceStore:
    def __init__(self) -> None:
        self.active_revision: str | None = "2"
        self.retired: set[str] = {"3"}
        self.revisions: dict[str, str] = {"1": "vrev-01", "2": "vrev-02", "3": "vrev-03"}

    def list_voices(
        self, *, language: str | None, limit: int, cursor: str | None
    ) -> dict[str, Any]:
        return {"object": "nexus.list", "data": [], "has_more": False, "next_cursor": None}

    def get_revision(self, voice_id: str, revision: str) -> dict[str, Any] | None:
        return None

    def list_voice_families_v2(
        self,
        *,
        language: str | None,
        source_type: str | None,
        limit: int,
        cursor: str | None,
    ) -> dict[str, Any]:
        if source_type is not None and source_type != "cloned":
            return {"object": "nexus.list", "data": [], "has_more": False, "next_cursor": None}
        if language is not None and language != "zh-CN":
            return {"object": "nexus.list", "data": [], "has_more": False, "next_cursor": None}
        return {
            "object": "nexus.list",
            "data": [
                {
                    "object": "nexus.voice_family",
                    "voice_id": "voice-anchor-01",
                    "display_name": "企业播报女声",
                    "source_type": "cloned",
                    "active_revision": self.active_revision,
                    "languages": ["zh-CN"],
                    "audio_formats": ["wav", "pcm"],
                    "revisions": [
                        {
                            "revision": rev,
                            "revision_id": rev_id,
                            "selected": rev == self.active_revision and rev not in self.retired,
                            "status": "retired" if rev in self.retired else "published",
                            "published_at": f"2027-01-0{rev}T08:00:00Z",
                            "retired_at": "2027-01-03T09:00:00Z" if rev in self.retired else None,
                        }
                        for rev, rev_id in self.revisions.items()
                    ],
                }
            ],
            "has_more": False,
            "next_cursor": None,
        }

    def activate(self, command: VoiceActivationCommand) -> VoiceActivationReceipt:
        if command.voice_id != "voice-anchor-01" or command.revision not in self.revisions:
            raise VoiceRevisionNotFoundError
        if command.revision in self.retired:
            raise VoiceActivationConflictError("voice_revision_retired")
        if self.active_revision == command.revision:
            if command.expected_active_revision == command.revision:
                return VoiceActivationReceipt(
                    voice_id=command.voice_id,
                    active_revision=command.revision,
                    previous_active_revision=self.active_revision,
                    revision_id=self.revisions[command.revision],
                    updated_at_us=1_798_880_400_000_000,
                    replayed=True,
                )
            raise VoiceActivationConflictError("voice_active_revision_conflict")
        if self.active_revision != command.expected_active_revision:
            raise VoiceActivationConflictError("voice_active_revision_conflict")
        previous = self.active_revision
        self.active_revision = command.revision
        return VoiceActivationReceipt(
            voice_id=command.voice_id,
            active_revision=command.revision,
            previous_active_revision=previous,
            revision_id=self.revisions[command.revision],
            updated_at_us=1_798_880_400_000_000,
            replayed=False,
        )


def _asset(
    asset_id: str,
    payload: bytes,
    *,
    status: str = "ready",
    purpose: str = "voice_reference",
    media_type: str = "audio/wav",
) -> AssetRecord:
    is_audio = media_type.startswith("audio/")
    return AssetRecord(
        asset_id=asset_id,
        workspace_id="workspace-default",
        purpose=purpose,  # type: ignore[arg-type]
        status=status,  # type: ignore[arg-type]
        bytes=len(payload),
        sha256="sha256:" + "1" * 64,
        media=MediaFacts(
            media_type=media_type,
            duration_ms=1800 if is_audio else None,
            sample_rate_hz=16000 if is_audio else None,
            channels=1 if is_audio else None,
        ),
        created_at_us=1_798_880_000_000_000,
        expires_at_us=1_998_880_000_000_000,
        version=1,
        phase="settled" if status == "ready" else "reserved",
        object_key=f"private/assets/{asset_id}/" + "a" * 32,
        request_digest="sha256:" + "2" * 64,
        writer_id="writer-demo" if status == "ready" else None,
        error_code=None,
    )


def test_acoustic_preflight_pass_clipping_reject_and_error_statuses() -> None:
    clean = _wav_bytes(_quiet(100) + _sine(1500) + _quiet(160))
    clipped = _wav_bytes(
        _quiet(80) + [0.98 if (i // 2) % 2 == 0 else -0.98 for i in range(16000)] + _quiet(80)
    )
    fake_assets = _FakeAssets(
        {
            "asset-clean": (_asset("asset-clean", clean), clean),
            "asset-clip": (_asset("asset-clip", clipped), clipped),
            "asset-staging": (_asset("asset-staging", clean, status="staging"), clean),
            "asset-text": (
                _asset(
                    "asset-text",
                    b"hello",
                    purpose="text_input",
                    media_type="text/plain; charset=utf-8",
                ),
                b"hello",
            ),
        }
    )
    app = create_app(settings=_settings(), assets=fake_assets)  # type: ignore[arg-type]
    client = TestClient(app, base_url="http://localhost")

    res_clean = client.post("/v1/nexus/assets/asset-clean/acoustic-preflight", json={})
    assert res_clean.status_code == 200
    body = res_clean.json()
    assert body["overall_status"] == "pass"
    assert body["checks"]["peak_passed"] is True
    assert len(body["waveform_peaks"]) == 128

    res_clip = client.post("/v1/nexus/assets/asset-clip/acoustic-preflight", json={})
    assert res_clip.status_code == 200
    assert res_clip.json()["overall_status"] == "reject"
    assert res_clip.json()["metrics"]["clipping_detected"] is True

    assert client.post("/v1/nexus/assets/asset-missing/acoustic-preflight").status_code == 404
    assert client.post("/v1/nexus/assets/asset-staging/acoustic-preflight").status_code == 409
    assert client.post("/v1/nexus/assets/asset-text/acoustic-preflight").status_code == 422


def test_pause_split_preview_http_endpoint() -> None:
    audio = _wav_bytes(_sine(500) + _quiet(340) + _sine(500) + _quiet(640) + _sine(500))
    fake_assets = _FakeAssets({"asset-split": (_asset("asset-split", audio), audio)})
    app = create_app(settings=_settings(), assets=fake_assets)  # type: ignore[arg-type]
    client = TestClient(app, base_url="http://localhost")

    res_500 = client.post(
        "/v1/nexus/profiles/pause-split-preview",
        json={"asset_id": "asset-split", "vad_pause_threshold_ms": 500},
    )
    assert res_500.status_code == 200
    assert res_500.json()["split_count"] == 1
    assert len(res_500.json()["segments"]) == 3

    res_bad = client.post(
        "/v1/nexus/profiles/pause-split-preview",
        json={"asset_id": "asset-split", "vad_pause_threshold_ms": 10},
    )
    assert res_bad.status_code == 400


def test_voice_families_v2_and_atomic_cas_rollback_v2_to_v1() -> None:
    store = _FakeVoiceStore()
    app = create_app(settings=_settings(), voices=store, voice_activations=store)
    client = TestClient(app, base_url="http://localhost")

    res_list = client.get("/v2/nexus/voices?source_type=cloned&language=zh-CN")
    assert res_list.status_code == 200
    fam = res_list.json()["data"][0]
    assert fam["active_revision"] == "2"
    assert len(fam["revisions"]) == 3

    res_stale = client.post(
        "/v1/nexus/voices/voice-anchor-01/revisions/1/activations",
        headers={"Idempotency-Key": "idem-stale-01"},
        json={"expected_active_revision": "99"},
    )
    assert res_stale.status_code == 409
    assert res_stale.json()["error"]["code"] == "voice_active_revision_conflict"

    res_retired = client.post(
        "/v1/nexus/voices/voice-anchor-01/revisions/3/activations",
        headers={"Idempotency-Key": "idem-retired-01"},
        json={"expected_active_revision": "2"},
    )
    assert res_retired.status_code == 409
    assert res_retired.json()["error"]["code"] == "voice_revision_retired"

    res_ok = client.post(
        "/v1/nexus/voices/voice-anchor-01/revisions/1/activations",
        headers={"Idempotency-Key": "idem-rollback-01"},
        json={"expected_active_revision": "2", "reason": "revert to studio v1"},
    )
    assert res_ok.status_code == 200
    receipt = res_ok.json()
    assert receipt["active_revision"] == "1"
    assert receipt["previous_active_revision"] == "2"
    assert receipt["replayed"] is False

    res_replay = client.post(
        "/v1/nexus/voices/voice-anchor-01/revisions/1/activations",
        headers={"Idempotency-Key": "idem-rollback-02"},
        json={"expected_active_revision": "1"},
    )
    assert res_replay.status_code == 200
    assert res_replay.json()["replayed"] is True

    res_missing = client.post(
        "/v1/nexus/voices/voice-anchor-01/revisions/404/activations",
        headers={"Idempotency-Key": "idem-404"},
        json={"expected_active_revision": "1"},
    )
    assert res_missing.status_code == 404

    assert client.get("/v2/nexus/voices").json()["data"][0]["active_revision"] == "1"


def test_unconfigured_acoustic_and_voice_routes_return_503() -> None:
    app = create_app(settings=_settings())
    client = TestClient(app, base_url="http://localhost")

    assert client.post("/v1/nexus/assets/asset-clean/acoustic-preflight").status_code == 503
    assert (
        client.post(
            "/v1/nexus/profiles/pause-split-preview",
            json={"asset_id": "asset-clean", "vad_pause_threshold_ms": 500},
        ).status_code
        == 503
    )
    assert client.get("/v2/nexus/voices").status_code == 503
    assert (
        client.post(
            "/v1/nexus/voices/voice-anchor-01/revisions/1/activations",
            headers={"Idempotency-Key": "idem-503"},
            json={"expected_active_revision": "2"},
        ).status_code
        == 503
    )

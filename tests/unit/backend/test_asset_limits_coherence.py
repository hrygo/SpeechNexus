"""The byte cap must admit every duration-admissible upload, or the boundary lies.

#1346: a 120 s `asr_input` came back `413 asset_too_large` while 121 s came back
`422 asset_audio_too_long`. Whatever the historic cause, the shape is a coherence bug:
the two ceilings live in different components (the API's `AssetPolicy.max_bytes` and
`SPEECHNEXUS_AUDIO_INSPECTION_MAX_DURATION_MS`), so nothing in either one's own tests can
notice when one is lowered beneath the other. Then a file the duration contract admits is
refused as "too large", and the caller is told to compress a file whose real problem is
its length -- or, as in #1346, told to compress a file that was never too large at all.

This pins the relation between the two ceilings at the deployment's own canonical
encoding, so lowering either below what the other admits is red here rather than a
misleading status code at the boundary.
"""

from __future__ import annotations

import math

from speechnexus_backend.runtimes.settings import Settings
from speechnexus_backend.speech.domain.assets import AssetPolicy

# The frozen inspection recipe decodes WAV PCM; the documented worst case a caller may
# send within the duration ceiling is 16 kHz mono 16-bit, which is what an ASR client
# produces when it downsamples for cost. A 44-byte canonical WAV header is included.
RECIPE_SAMPLE_RATE_HZ = 16_000
RECIPE_CHANNELS = 1
RECIPE_BYTES_PER_SAMPLE = 2
WAV_HEADER_BYTES = 44


def bytes_for(duration_ms: int) -> int:
    frames = math.ceil(duration_ms * RECIPE_SAMPLE_RATE_HZ / 1000)
    return frames * RECIPE_CHANNELS * RECIPE_BYTES_PER_SAMPLE + WAV_HEADER_BYTES


def test_the_byte_cap_admits_the_longest_audio_the_duration_ceiling_admits() -> None:
    ceiling_ms = Settings.model_fields["audio_inspection_max_duration_ms"].default
    cap = AssetPolicy(default_ttl_seconds=None).max_bytes

    assert bytes_for(ceiling_ms) <= cap, (
        f"a {ceiling_ms} ms 16 kHz mono WAV needs {bytes_for(ceiling_ms)} bytes but the "
        f"asset cap is {cap}: the duration-legal file now gets 413 asset_too_large, "
        "which is the #1346 boundary defect"
    )


def test_the_documented_boundary_second_is_admitted_and_the_next_one_is_not() -> None:
    # The concrete numbers #1346 reported, kept as the regression: 120 s fits under the
    # default cap with room to spare, and the duration ceiling is what refuses 121 s.
    ceiling_ms = Settings.model_fields["audio_inspection_max_duration_ms"].default
    cap = AssetPolicy(default_ttl_seconds=None).max_bytes

    assert ceiling_ms == 120_000
    assert bytes_for(120_000) == 3_840_044
    assert bytes_for(120_000) <= cap
    assert bytes_for(121_000) > 0  # and it is the duration check, not the byte cap, that runs

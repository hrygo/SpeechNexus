from __future__ import annotations

import json
import runpy
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
INITIALIZER = ROOT / "deploy/cluster/compute/stage-file-tts.py"
PRIVATE_EXAMPLES = ROOT / "deploy/private"
CONFIG = "gateway-file-tts.json"
ENDPOINT = "gateway-file-tts-endpoint.json"


@pytest.mark.parametrize(
    ("shared_slot", "pool_id", "expected_error"),
    [
        (None, "tts-batch", None),
        (True, "tts-realtime", None),
        (False, "tts-realtime", "invalid gateway-file-tts-endpoint.json"),
        (True, "tts-batch", "invalid gateway-file-tts-endpoint.json"),
        ("true", "tts-batch", "shared_realtime_slot must be a boolean"),
    ],
)
def test_file_tts_staging_respects_the_declared_pool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    shared_slot: bool | str | None,
    pool_id: str,
    expected_error: str | None,
) -> None:
    tts = tmp_path / "tts"
    tts.mkdir()
    files = {}
    for filename in (CONFIG, ENDPOINT):
        example = filename.replace(".json", ".example.json")
        files[filename] = json.loads((PRIVATE_EXAMPLES / example).read_text())
    config = files[CONFIG]
    config["controlled_endpoint_file"] = f"/etc/speechnexus/{ENDPOINT}"
    if shared_slot is not None:
        config["shared_realtime_slot"] = shared_slot
    files[ENDPOINT]["target"]["pool_id"] = pool_id
    for filename, data in files.items():
        (tts / filename).write_text(json.dumps(data))
    (tmp_path / "gateway-file-asr-endpoint.json").write_text('{"address":"10.0.0.12"}')
    monkeypatch.setenv("SPEECHNEXUS_GATEWAY_FILE_TTS_CONFIG_FILE", f"/etc/speechnexus/{CONFIG}")
    monkeypatch.setenv("SPEECHNEXUS_ENGINE_ALLOWED_ADDRESSES", "10.0.0.11")
    monkeypatch.setenv("FILE_TTS_ENGINE_ADDRESS", "10.0.0.11:18101")
    monkeypatch.setenv("FILE_TTS_RESULT_BUCKET", "speechnexus-results")
    payloads = runpy.run_path(str(INITIALIZER))["_payloads"]

    if expected_error is None:
        staged = payloads(tmp_path)
        assert json.loads(staged[ENDPOINT]) == files[ENDPOINT]
    else:
        with pytest.raises(SystemExit, match=expected_error):
            payloads(tmp_path)

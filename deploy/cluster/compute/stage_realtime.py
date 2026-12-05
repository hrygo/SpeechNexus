"""Validate and stage the compute gateway's private realtime lane files."""

from __future__ import annotations

import argparse
import json
import os
import stat
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from speechnexus_gateway.settings import Settings

CONFIG_DIRECTORY = Path("/etc/speechnexus")
PRIVATE_DIRECTORY = "REALTIME_PRIVATE_DIR"
ASR_PREVIEW_LANE = "asr_preview"
LANES = {
    "asr": (
        "REALTIME_ASR_ENGINE_ADDRESS",
        "SPEECHNEXUS_GATEWAY_REALTIME_ASR_ENDPOINT_FILE",
        "gateway-realtime-asr-endpoint.json",
    ),
    ASR_PREVIEW_LANE: (
        "REALTIME_ASR_PREVIEW_ENGINE_ADDRESS",
        "SPEECHNEXUS_GATEWAY_REALTIME_ASR_PREVIEW_ENDPOINT_FILE",
        "gateway-realtime-asr-preview-endpoint.json",
    ),
    "tts": (
        "REALTIME_TTS_ENGINE_ADDRESS",
        "SPEECHNEXUS_GATEWAY_REALTIME_TTS_CONFIG_FILE",
        "gateway-realtime-tts.json",
    ),
}
_TTS_ENDPOINT = "gateway-realtime-tts-endpoint.json"


def _copy_private(source: Path, staging: Path) -> Path:
    limit = 65536
    try:
        descriptor = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as handle:
            metadata = os.fstat(handle.fileno())
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077:
                raise ValueError
            payload = handle.read(limit + 1)
            if not 0 < len(payload) <= limit:
                raise ValueError
    except OSError, ValueError:
        raise ValueError(f"{source.name} must be a bounded private regular file") from None
    target = staging / source.name
    with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as handle:
        handle.write(payload)
    return target


def _enabled_configs() -> dict[str, tuple[str, str]]:
    enabled = {}
    for lane, (address_key, config_key, name) in LANES.items():
        address = os.environ.get(address_key, "")
        config = os.environ.get(config_key, "")
        if not address and not config:
            continue
        if not address or config != str(CONFIG_DIRECTORY / name):
            raise ValueError(f"{address_key} and {config_key} must configure the same lane")
        enabled[lane] = (name, address)
    if ASR_PREVIEW_LANE in enabled and "asr" not in enabled:
        raise ValueError(f"{LANES[ASR_PREVIEW_LANE][0]} requires {LANES['asr'][0]}")
    if bool(enabled) != bool(os.environ.get(PRIVATE_DIRECTORY, "")):
        raise ValueError(f"{PRIVATE_DIRECTORY} must be set exactly when a realtime lane is enabled")
    return enabled


def _validate_tts(config: Path, endpoint: Path, settings: Settings) -> str:
    from speechnexus_gateway.private_deployment import nonfinite, unique_pairs
    from speechnexus_gateway.realtime_tts_runtime import load_realtime_tts_configuration

    try:
        document = json.loads(
            config.read_bytes(), object_pairs_hook=unique_pairs, parse_constant=nonfinite
        )
        if not isinstance(document, dict) or document.get("controlled_endpoint_file") != str(
            CONFIG_DIRECTORY / _TTS_ENDPOINT
        ):
            raise ValueError
    except ValueError, RecursionError:
        raise ValueError(
            f"{config.name} must reference {CONFIG_DIRECTORY / _TTS_ENDPOINT}"
        ) from None
    # The production loader validates the snapshot and finds its staged private endpoint.
    validation = config.with_name("validate-realtime-tts.json")
    validation.touch(mode=0o600, exist_ok=False)
    document["controlled_endpoint_file"] = str(endpoint)
    validation.write_text(json.dumps(document), encoding="utf-8")
    tts = load_realtime_tts_configuration(
        settings.model_copy(
            update={
                "realtime_tts_config_file": validation,
            }
        )
    )
    assert tts is not None
    return tts.endpoint.base_url


def _stage(source: Path, output: Path, enabled: dict[str, tuple[str, str]]) -> None:
    from speechnexus_gateway.realtime_asr_runtime import load_realtime_asr_configuration
    from speechnexus_gateway.settings import Settings

    # Only the paths and target identity are needed by the production configuration loaders.
    settings = Settings.model_construct(
        node_id=os.environ["SPEECHNEXUS_GATEWAY_NODE_ID"],
        gateway_id=os.environ["SPEECHNEXUS_GATEWAY_GATEWAY_ID"],
    )
    with TemporaryDirectory(dir=output) as work:
        staging = Path(work)
        install = staging / "install"
        install.mkdir()
        files: list[Path] = []
        for lane, (name, address) in enabled.items():
            config = _copy_private(source / name, staging)
            files.append(config)
            if lane == "tts":
                endpoint = _copy_private(source / _TTS_ENDPOINT, staging)
                files.append(endpoint)
                origin = _validate_tts(config, endpoint, settings)
            else:
                preview = lane == ASR_PREVIEW_LANE
                setting = (
                    "realtime_asr_preview_endpoint_file"
                    if preview
                    else "realtime_asr_endpoint_file"
                )
                asr = load_realtime_asr_configuration(
                    settings.model_copy(update={setting: config}),
                    stage_role="asr_preview" if preview else "asr_review",
                )
                assert asr is not None
                origin = asr.base_url
            if origin != f"http://{address}":
                raise ValueError(f"{name} must match {LANES[lane][0]}")

        for path in files:
            subprocess.run(
                ["install", "-o", "10001", "-g", "10001", "-m", "600", path, install / path.name],
                check=True,
            )
        for path in files:
            (install / path.name).replace(output / path.name)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    try:
        enabled = _enabled_configs()
        if enabled:
            _stage(args.source, args.output, enabled)
    except ValueError as error:
        raise SystemExit(f"config-init: {error}") from None
    except OSError, KeyError, subprocess.SubprocessError:
        raise SystemExit(
            "config-init: could not stage the realtime gateway configuration"
        ) from None


if __name__ == "__main__":
    main()

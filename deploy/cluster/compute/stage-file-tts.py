"""Stage the compute gateway's configured file TTS lane before startup."""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Any, NoReturn

from speechnexus_gateway.infrastructure.vllm_tts import load_controlled_tts_endpoint
from speechnexus_gateway.private_deployment import nonfinite, unique_pairs

_CONFIG_KEY = "SPEECHNEXUS_GATEWAY_FILE_TTS_CONFIG_FILE"
_OBJECT_ACCESS_KEY = "SPEECHNEXUS_GATEWAY_FILE_TTS_OBJECT_ACCESS_KEY"
_OBJECT_SECRET_KEY = "SPEECHNEXUS_GATEWAY_FILE_TTS_OBJECT_SECRET_KEY"
_PRIVATE_DIRECTORY_KEY = "FILE_TTS_PRIVATE_DIR"
_ENGINE_ADDRESS_KEY = "FILE_TTS_ENGINE_ADDRESS"
_RESULT_BUCKET_KEY = "FILE_TTS_RESULT_BUCKET"
_TTS_INPUTS = (
    _CONFIG_KEY,
    _OBJECT_ACCESS_KEY,
    _OBJECT_SECRET_KEY,
    _PRIVATE_DIRECTORY_KEY,
    _ENGINE_ADDRESS_KEY,
    _RESULT_BUCKET_KEY,
)

_CONFIG_NAME = "gateway-file-tts.json"
_TTS_ENDPOINT_NAME = "gateway-file-tts-endpoint.json"
_ASR_ENDPOINT_NAME = "gateway-file-asr-endpoint.json"
_CA_NAME = "gateway-file-tts-ca.pem"
_GATEWAY_CONFIG_DIRECTORY = Path("/etc/speechnexus")


def _refuse(message: str) -> NoReturn:
    raise SystemExit(f"config-init: {message}")


def _read_private(path: Path) -> bytes:
    # Bound the initializer's copy. The gateway applies its per-format limits.
    limit = 1024 * 1024
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as source:
            if stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                value = source.read(limit + 1)
                if 0 < len(value) <= limit:
                    return value
    except OSError:
        pass
    _refuse(f"{path.name} must be a nonempty, bounded regular file in {_PRIVATE_DIRECTORY_KEY}")


def _read_json(data: bytes, name: str) -> dict[str, Any]:
    try:
        document = json.loads(data, object_pairs_hook=unique_pairs, parse_constant=nonfinite)
        if isinstance(document, dict):
            return document
    except ValueError, RecursionError:
        pass
    _refuse(f"{name} must be a JSON object with unique keys")


def _enabled() -> bool:
    enabled = os.environ["FILE_TTS_ENABLED"]
    if enabled == "false":
        if any(os.environ[key] for key in _TTS_INPUTS):
            _refuse("FILE_TTS_ENABLED=false requires all file TTS inputs to be unset")
        return False
    if enabled != "true":
        _refuse("FILE_TTS_ENABLED must be true or false")
    for key in _TTS_INPUTS:
        value = os.environ[key]
        if not value or value != value.strip():
            _refuse(f"{key} must be supplied without surrounding whitespace")
    host_directory = Path(os.path.normpath(os.environ[_PRIVATE_DIRECTORY_KEY]))
    if not host_directory.is_absolute() or host_directory == Path(host_directory.anchor):
        _refuse(f"{_PRIVATE_DIRECTORY_KEY} must be an absolute compute-host private directory")
    for tts_key, asr_key in (
        (_OBJECT_ACCESS_KEY, "SPEECHNEXUS_GATEWAY_FILE_ASR_OBJECT_ACCESS_KEY"),
        (_OBJECT_SECRET_KEY, "SPEECHNEXUS_GATEWAY_FILE_ASR_OBJECT_SECRET_KEY"),
    ):
        if os.environ[tts_key] == os.environ[asr_key]:
            _refuse(f"{tts_key} must use the dedicated TTS object storage identity")
    return True


def _check_engine(endpoint_payload: bytes, asr_path: Path, *, shared_realtime_slot: bool) -> None:
    with tempfile.NamedTemporaryFile() as descriptor:
        descriptor.write(endpoint_payload)
        descriptor.flush()
        try:
            engine = load_controlled_tts_endpoint(
                Path(descriptor.name), shared_realtime_slot=shared_realtime_slot
            )
        except ValueError:
            _refuse(
                f"invalid {_TTS_ENDPOINT_NAME}; check the controlled target and "
                "ENGINE_ALLOWED_ADDRESSES"
            )
    try:
        asr_engine = _read_json(asr_path.read_bytes(), asr_path.name)
        asr_address = asr_engine.get("address")
        if not isinstance(asr_address, str):
            raise ValueError
        asr_host = ipaddress.ip_address(asr_address)
    except OSError, ValueError:
        _refuse(f"{asr_path.name} must declare its engine IP address")
    host = ipaddress.ip_address(engine.address)
    if host == asr_host or host.is_loopback:
        _refuse(f"{_ENGINE_ADDRESS_KEY} requires a separate private TTS endpoint")
    if engine.base_url.removeprefix("http://") != os.environ[_ENGINE_ADDRESS_KEY]:
        _refuse(f"{_TTS_ENDPOINT_NAME} must match {_ENGINE_ADDRESS_KEY}")


def _payloads(source: Path) -> dict[str, bytes]:
    if os.environ[_CONFIG_KEY] != str(_GATEWAY_CONFIG_DIRECTORY / _CONFIG_NAME):
        _refuse(f"{_CONFIG_KEY} must reference {_CONFIG_NAME} in {_GATEWAY_CONFIG_DIRECTORY}")
    private = source / "tts"
    payloads = {
        _CONFIG_NAME: _read_private(private / _CONFIG_NAME),
        _TTS_ENDPOINT_NAME: _read_private(private / _TTS_ENDPOINT_NAME),
    }
    config = _read_json(payloads[_CONFIG_NAME], _CONFIG_NAME)
    if config.get("controlled_endpoint_file") != str(
        _GATEWAY_CONFIG_DIRECTORY / _TTS_ENDPOINT_NAME
    ):
        _refuse(
            f"{_CONFIG_NAME} must reference {_TTS_ENDPOINT_NAME} in {_GATEWAY_CONFIG_DIRECTORY}"
        )
    objects = config.get("objects")
    if (
        not isinstance(objects, dict)
        or objects.get("result_bucket") != os.environ[_RESULT_BUCKET_KEY]
    ):
        _refuse(f"{_CONFIG_NAME} objects.result_bucket must match {_RESULT_BUCKET_KEY}")
    ca = objects.get("tls_ca_file")
    if ca is not None:
        if ca != str(_GATEWAY_CONFIG_DIRECTORY / _CA_NAME):
            _refuse(
                f"{_CONFIG_NAME} objects.tls_ca_file must reference {_CA_NAME} "
                f"in {_GATEWAY_CONFIG_DIRECTORY}"
            )
        payloads[_CA_NAME] = _read_private(private / _CA_NAME)
    shared_realtime_slot = config.get("shared_realtime_slot", False)
    if not isinstance(shared_realtime_slot, bool):
        _refuse(f"{_CONFIG_NAME} shared_realtime_slot must be a boolean")
    _check_engine(
        payloads[_TTS_ENDPOINT_NAME],
        source / _ASR_ENDPOINT_NAME,
        shared_realtime_slot=shared_realtime_slot,
    )
    return payloads


def _stage(payloads: dict[str, bytes], output: Path) -> None:
    with tempfile.TemporaryDirectory(dir=output) as temporary:
        staging = Path(temporary)
        source = staging / "source"
        for name, value in payloads.items():
            source.write_bytes(value)
            subprocess.run(
                ["install", "-o", "10001", "-g", "10001", "-m", "600", source, staging / name],
                check=True,
            )
        for name in payloads:
            (staging / name).replace(output / name)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    if _enabled():
        _stage(_payloads(args.source), args.output)


if __name__ == "__main__":
    main()

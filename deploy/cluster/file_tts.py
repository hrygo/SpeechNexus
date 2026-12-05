"""Shared CustomVoice configuration facts for the cluster renderers."""

from __future__ import annotations

import tempfile
from collections.abc import Mapping
from ipaddress import ip_address
from pathlib import Path

FLAG = "FILE_TTS_ENABLED"
ADDRESS = "FILE_TTS_ENGINE_ADDRESS"
RESULT_BUCKET = "speechnexus-results"


def parse_env(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip()
    return values


def read_versions(path: Path) -> dict[str, str]:
    try:
        return parse_env(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def write_private(path: Path, content: str) -> None:
    """Replace a private deployment file without exposing an intermediate write."""
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(content)
            handle.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def service_pair(versions: Mapping[str, str], key: str) -> tuple[str, int]:
    """A host-reachable private Service IP and port from deployment facts."""
    host, delimiter, port = versions.get(key, "").rpartition(":")
    try:
        address = ip_address(host.removeprefix("[").removesuffix("]"))
    except ValueError:
        raise ValueError(f"{key} must declare a private Service IP:port") from None
    if (
        not delimiter
        or not port.isascii()
        or not port.isdecimal()
        or not 1 <= len(port) <= 5
        or not 1 <= int(port) <= 65535
        or "%" in host
        or host != (f"[{address}]" if address.version == 6 else str(address))
        or not address.is_private
        or address.is_loopback
        or address.is_unspecified
        or address.is_multicast
        or address.is_link_local
        or address.is_reserved
    ):
        raise ValueError(f"{key} must declare a private Service IP:port")
    return str(address), int(port)


def enabled(versions: Mapping[str, str]) -> bool:
    flag = versions.get(FLAG) or "false"
    if flag not in {"false", "true"}:
        raise ValueError(f"{FLAG} must be true or false")
    if flag == "false":
        return False
    tts_host, _ = service_pair(versions, ADDRESS)
    asr_host, _ = service_pair(versions, "ENGINE_ADDRESS")
    if tts_host == asr_host:
        raise ValueError(f"{ADDRESS} must use a different Service IP from ENGINE_ADDRESS")
    return True

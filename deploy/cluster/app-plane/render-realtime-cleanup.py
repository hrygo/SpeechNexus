#!/usr/bin/env python3
"""Render the opt-in realtime session cleanup Deployment as Kubernetes JSON."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

CLUSTER = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CLUSTER))
from file_tts import read_versions  # noqa: E402
from realtime import cleanup_manifest, deployment_id  # noqa: E402

DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def secret_name(value: str) -> str:
    if len(value) > 253 or not all(DNS_LABEL.fullmatch(label) for label in value.split(".")):
        raise argparse.ArgumentTypeError("must be a Kubernetes Secret name")
    return value


def literal_deployment_id(value: str) -> str:
    try:
        return deployment_id(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--deployment-id", required=True, type=literal_deployment_id)
    parser.add_argument("--credentials-secret", required=True, type=secret_name)
    parser.add_argument("--versions-file", type=Path, default=CLUSTER / "versions.env")
    options = parser.parse_args()
    try:
        image = read_versions(options.versions_file).get("PYTHON_IMAGE", "")
    except (OSError, UnicodeError) as error:
        parser.error(f"unable to read the versions file for PYTHON_IMAGE ({type(error).__name__})")
    if not re.fullmatch(r"[A-Za-z0-9._:/@-]+", image):
        parser.error("versions file must define a PYTHON_IMAGE reference")
    manifest = cleanup_manifest(options.deployment_id, options.credentials_secret, image)
    print(json.dumps(manifest, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Render the two-host runtime environment files from the reference example.

Outputs, both mode 0600 and never committed:

* ``.runtime/cluster/compose.env`` - the application-plane values, straight from
  ``deploy/compose.env.example`` with every ``change-me*`` literal replaced by one
  random token per distinct literal (so the DSNs inline and the
  ``*_ROLE_PASSWORD`` keys stay consistent).
* ``.runtime/cluster/compute.env`` - the compute-plane values, derived from the
  above. Database URLs are re-pointed at the coordination database's address as
  recorded in ``versions.env`` (``COORDINATION_DB_ADDRESS``), because the compute
  host has no route to the in-cluster Service *name*: the connection is direct to
  the Service's cluster IP, with no tunnel process in between.
  ``deploy/cluster/compute/compose.yaml`` reads these names with Compose's own
  interpolation, so the committed file holds no credentials.

The two ``sn_disable_*`` roles exist in the reference runbook but not in the example
file. This script provisions their passwords and DSNs on first run and appends them
to an existing file, so the binding-disable worker has a real identity instead of an
empty value.

Re-running keeps existing secrets and only fills in what is missing.
"""

from __future__ import annotations

import re
import secrets
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "deploy/compose.env.example"
VERSIONS = ROOT / "deploy/cluster/versions.env"
TARGET = ROOT / ".runtime/cluster/compose.env"
COMPUTE = ROOT / ".runtime/cluster/compute.env"
LITERAL = re.compile(r"change-me[-a-z0-9]*")

PROVISIONED_ROLES = {
    "SPEECHNEXUS_DISABLE_SCAN_ROLE_PASSWORD": (
        "SPEECHNEXUS_DISABLE_DATABASE_URL",
        "sn_disable_scan",
    ),
    "SPEECHNEXUS_DISABLE_SETTLE_ROLE_PASSWORD": (
        "SPEECHNEXUS_DISABLE_SETTLEMENT_DATABASE_URL",
        "sn_disable_settle",
    ),
    # The readiness checker's cancellation-debt detail (abandoned_judgments). Optional
    # by design: an installation that leaves the key unset reports `not_configured`,
    # which is honest; this script provides the password and DSN once so an
    # installation that wants the detail does not hand-edit a credential.
    "SPEECHNEXUS_CANCELLATION_DEBT_READER_ROLE_PASSWORD": (
        "SPEECHNEXUS_READINESS_CANCELLATION_DSN",
        "sn_cancellation_debt_reader",
    ),
}


def parse(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key] = value
    return values


def ensure_provisioned_roles(text: str) -> str:
    """Give every role outside the example file a password and a DSN, once.

    The binding-disable workers and the readiness checker's cancellation-debt
    detail are not in the reference example, so this script supplies them: one
    random password per role, the DSN that inlines it, and no comment marker an
    operator has to remember to remove.
    """
    values = parse(text)
    lines = text.splitlines()
    for password_key, (dsn_key, role) in PROVISIONED_ROLES.items():
        password = values.get(password_key)
        if not password:
            password = secrets.token_urlsafe(32)
            lines.append(f"{password_key}={password}")
            values[password_key] = password
        dsn = f"postgresql://{role}:{password}@postgres:5432/speechnexus"
        replaced = False
        for index, line in enumerate(lines):
            if line.startswith(f"{dsn_key}=") and not line.partition("=")[2].strip():
                lines[index] = f"{dsn_key}={dsn}"
                replaced = True
        if not replaced and dsn_key not in values:
            lines.append(f"{dsn_key}={dsn}")
        values[dsn_key] = dsn
    return "\n".join(lines) + "\n"


def to_coordination_address(dsn: str, address: str) -> str:
    """Point a DSN at the coordination database's host-reachable address."""

    parts = urlsplit(dsn)
    host, _, port = address.partition(":")
    netloc = parts.netloc.replace(f"@{parts.hostname}", f"@{host}", 1)
    if parts.port and port:
        netloc = netloc.replace(f":{parts.port}", f":{port}", 1)
    elif port:
        netloc = netloc.replace(f"@{host}", f"@{host}:{port}", 1)
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def engine_address(versions: dict[str, str]) -> str:
    """The address the host-side shim forwards to, preferring the install fact.

    The engine is a Pod behind the stable Service, so the address is that Service's
    ClusterIP: it survives every Pod replacement, and the compute host has no cluster
    DNS, so it cannot be the Service name either. Like ``COORDINATION_DB_ADDRESS``
    (same file, same reason) it is a per-installation fact and belongs in the
    gitignored ``versions.env`` -- one definition point, no hand-following.

    The old form kept whatever ``compute.env`` already had, because the address used
    to be a controller-created **container** address that only the operator saw after a
    prepare. With Pods that carry-over is a hazard rather than a convenience: a stale
    value from the docker-era engine (or from another installation's file) renders a
    dead route and the shim starts with it (#1253 reproduced this on 2026-11-29). The
    carried-over value stays as the fallback for an installation that has not added
    the key yet, so nothing that works today stops working.
    """
    return versions.get("ENGINE_ADDRESS") or preserved_engine_address() or ""


def engine_allowed_addresses(address: str) -> str:
    """The gateway's declared engine addresses, derived from ``ENGINE_ADDRESS``.

    One value, two spellings: the harness dials ``ENGINE_ADDRESS`` (the Service
    ClusterIP) in the default direct form, and ``127.0.0.1`` while the shim is still in
    front of it. Both are declared so switching forms is a render change, not an
    environment edit -- and an address that appears in neither is refused at startup.
    """
    host = address.rpartition(":")[0].strip("[]")
    if not host:
        return ""
    return f"127.0.0.1,{host}"


def preserved_engine_address() -> str | None:
    """The address already recorded in ``compute.env``, if any (see engine_address)."""
    if not COMPUTE.exists():
        return None
    for line in COMPUTE.read_text().splitlines():
        if line.startswith("ENGINE_ADDRESS="):
            return line.partition("=")[2].strip() or None
    return None


def render_compute(values: dict[str, str], versions: dict[str, str]) -> str:
    model_dir = versions["ASR_MODEL_DIR"]
    silero = values.get("SPEECHNEXUS_SILERO_VAD_PATH") or str(
        Path(model_dir).parent / "silero-vad/silero_vad.onnx"
    )
    # The compute host has no cluster DNS, so it dials the coordination Service's
    # cluster IP. That address is a per-installation fact recorded in the gitignored
    # `versions.env` (`COORDINATION_DB_ADDRESS`); it replaced the manual reverse
    # tunnel the compute plane used to depend on. Without the key the rendered DSN
    # keeps the registration DSN unchanged, which resolves only *inside* the
    # cluster -- so a compute-plane install must set the key.
    coordination_address = versions.get("COORDINATION_DB_ADDRESS")
    entries = {
        "PYTHON_IMAGE": versions["PYTHON_IMAGE"],
        "CONTROLLER_IMAGE": versions.get("CONTROLLER_IMAGE")
        or f"speechnexus-node-controller:{versions['REPO_SHA']}",
        **{
            key: to_coordination_address(dsn, coordination_address) if coordination_address else dsn
            for key, dsn in (
                (
                    "COMPUTE_GATEWAY_CONTROL_DATABASE_URL",
                    values["SPEECHNEXUS_GATEWAY_CONTROL_DATABASE_URL"],
                ),
                (
                    "COMPUTE_GATEWAY_QUERY_DATABASE_URL",
                    values["SPEECHNEXUS_GATEWAY_CONTROL_QUERY_DATABASE_URL"],
                ),
                ("COMPUTE_DISABLE_DATABASE_URL", values["SPEECHNEXUS_DISABLE_DATABASE_URL"]),
                (
                    "COMPUTE_DISABLE_SETTLEMENT_DATABASE_URL",
                    values["SPEECHNEXUS_DISABLE_SETTLEMENT_DATABASE_URL"],
                ),
            )
        },
        "COMPONENT_TOKEN": values["SPEECHNEXUS_EXECUTION_GATEWAY_COMPONENT_CREDENTIAL"],
        "MINIO_ROOT_USER": values["MINIO_ROOT_USER"],
        "MINIO_ROOT_PASSWORD": values["MINIO_ROOT_PASSWORD"],
        "OBJECT_STORAGE_BUCKET": values.get("SPEECHNEXUS_OBJECT_STORAGE_BUCKET")
        or "speechnexus-results",
        "SILERO_VAD_PATH": silero,
        # Deliberately no default: rendering a guessed address would point the shim at
        # something that is not this installation's engine. An empty value makes
        # Compose refuse to start the shim with a message naming the variable.
        "ENGINE_ADDRESS": engine_address(versions),
        # The gateway refuses to dial an address the deployment did not declare
        # (SPEECHNEXUS_ENGINE_ALLOWED_ADDRESSES, see render-gateway-endpoint.py). The
        # declaration is derived here from the same single value, so a re-rendered
        # ClusterIP cannot leave the allowlist behind: the loopback entry keeps the
        # shim form usable during the transition, and the engine host is whatever
        # ENGINE_ADDRESS says.
        "ENGINE_ALLOWED_ADDRESSES": engine_allowed_addresses(engine_address(versions)),
        # VRAM bound for one engine. The approved template carries no GPU memory
        # number, so a deployment states it here: either the ratio directly, or the
        # budget plus the card's total so the controller derives the ratio. Nothing
        # is rendered as a default ratio, because 0.9 of a 122 GiB card is 110 GiB --
        # a bound that contradicts the 12 GiB instance the template promises and
        # only fails once the card is shared (#1262). With all three blank the
        # controller refuses a GPU template at prepare and names these keys.
        "SPEECHNEXUS_CONTROLLER_ENGINE_GPU_MEMORY_MIB": values.get(
            "SPEECHNEXUS_ENGINE_GPU_MEMORY_MIB", "12316"
        ),
        "SPEECHNEXUS_CONTROLLER_ENGINE_GPU_TOTAL_MIB": values.get(
            "SPEECHNEXUS_ENGINE_GPU_TOTAL_MIB", ""
        ),
        "SPEECHNEXUS_CONTROLLER_ENGINE_GPU_MEMORY_UTILIZATION": values.get(
            "SPEECHNEXUS_ENGINE_GPU_MEMORY_UTILIZATION", ""
        ),
        "SPEECHNEXUS_CONTROLLER_ENGINE_LIBVGPU_PATH": values.get(
            "SPEECHNEXUS_ENGINE_LIBVGPU_PATH", "/opt/speechnexus/libvgpu.so"
        ),
    }
    header = (
        "# Compute-plane values for deploy/cluster/compute/compose.yaml.\n"
        "# Generated by deploy/cluster/init-env.py; never committed.\n"
    )
    return header + "".join(f"{key}={value}\n" for key, value in entries.items())


def main() -> int:
    versions = parse(VERSIONS.read_text())
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    COMPUTE.parent.mkdir(parents=True, exist_ok=True)

    if TARGET.exists():
        text = ensure_provisioned_roles(TARGET.read_text())
        unchanged = text == TARGET.read_text()
        TARGET.write_text(text)
        TARGET.chmod(0o600)
        print(f"{'kept' if unchanged else 'updated'} {TARGET}")
    else:
        text = EXAMPLE.read_text()
        literals = set(LITERAL.findall(text))
        replacements = {literal: secrets.token_urlsafe(32) for literal in literals}
        for literal, token in replacements.items():
            text = text.replace(literal, token)
        leftover = LITERAL.findall(text)
        if leftover:
            raise SystemExit(f"unreplaced placeholders remain: {sorted(set(leftover))}")
        text = ensure_provisioned_roles(text)
        TARGET.write_text(text)
        TARGET.chmod(0o600)
        print(f"wrote {TARGET} with {len(replacements)} generated secrets")

    values = parse(TARGET.read_text())
    missing = [
        key
        for key in (
            "SPEECHNEXUS_GATEWAY_CONTROL_DATABASE_URL",
            "SPEECHNEXUS_GATEWAY_CONTROL_QUERY_DATABASE_URL",
            "SPEECHNEXUS_JOB_DISPATCH_DATABASE_URL",
            "SPEECHNEXUS_EXECUTION_GATEWAY_COMPONENT_CREDENTIAL",
            "MINIO_ROOT_USER",
            "MINIO_ROOT_PASSWORD",
        )
        if not values.get(key)
    ]
    if missing:
        raise SystemExit(f"compose.env is missing values for: {', '.join(missing)}")

    COMPUTE.write_text(render_compute(values, versions))
    COMPUTE.chmod(0o600)
    print(f"wrote {COMPUTE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

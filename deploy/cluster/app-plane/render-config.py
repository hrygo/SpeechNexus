#!/usr/bin/env python3
"""Render the app-plane Secret and ConfigMap objects from the deployment env file.

Inputs: ``.runtime/cluster/compose.env`` (written by ``deploy/cluster/init-env.py``)
and ``.runtime/cluster/private/`` (recipes and realtime gateway configuration).
``deploy/cluster/versions.env``
opts the full assembly into file TTS. Nothing secret is passed on a command line,
printed, or written outside ``.runtime``.

Three topologies, because the coordination database reaches the application plane in
a different way in each state of the move into the cluster. The database and the
object storage/engine hop are moved separately, so they are separate switches:

``in-cluster`` (default)
    Database, object storage and the engine Service are all reached by their
    cluster names -- the target assembly, once the whole plane runs here.
``tunnel``
    Only the readiness report and renewal are rendered, against the *existing*
    coordination database and object storage through the reverse tunnels that are
    already up on the host (``127.0.0.1:15440`` and ``127.0.0.1:19100``). The engine is
    reached by its Service name in every topology: the readiness units join the host
    network for the tunnels and keep ``ClusterFirstWithHostNet``, so Service DNS works
    there and the host-loopback hop the port shim used to provide is not needed.
``data-plane``
    The coordination database has moved into the cluster (its own StatefulSet on a
    fresh volume), while object storage and the engine still answer on the host's
    loopback. Only the objects the database move needs are rendered: the two
    credential Secrets its StatefulSet/migration Job read, and the readiness units
    that now read the new database. This is the state between "prepare the target"
    and "move the writing side" in #1280, and it is deliberately not a superset of
    ``in-cluster``: rendering the rest here would build an application plane whose
    writers are still on the old database.
"""

from __future__ import annotations

import argparse
import json
import re
import stat
import subprocess
import sys
import tempfile
from ipaddress import ip_address
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import quote, urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parents[3]
CLUSTER = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CLUSTER))
import file_tts  # noqa: E402
import realtime  # noqa: E402

RUNTIME = ROOT / ".runtime/cluster"
ENV_FILE = RUNTIME / "compose.env"
PRIVATE = RUNTIME / "private"
VERSIONS = CLUSTER / "versions.env"
NAMESPACE = "speechnexus"
BUCKET = file_tts.RESULT_BUCKET


def role_dsn(env: dict[str, str], role: str, password_key: str) -> str:
    """Build one role DSN from the single password definition point."""
    password = env[password_key]
    if not password:
        raise SystemExit(f"{password_key} is blank: provision the role before rendering")
    return f"postgresql://{role}:{quote(password, safe='')}@postgres:5432/{env['POSTGRES_DB']}"


# The two-host link reaches the gateway through the bridge, not loopback, so the
# component credential would travel in clear text. The runtime refuses that unless
# the deployment states the exact origin, so the origin is written once here and
# passed to both credential-presenting app-plane units.
BRIDGE_GATEWAY_ORIGIN = "http://bridge.speechnexus.svc:18010"

# The gateway binds the compute host's loopback and nothing broader: publishing an
# admin surface on a routable address is not a deployment this assembly allows. So
# a unit inside the compute cluster reaches it the same way the readiness units
# reach their tunnels -- by joining the host network -- and states that loopback
# origin. Plain HTTP is acceptable there because the runtime's rule is about the
# hop, and this hop never leaves the host.
HOST_GATEWAY_ORIGIN = "http://127.0.0.1:8010"


def gateway_origin(topology: str) -> str:
    """Where the gateway credential is presented, from where the app plane runs.

    One switch, read by every unit that presents the component credential. The
    ``in-cluster`` value only works because those units are deployed with
    ``hostNetwork: true``; ``api.yaml`` and ``workers.yaml`` say so, and
    ``tests/ci/test_render_config_topologies.py`` fails if the two disagree.
    """
    return HOST_GATEWAY_ORIGIN if topology == "in-cluster" else BRIDGE_GATEWAY_ORIGIN


# The engine address is the one value that must not be copied from anywhere: it is
# where the running instance answers, and it changes with every generation. The
# Service name is the stable form; the loopback is what the tunnel topology has
# today, and it is precisely the volatile form #1253 is about.
ENGINE_SERVICE_HEALTH_URL = "http://engine-asr-1:18190/health"

TUNNEL_PG = ("127.0.0.1", 15440)
TUNNEL_S3 = "http://127.0.0.1:19100"

# The objects the `data-plane` topology renders: the credentials the coordination
# StatefulSet and its migration Job read, plus the readiness units that the read
# side is moved onto it first (#1280).
_DATA_PLANE_SECRETS = ("postgres-credentials", "migrate-credentials", "readiness-env")


def to_tunnel(dsn: str) -> str:
    """Re-point a DSN at the host's reverse tunnel, keeping role and database."""
    parts = urlsplit(dsn)
    host, port = TUNNEL_PG
    netloc = parts.netloc.replace(f"@{parts.hostname}", f"@{host}", 1)
    if parts.port:
        netloc = netloc.replace(f":{parts.port}", f":{port}", 1)
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


TRANSCRIPTION_RECIPE = "transcription-recipe.json"
SPEECH_RECIPE = "speech-recipe.json"
RECIPE_EXAMPLES = ROOT / "deploy/private"


def _unique_recipe_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    document = dict(pairs)
    if len(document) != len(pairs):
        raise ValueError("duplicate JSON key")
    return document


def _check_deployment_recipe(value: object, example: object, field: str) -> None:
    # The render host needs no backend dependencies. Use the reference recipe for
    # the structural preflight; the API loader verifies the canonical recipe digest
    # and allocation semantics on startup.
    if type(value) is not type(example):
        raise ValueError(f"wrong JSON type at {field}")
    if isinstance(value, dict) and isinstance(example, dict):
        if value.keys() != example.keys():
            raise ValueError(f"wrong JSON fields at {field}")
        for key, expected in example.items():
            _check_deployment_recipe(value[key], expected, f"{field}.{key}")
    elif isinstance(value, str):
        name = field.rsplit(".", 1)[-1]
        if "-compose-example" in value or (
            name.endswith(("_id", "_digest")) and name != "pool_id" and value == example
        ):
            raise ValueError(f"replace the example value at {field}")
        if not value.strip():
            raise ValueError(f"empty value at {field}")
    elif isinstance(value, list) and value != example:
        raise ValueError(f"wrong list value at {field}")


def require_private_speech_recipe(path: Path) -> None:
    if not path.is_file():
        raise SystemExit(f"FILE_TTS_ENABLED=true requires a private {path}")
    try:
        example = json.loads((RECIPE_EXAMPLES / "speech-recipe.example.json").read_text())
        recipe = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_recipe_keys)
        _check_deployment_recipe(recipe, example, "recipe")
        if recipe["protocol"] != example["protocol"]:
            raise ValueError("wrong recipe protocol")
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError) as error:
        raise SystemExit(f"Invalid private {path} ({type(error).__name__})") from None
    except ValueError as error:
        raise SystemExit(f"Invalid private {path}: {error}") from None


WORKBENCH_SPEECH_ORIGIN = "http://api:8000"
# The origins a browser sees the workbench UI on. One definition: the workbench's own
# CORS allowlist and the speech API's asset-ingress allowlist both read this, because the
# file-task upload is a same-origin call from the UI *through* the workbench proxy -- the
# browser's `Origin` is the workbench origin, not the API's (#1354).
WORKBENCH_ORIGINS = ("http://127.0.0.1:8081", "http://workbench.speechnexus.svc:8080")

_REALTIME_CLEANUP_SECRET = f"{realtime.WORKER}-env"
_REALTIME_PREFIX = "SPEECHNEXUS_REALTIME_"
_REALTIME_GATEWAY_ROUTES_FILE = "realtime-gateway-routes.json"
_PRIVATE_CONFIG_SECRET = "private-config"
_STAGED_RECIPES = Path("/run/speechnexus-private")
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


class RealtimeRelease(NamedTuple):
    api: dict[str, str]
    files: dict[str, Path]
    gateway_routes: Path | None
    cleanup_env: dict[str, str]
    cleanup: dict[str, Any]
    public_origin: str
    ingress: dict[str, Any] | None


def dns_name(value: str, key: str) -> str:
    if len(value) > 253 or not all(_DNS_LABEL.fullmatch(label) for label in value.split(".")):
        raise ValueError(f"{key} must be a lowercase DNS name")
    return value


def https_origin(env: dict[str, str], key: str, *, ingress: bool = False) -> str:
    source = env.get(key, "")
    try:
        url = urlsplit(source)
        port = url.port
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username is not None
            or url.password is not None
            or url.path
            or url.query
            or url.fragment
            or any(char.isspace() for char in source)
            or (ingress and (port is not None or url.netloc != url.hostname))
        ):
            raise ValueError
    except ValueError:
        raise ValueError(f"{key} must be an HTTPS origin without credentials or a path") from None
    return source


def proxy_ips(source: str) -> str:
    try:
        values = json.loads(source)
        if not isinstance(values, list) or not values:
            raise ValueError
        peers = []
        for value in values:
            if not isinstance(value, str) or "%" in value:
                raise ValueError
            address = ip_address(value)
            if address.is_unspecified or address.is_multicast:
                raise ValueError
            peers.append(str(address))
    except ValueError:
        raise ValueError(
            f"{_REALTIME_PREFIX}PUBLIC_TRUSTED_PROXY_IPS must list exact ingress peer IPs as JSON"
        ) from None
    return json.dumps(list(dict.fromkeys(peers)))


def private_realtime_file(name: str) -> Path:
    path = PRIVATE / name
    try:
        info = path.lstat()
    except OSError:
        raise ValueError(f"realtime configuration requires {name}") from None
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or not info.st_size:
        raise ValueError(
            f"{name} must be a nonempty private regular file with mode 0600 or stricter"
        )
    return path


def realtime_ingress(host: str, ingress_class: str, certificate: str) -> dict[str, Any]:
    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "Ingress",
        "metadata": {"name": "workbench-realtime", "namespace": NAMESPACE},
        "spec": {
            "ingressClassName": ingress_class,
            "tls": [{"hosts": [host], "secretName": certificate}],
            "rules": [
                {
                    "host": host,
                    "http": {
                        "paths": [
                            {
                                "path": "/v1/realtime",
                                "pathType": "Exact",
                                "backend": {
                                    "service": {
                                        "name": "realtime-gateway",
                                        "port": {"number": 8000},
                                    }
                                },
                            },
                            {
                                "path": "/",
                                "pathType": "Prefix",
                                "backend": {
                                    "service": {"name": "workbench", "port": {"number": 8080}}
                                },
                            },
                        ]
                    },
                }
            ],
        },
    }


def realtime_release(
    env: dict[str, str], versions: dict[str, str], lanes: tuple[str, ...]
) -> RealtimeRelease:
    identity = realtime.deployment_id(env.get(_REALTIME_PREFIX + "DEPLOYMENT_ID", ""))
    gateway_key = _REALTIME_PREFIX + "GATEWAY_BASE_URL"
    ingress_mode = env.get("REALTIME_PUBLIC_INGRESS_MODE", "kubernetes")
    if ingress_mode not in ("kubernetes", "external"):
        raise ValueError("REALTIME_PUBLIC_INGRESS_MODE must be kubernetes or external")
    use_ingress = ingress_mode == "kubernetes"
    public_origin = https_origin(env, "REALTIME_PUBLIC_ORIGIN", ingress=use_ingress)
    authority = urlsplit(public_origin)
    host = authority.hostname
    assert host is not None
    ingress = None
    if use_ingress:
        dns_name(host, "REALTIME_PUBLIC_ORIGIN host")
        ingress_class = dns_name(
            env.get("REALTIME_PUBLIC_INGRESS_CLASS", ""), "REALTIME_PUBLIC_INGRESS_CLASS"
        )
        cert = dns_name(env.get("REALTIME_PUBLIC_TLS_SECRET", ""), "REALTIME_PUBLIC_TLS_SECRET")
        ingress = realtime_ingress(host, ingress_class, cert)
    else:
        if ":" in host:
            host = ip_address(host).compressed
            expected_host = f"[{host}]"
        else:
            expected_host = dns_name(host, "REALTIME_PUBLIC_ORIGIN host")
        if authority.port not in (None, 443):
            expected_host += f":{authority.port}"
        if "%" in host or authority.port == 0 or public_origin != f"https://{expected_host}":
            raise ValueError("REALTIME_PUBLIC_ORIGIN must match the browser's HTTPS origin")
    proxy_key = _REALTIME_PREFIX + "PUBLIC_TRUSTED_PROXY_IPS"
    api = {
        _REALTIME_PREFIX + "DEPLOYMENT_ID": identity,
        proxy_key: proxy_ips(env.get(proxy_key, "")),
    }
    if realtime.ROUTES_KEY in env:
        raise ValueError(
            f"{realtime.ROUTES_KEY} must be supplied through "
            f"private/{_REALTIME_GATEWAY_ROUTES_FILE}"
        )
    gateway_routes = None
    if env.get(gateway_key):
        candidate = PRIVATE / _REALTIME_GATEWAY_ROUTES_FILE
        if candidate.exists() or candidate.is_symlink():
            raise ValueError(f"cannot combine {_REALTIME_GATEWAY_ROUTES_FILE} with {gateway_key}")
        api[gateway_key] = https_origin(env, gateway_key)
    else:
        gateway_routes = private_realtime_file(_REALTIME_GATEWAY_ROUTES_FILE)
    sdk_key = _REALTIME_PREFIX + "ASR_SDK_DEFAULTS"
    sdk_defaults = env.get(sdk_key, "").strip()
    if sdk_defaults:
        if "asr" not in lanes or "$(" in sdk_defaults:
            raise ValueError(f"{sdk_key} requires literal defaults and an enabled ASR lane")
        api[sdk_key] = sdk_defaults
    files = {}
    for lane in lanes:
        name = f"realtime-{lane}-recipe.json"
        files[name] = private_realtime_file(name)
        api[_REALTIME_PREFIX + lane.upper() + "_ENABLED"] = "true"
        api[_REALTIME_PREFIX + lane.upper() + "_RECIPE_FILE"] = str(_STAGED_RECIPES / name)
    for name, key in (
        ("realtime-duplex-recipe.json", _REALTIME_PREFIX + "DUPLEX_RECIPE_FILE"),
        (realtime.GATEWAY_CA_FILE, realtime.GATEWAY_CA_KEY),
    ):
        candidate = PRIVATE / name
        if candidate.exists() or candidate.is_symlink():
            if name == "realtime-duplex-recipe.json" and lanes != ("asr", "tts"):
                raise ValueError("realtime-duplex-recipe.json requires both realtime lanes")
            files[name] = private_realtime_file(name)
            api[key] = str(_STAGED_RECIPES / name)
    cleanup_env: dict[str, str] = {}
    for unit, role, key in (
        (api, "sn_realtime_session", _REALTIME_PREFIX + "SESSION_DATABASE_URL"),
        (cleanup_env, "sn_realtime_cleanup", realtime.DATABASE_KEY),
    ):
        password_key = (
            _REALTIME_PREFIX + role.removeprefix("sn_realtime_").upper() + "_ROLE_PASSWORD"
        )
        if not env.get(password_key):
            raise ValueError(f"{password_key} is required for realtime release")
        unit[key] = role_dsn(env, role, password_key)
    image = versions.get("PYTHON_IMAGE", "")
    if not re.fullmatch(r"[A-Za-z0-9._:/@-]+", image):
        raise ValueError("versions file must define a PYTHON_IMAGE reference for realtime cleanup")
    api["SPEECHNEXUS_ASSET_ALLOWED_HOSTS"] = json.dumps(["localhost", "127.0.0.1", "::1", host])
    return RealtimeRelease(
        api,
        files,
        gateway_routes,
        cleanup_env,
        realtime.cleanup_manifest(
            identity,
            _REALTIME_CLEANUP_SECRET,
            image,
            routes=gateway_routes is not None,
            gateway_ca_secret=(
                _PRIVATE_CONFIG_SECRET
                if gateway_routes is not None and realtime.GATEWAY_CA_FILE in files
                else None
            ),
        ),
        public_origin,
        ingress,
    )


def workbench_saved_asset_zone(env: dict[str, str]) -> dict[str, str]:
    """The workbench's server-side transcription zone: one origin plus one object zone.

    The workbench transcribes files itself (``SpeechFileClient`` + saved-artifact copy), so
    it needs the public speech origin its pods can reach *and* a private object zone to
    store the result. WorkbenchSettings refuses a partial zone at startup ("configure the
    whole saved-asset object zone or none of it"), and with none of the five it reports
    ``transcription: disabled`` -- which means "this deployment did not wire it", not "the
    product cannot do it" (#1354). Rendering all five from the same facts the speech API
    already uses keeps that distinction: the capability turns on because the deployment
    configured it, and stays a render fact rather than an operator edit.
    """
    return {
        "SPEECHNEXUS_WORKBENCH_SPEECH_BASE_URL": WORKBENCH_SPEECH_ORIGIN,
        "SPEECHNEXUS_WORKBENCH_OBJECT_ENDPOINT": "http://minio:9000",
        "SPEECHNEXUS_WORKBENCH_OBJECT_BUCKET": BUCKET,
        "SPEECHNEXUS_WORKBENCH_OBJECT_ACCESS_KEY": env["MINIO_ROOT_USER"],
        "SPEECHNEXUS_WORKBENCH_OBJECT_SECRET_KEY": env["MINIO_ROOT_PASSWORD"],
    }


def readiness_env(env: dict[str, str], topology: str) -> dict[str, str]:
    """The readiness units' values, which are the ones the topology switches.

    Two independent switches, because object storage and the coordination database are
    moved separately (#1280): ``loopback`` says object storage still answers on the
    host's loopback, ``database_loopback`` says the coordination DSN still goes through
    the reverse tunnel. They agree in ``tunnel`` and ``in-cluster`` and differ in
    ``data-plane``, which is that state's whole purpose. The engine hop is *not* one of
    these switches: it is the Service name in every topology.

    Pure on purpose: this is the one place that decides which endpoint the read
    side reads, so it is testable without a cluster (``tests/ci`` imports it).
    """
    loopback = topology in ("tunnel", "data-plane")
    database_loopback = topology == "tunnel"
    return {
        "SPEECHNEXUS_DATABASE_SCHEMA": "speech",
        "SPEECHNEXUS_DATABASE_URL": to_tunnel(env["SPEECHNEXUS_REGISTRATION_DATABASE_URL"])
        if database_loopback
        else env["SPEECHNEXUS_REGISTRATION_DATABASE_URL"],
        # The engine has one address in every topology: its Service name. The readiness
        # units are hostNetwork + ClusterFirstWithHostNet, so Service DNS resolves there;
        # the host-loopback form only existed because a port shim used to sit in front of
        # the engine, and that shim is gone.
        "SPEECHNEXUS_ENGINE_HEALTH_URL": ENGINE_SERVICE_HEALTH_URL,
        "SPEECHNEXUS_TRANSCRIPTION_RECIPE_FILE": (
            "/run/speechnexus-private/transcription-recipe.json"
        ),
        "SPEECHNEXUS_TRANSCRIPTION_INPUT_BUCKET": BUCKET,
        "SPEECHNEXUS_OBJECT_STORAGE_ENDPOINT": TUNNEL_S3 if loopback else "http://minio:9000",
        "SPEECHNEXUS_OBJECT_STORAGE_BUCKET": BUCKET,
        "SPEECHNEXUS_OBJECT_STORAGE_ACCESS_KEY": env["MINIO_ROOT_USER"],
        "SPEECHNEXUS_OBJECT_STORAGE_SECRET_KEY": env["MINIO_ROOT_PASSWORD"],
    }


def reconciler_env(
    *,
    mux_dsn: str,
    api: dict[str, str],
    dispatch: dict[str, str],
    readiness: dict[str, str],
    env: dict[str, str],
    topology: str,
) -> dict[str, str]:
    """Settings Secret for the 2-replica fenced ``speechnexus-reconciler`` daemon (WS-4 S2.4)."""
    cancel = job_cancellation_env(dispatch, topology)
    check = runtime_check_env(api, readiness, env)
    gateway_keys = tuple(key for key in cancel if "EXECUTION_GATEWAY" in key)
    values = {
        "SPEECHNEXUS_DATABASE_SCHEMA": "speech",
        "SPEECHNEXUS_RECONCILER_MUX_DATABASE_URL": mux_dsn,
        "SPEECHNEXUS_RECONCILER_REGISTRATION_DATABASE_URL": readiness["SPEECHNEXUS_DATABASE_URL"],
        "SPEECHNEXUS_RECONCILER_DISPATCH_DATABASE_URL": dispatch["SPEECHNEXUS_DATABASE_URL"],
        "SPEECHNEXUS_QUARANTINE_RELEASE_DATABASE_URL": api[
            "SPEECHNEXUS_QUARANTINE_RELEASE_DATABASE_URL"
        ],
        "SPEECHNEXUS_ENGINE_HEALTH_URL": check["SPEECHNEXUS_ENGINE_HEALTH_URL"],
        **{key: cancel[key] for key in gateway_keys},
    }
    if probe_dsn := env.get("SPEECHNEXUS_RECONCILER_TIME_PROBE_DATABASE_URL", "").strip():
        values["SPEECHNEXUS_RECONCILER_TIME_PROBE_DATABASE_URL"] = probe_dsn
    if cancel_probe := check.get("SPEECHNEXUS_READINESS_CANCELLATION_DSN", "").strip():
        values["SPEECHNEXUS_READINESS_CANCELLATION_DSN"] = cancel_probe
    return values


def runtime_check_env(
    api: dict[str, str], readiness: dict[str, str], env: dict[str, str]
) -> dict[str, str]:
    """The health checker's read-only identities, reusing the units that own them.

    Three identities, each taken from the unit that already holds it: the release
    identity reads the admission lease/attempt rows (the same one the reconciler
    sweeps with), the readiness identity reads ``engine_instances`` and the node's
    generation head, and the optional cancellation identity reads the ledger. Nothing
    is rendered as a fourth runtime role, and a missing optional DSN is left out so the
    check reports ``unavailable`` instead of inventing a credential.
    """
    values = {
        "SPEECHNEXUS_DATABASE_SCHEMA": "speech",
        "SPEECHNEXUS_QUARANTINE_RELEASE_DATABASE_URL": api[
            "SPEECHNEXUS_QUARANTINE_RELEASE_DATABASE_URL"
        ],
        "SPEECHNEXUS_DATABASE_URL": readiness["SPEECHNEXUS_DATABASE_URL"],
        # The engine hop is the one fact this unit judges from its own network
        # position, so it reads the same URL the readiness units already point at
        # (`readiness_env` owns the topology switch; this is not a second copy).
        "SPEECHNEXUS_ENGINE_HEALTH_URL": readiness["SPEECHNEXUS_ENGINE_HEALTH_URL"],
    }
    cancellation = env.get("SPEECHNEXUS_READINESS_CANCELLATION_DSN", "").strip()
    if cancellation:
        values["SPEECHNEXUS_READINESS_CANCELLATION_DSN"] = cancellation
    return values


def job_cancellation_env(dispatch: dict[str, str], topology: str) -> dict[str, str]:
    """#1293's cancellation pass reads exactly what the dispatcher already holds.

    ``cancellation_reconciliation_grants`` is declared for the dispatch role, and the
    pass asks the execution gateway for the stop fact, so it needs that same DSN and
    credential -- not a fourth runtime identity. Everything else here is a bound, and
    every key is spelled out because a scheduled Pod cannot fall back to the process
    defaults the API gets away with (``--once`` reads them once and exits).

    Pure on purpose: ``tests/ci`` imports it to prove the rendered Secret covers every
    setting the worker validates, so deleting a key here fails before a rollout.
    """
    return {
        "SPEECHNEXUS_DATABASE_URL": dispatch["SPEECHNEXUS_DATABASE_URL"],
        "SPEECHNEXUS_DATABASE_SCHEMA": dispatch["SPEECHNEXUS_DATABASE_SCHEMA"],
        # Derived from the same rule as every other credential-presenting unit, so the
        # origin keeps one definition point instead of being copied through dispatch.
        "SPEECHNEXUS_EXECUTION_GATEWAY_BASE_URL": gateway_origin(topology),
        "SPEECHNEXUS_EXECUTION_GATEWAY_ALLOW_PLAINTEXT_ORIGIN": gateway_origin(topology),
        "SPEECHNEXUS_EXECUTION_GATEWAY_COMPONENT_CREDENTIAL": dispatch[
            "SPEECHNEXUS_EXECUTION_GATEWAY_COMPONENT_CREDENTIAL"
        ],
        "SPEECHNEXUS_EXECUTION_GATEWAY_TIMEOUT_SECONDS": dispatch[
            "SPEECHNEXUS_EXECUTION_GATEWAY_TIMEOUT_SECONDS"
        ],
        "SPEECHNEXUS_JOB_CANCELLATION_RECONCILIATION_ENABLED": "true",
        "SPEECHNEXUS_JOB_CANCELLATION_RECONCILIATION_INTERVAL_SECONDS": "15",
        "SPEECHNEXUS_JOB_CANCELLATION_RECONCILIATION_BATCH_SIZE": "16",
        "SPEECHNEXUS_JOB_CANCELLATION_RECONCILIATION_MAX_ATTEMPTS": "8",
        "SPEECHNEXUS_JOB_CANCELLATION_RECONCILIATION_MIN_AGE_SECONDS": "5",
        "SPEECHNEXUS_JOB_CANCELLATION_RECONCILIATION_CONFIRM_TIMEOUT_SECONDS": "300",
        "SPEECHNEXUS_JOB_CANCELLATION_RECONCILIATION_LEASE_SECONDS": "30",
        "SPEECHNEXUS_JOB_CANCELLATION_RECONCILIATION_TRANSACTION_TIMEOUT_SECONDS": "3",
    }


def apply_rendered(name: str, wire: str, *, show_error: bool = True) -> None:
    result = subprocess.run(
        ["kubectl", "-n", NAMESPACE, "apply", "-f", "-"],
        input=wire,
        text=True,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        if show_error:
            sys.stderr.write(result.stderr)
        raise SystemExit(f"apply {name} failed")


def emit(name: str, create: list[str], output: Path | None, *, show_error: bool = True) -> None:
    """Render one object client-side, then apply it or write it to ``output``.

    ``--output-dir`` exists for the one case this repository cannot solve with a
    local ``kubectl``: the compute cluster's kubeconfig is root-only on the host
    that owns it, so the objects are rendered here and applied over the same ssh
    channel every other compute-cluster command uses. Rendering stays client-side
    in both modes, so the file written is exactly the object that would have been
    applied.
    """
    rendered = subprocess.run(
        ["kubectl", *create, "--dry-run=client", "-o", "yaml"],
        text=True,
        capture_output=True,
        check=False,
    )
    if rendered.returncode != 0:
        if show_error:
            sys.stderr.write(rendered.stderr)
        raise SystemExit(f"render {name} failed")
    if output is None:
        apply_rendered(name, rendered.stdout, show_error=show_error)
        return
    file_tts.write_private(output / f"{name}.yaml", rendered.stdout)


def apply_secret(
    name: str,
    values: dict[str, str],
    staging: Path,
    output: Path | None,
    *,
    gateway_routes: Path | None = None,
) -> None:
    if gateway_routes is None:
        source = staging / f"{name}.env"
        write_env_file(source, values)
        create = ["-n", NAMESPACE, "create", "secret", "generic", name, f"--from-env-file={source}"]
        emit(name, create, output)
        return

    # kubectl requires a single source kind for both the env values and the JSON file.
    files = {realtime.ROUTES_KEY: gateway_routes}
    for key, value in values.items():
        source = staging / f"{name}.{key}"
        file_tts.write_private(source, value)
        files[key] = source
    # A kubectl apply failure can echo the submitted patch and its Secret data.
    apply_file_secret(name, files, output, show_error=False)


def apply_file_secret(
    name: str, files: dict[str, Path], output: Path | None, *, show_error: bool = True
) -> None:
    create = ["-n", NAMESPACE, "create", "secret", "generic", name]
    create += [f"--from-file={key}={path}" for key, path in files.items()]
    emit(name, create, output, show_error=show_error)


def emit_manifest(manifest: dict[str, Any], output: Path | None) -> None:
    wire = json.dumps(manifest, indent=2) + "\n"
    name = manifest["metadata"]["name"]
    if output is None:
        apply_rendered(name, wire)
    else:
        file_tts.write_private(output / f"{name}.yaml", wire)


def write_env_file(path: Path, values: dict[str, str]) -> None:
    path.write_text("".join(f"{key}={value}\n" for key, value in values.items()))
    path.chmod(0o600)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--topology",
        choices=("in-cluster", "tunnel", "data-plane"),
        default="in-cluster",
        help="in-cluster: database, object storage and engine by cluster name; "
        "tunnel: only the readiness units, against the existing tunnels; "
        "data-plane: the coordination database by cluster name while object "
        "storage and the engine still answer on the host loopback",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="write the rendered objects here instead of applying them; use it to "
        "apply to a cluster whose kubeconfig is not reachable from this host",
    )
    args = parser.parse_args(argv)
    topology = args.topology
    output = args.output_dir
    if not ENV_FILE.exists():
        raise SystemExit(f"missing {ENV_FILE}; run deploy/cluster/init-env.py first")
    env = file_tts.parse_env(ENV_FILE.read_text(encoding="utf-8"))
    try:
        versions = file_tts.read_versions(VERSIONS) if topology == "in-cluster" else {}
        tts = file_tts.enabled(versions)
        lanes = realtime.enabled_lanes(versions)
        release = realtime_release(env, versions, lanes) if lanes else None
        if release is not None and release.ingress is None and output is not None:
            old_ingress = output / "workbench-realtime.yaml"
            if old_ingress.exists() or old_ingress.is_symlink():
                raise ValueError(
                    "workbench-realtime.yaml already exists; use a fresh output directory"
                )
    except ValueError as error:
        raise SystemExit(str(error)) from None
    recipes = {TRANSCRIPTION_RECIPE: PRIVATE / TRANSCRIPTION_RECIPE}
    lane_catalog = PRIVATE / "gateway-lane-catalog.json"
    if topology == "in-cluster" and (lane_catalog.exists() or lane_catalog.is_symlink()):
        try:
            recipes["gateway-lane-catalog.json"] = private_realtime_file(
                "gateway-lane-catalog.json"
            )
        except ValueError as error:
            raise SystemExit(str(error)) from None
    browser_origins: tuple[str, ...] = WORKBENCH_ORIGINS
    if release is not None:
        recipes.update(release.files)
        browser_origins = (*browser_origins, release.public_origin)
    if tts:
        speech_recipe = PRIVATE / SPEECH_RECIPE
        require_private_speech_recipe(speech_recipe)
        recipes[SPEECH_RECIPE] = speech_recipe
    job_kinds = "asr,tts" if tts else "asr"

    PRIVATE.mkdir(parents=True, exist_ok=True)
    transcription_recipe = recipes[TRANSCRIPTION_RECIPE]
    if not transcription_recipe.exists():
        example = RECIPE_EXAMPLES / "transcription-recipe.example.json"
        transcription_recipe.write_text(example.read_text())
        transcription_recipe.chmod(0o600)

    if output is None:
        # Only the applying mode can answer this question: the rendering mode does
        # not have (and must not assume) a kubectl context for the target cluster.
        namespace = subprocess.run(
            ["kubectl", "get", "namespace", NAMESPACE], capture_output=True, text=True
        )
        if namespace.returncode != 0:
            raise SystemExit("namespace speechnexus is missing; apply namespace.yaml first")
    else:
        output.mkdir(parents=True, exist_ok=True)

    tmp = Path(tempfile.mkdtemp(prefix="render-", dir=RUNTIME))
    try:
        postgres = {
            "POSTGRES_USER": env["POSTGRES_USER"],
            "POSTGRES_PASSWORD": env["POSTGRES_PASSWORD"],
            "POSTGRES_DB": env["POSTGRES_DB"],
        }
        minio = {
            "MINIO_ROOT_USER": env["MINIO_ROOT_USER"],
            "MINIO_ROOT_PASSWORD": env["MINIO_ROOT_PASSWORD"],
        }
        migrate = {
            "SPEECHNEXUS_MIGRATION_DATABASE_URL": env["SPEECHNEXUS_MIGRATION_DATABASE_URL"],
        }
        token_file = RUNTIME / "asset-inspection.token"
        if token_file.exists():
            inspection_token = token_file.read_text().strip()
        else:
            import secrets

            inspection_token = secrets.token_urlsafe(32)
            token_file.write_text(inspection_token + "\n")
            token_file.chmod(0o600)

        api = {
            "SPEECHNEXUS_ENVIRONMENT": "development",
            "SPEECHNEXUS_PROCESS_ROLE": "api",
            "SPEECHNEXUS_NODE_ID": "node-app-1",
            "SPEECHNEXUS_INSTANCE_ID": "api-1",
            "SPEECHNEXUS_HOST": "0.0.0.0",
            "SPEECHNEXUS_PORT": "8000",
            "SPEECHNEXUS_DATABASE_URL": env["SPEECHNEXUS_API_DATABASE_URL"],
            "SPEECHNEXUS_OBJECT_STORAGE_ENDPOINT": "http://minio:9000",
            "SPEECHNEXUS_OBJECT_STORAGE_HEALTHCHECK_URL": "http://minio:9000/minio/health/live",
            "SPEECHNEXUS_OBJECT_STORAGE_BUCKET": BUCKET,
            "SPEECHNEXUS_OBJECT_STORAGE_ACCESS_KEY": env["MINIO_ROOT_USER"],
            "SPEECHNEXUS_OBJECT_STORAGE_SECRET_KEY": env["MINIO_ROOT_PASSWORD"],
            "SPEECHNEXUS_TRANSCRIPTION_RECIPE_FILE": (
                "/run/speechnexus-private/transcription-recipe.json"
            ),
            "SPEECHNEXUS_TRANSCRIPTION_INPUT_BUCKET": BUCKET,
            "SPEECHNEXUS_TRANSCRIPTION_POLL_SECONDS": "0.25",
            "SPEECHNEXUS_TRANSCRIPTION_MAX_AUDIO_MS": "120000",
            "SPEECHNEXUS_TRANSCRIPTION_MAX_UPLOAD_BYTES": "26214400",
            "SPEECHNEXUS_TRANSCRIPTION_TIMEOUT_SECONDS": "120",
            "SPEECHNEXUS_TRANSCRIPTION_MAX_COMMAND_BYTES": "65536",
            "SPEECHNEXUS_TRANSCRIPTION_STORAGE_TIMEOUT_SECONDS": "3",
            "SPEECHNEXUS_SPEECH_ENABLED": "true" if tts else "false",
            "SPEECHNEXUS_JOB_DISPATCH_KINDS": job_kinds,
            "SPEECHNEXUS_EXECUTION_GATEWAY_BASE_URL": gateway_origin(topology),
            "SPEECHNEXUS_EXECUTION_GATEWAY_ALLOW_PLAINTEXT_ORIGIN": gateway_origin(topology),
            "SPEECHNEXUS_EXECUTION_GATEWAY_COMPONENT_CREDENTIAL": env[
                "SPEECHNEXUS_EXECUTION_GATEWAY_COMPONENT_CREDENTIAL"
            ],
            "SPEECHNEXUS_EXECUTION_GATEWAY_TIMEOUT_SECONDS": "10",
            "SPEECHNEXUS_JOB_WRITER_DATABASE_URL": env["SPEECHNEXUS_JOB_WRITER_DATABASE_URL"],
            "SPEECHNEXUS_ARTIFACT_READER_DATABASE_URL": role_dsn(
                env, "sn_artifact_reader", "SPEECHNEXUS_ARTIFACT_READER_ROLE_PASSWORD"
            ),
            "SPEECHNEXUS_JOB_ADMISSION_DATABASE_URL": role_dsn(
                env, "sn_job_admission", "SPEECHNEXUS_JOB_ADMISSION_ROLE_PASSWORD"
            ),
            "SPEECHNEXUS_ASSET_INSPECTOR": "audio",
            "SPEECHNEXUS_ASSET_INSPECTION_URL": "http://asset-inspector:8080",
            "SPEECHNEXUS_ASSET_INSPECTION_TOKEN": inspection_token,
            "SPEECHNEXUS_ASSET_DEFAULT_TTL_SECONDS": "604800",
            "SPEECHNEXUS_ASSET_ALLOWED_ORIGINS": json.dumps(
                ["http://127.0.0.1:8000", "http://localhost:8000", *browser_origins]
            ),
            "SPEECHNEXUS_ASSET_ALLOWED_HOSTS": '["localhost","127.0.0.1","::1"]',
            # Binding administration needs its own least-privilege identities; the
            # defaults-writer mode stays unconfigured on purpose (see
            # docs/operations/compose-minimal.md §"不创建的账号").
            "SPEECHNEXUS_BINDING_WRITER_DATABASE_URL": role_dsn(
                env, "sn_binding_writer", "SPEECHNEXUS_BINDING_WRITER_ROLE_PASSWORD"
            ),
            "SPEECHNEXUS_BINDING_ADMIN_READER_DATABASE_URL": role_dsn(
                env, "sn_binding_admin_reader", "SPEECHNEXUS_BINDING_ADMIN_READER_ROLE_PASSWORD"
            ),
            "SPEECHNEXUS_BINDING_LIFECYCLE_DATABASE_URL": role_dsn(
                env, "sn_binding_lifecycle", "SPEECHNEXUS_BINDING_LIFECYCLE_ROLE_PASSWORD"
            ),
            "SPEECHNEXUS_BINDING_LIST_READER_DATABASE_URL": role_dsn(
                env, "sn_binding_list_reader", "SPEECHNEXUS_BINDING_LIST_READER_ROLE_PASSWORD"
            ),
            # Readers and writers the reference API declares for its fuller
            # surface (catalog, audit, pools, quarantine release, settlement,
            # workspace ownership). The roles exist in the cluster role set, so
            # the port carries the same variable names instead of leaving the
            # features silently unavailable.
            "SPEECHNEXUS_AUDIT_READER_DATABASE_URL": role_dsn(
                env, "sn_audit_reader", "SPEECHNEXUS_AUDIT_READER_ROLE_PASSWORD"
            ),
            "SPEECHNEXUS_MODEL_CATALOG_READER_DATABASE_URL": role_dsn(
                env, "sn_catalog_reader", "SPEECHNEXUS_CATALOG_READER_ROLE_PASSWORD"
            ),
            "SPEECHNEXUS_MODEL_INSTANCE_READER_DATABASE_URL": role_dsn(
                env, "sn_model_instance_reader", "SPEECHNEXUS_MODEL_INSTANCE_READER_ROLE_PASSWORD"
            ),
            "SPEECHNEXUS_RESOURCE_POOL_READER_DATABASE_URL": role_dsn(
                env, "sn_resource_pool_reader", "SPEECHNEXUS_RESOURCE_POOL_READER_ROLE_PASSWORD"
            ),
            "SPEECHNEXUS_QUARANTINE_RELEASE_DATABASE_URL": role_dsn(
                env, "sn_quarantine_release", "SPEECHNEXUS_QUARANTINE_RELEASE_ROLE_PASSWORD"
            ),
            "SPEECHNEXUS_SPEECH_SETTLEMENT_DATABASE_URL": role_dsn(
                env, "sn_speech_settlement", "SPEECHNEXUS_SPEECH_SETTLEMENT_ROLE_PASSWORD"
            ),
            "SPEECHNEXUS_WORKSPACE_WRITER_DATABASE_URL": role_dsn(
                env, "sn_workspace_writer", "SPEECHNEXUS_WORKSPACE_WRITER_ROLE_PASSWORD"
            ),
        }
        for key in (
            "SPEECHNEXUS_TRANSCRIPTION_GATEWAY_BASE_URL",
            "SPEECHNEXUS_TRANSCRIPTION_GATEWAY_ALLOW_PLAINTEXT_ORIGIN",
            "SPEECHNEXUS_SPEECH_SHARED_TTS_SLOT_ENABLED",
        ):
            if value := env.get(key):
                api[key] = value
        if api_mux_dsn := env.get("SPEECHNEXUS_API_MUX_DATABASE_URL", "").strip():
            api["SPEECHNEXUS_API_MUX_DATABASE_URL"] = api_mux_dsn
        elif env.get("SPEECHNEXUS_API_MUX_ROLE_PASSWORD", "").strip():
            api["SPEECHNEXUS_API_MUX_DATABASE_URL"] = role_dsn(
                env, "sn_api_mux", "SPEECHNEXUS_API_MUX_ROLE_PASSWORD"
            )
        for pool_knob in (
            "SPEECHNEXUS_DB_POOL_MODE",
            "SPEECHNEXUS_READ_MUX_POOL_MAX_SIZE",
            "SPEECHNEXUS_WRITE_MUX_POOL_MAX_SIZE",
            "SPEECHNEXUS_TIME_PROBE_POOL_MAX_SIZE",
            "SPEECHNEXUS_TIME_PROBE_DATABASE_URL",
        ):
            if knob_val := env.get(pool_knob, "").strip():
                api[pool_knob] = knob_val
        if "gateway-lane-catalog.json" in recipes:
            api["SPEECHNEXUS_GATEWAY_LANE_CATALOG_FILE"] = (
                "/run/speechnexus-private/gateway-lane-catalog.json"
            )
        if release is not None:
            api.update(release.api)
        if tts:
            api["SPEECHNEXUS_SPEECH_RECIPE_FILE"] = f"/run/speechnexus-private/{SPEECH_RECIPE}"
            api["SPEECHNEXUS_SPEECH_DEFAULT_LANGUAGE"] = "en"

        inspector_token = {"SPEECHNEXUS_ASSET_INSPECTION_TOKEN": inspection_token}
        dispatch = {
            "SPEECHNEXUS_PROCESS_ROLE": "job-worker",
            "SPEECHNEXUS_NODE_ID": "node-app-1",
            "SPEECHNEXUS_INSTANCE_ID": "dispatch-1",
            "SPEECHNEXUS_DATABASE_URL": env["SPEECHNEXUS_JOB_DISPATCH_DATABASE_URL"],
            "SPEECHNEXUS_DATABASE_SCHEMA": "speech",
            "SPEECHNEXUS_EXECUTION_GATEWAY_BASE_URL": gateway_origin(topology),
            "SPEECHNEXUS_EXECUTION_GATEWAY_ALLOW_PLAINTEXT_ORIGIN": gateway_origin(topology),
            "SPEECHNEXUS_EXECUTION_GATEWAY_COMPONENT_CREDENTIAL": env[
                "SPEECHNEXUS_EXECUTION_GATEWAY_COMPONENT_CREDENTIAL"
            ],
            "SPEECHNEXUS_EXECUTION_GATEWAY_TIMEOUT_SECONDS": "10",
            "SPEECHNEXUS_JOB_DISPATCH_KINDS": job_kinds,
            "SPEECHNEXUS_JOB_DISPATCH_BATCH_SIZE": "8",
            "SPEECHNEXUS_JOB_DISPATCH_LEASE_MS": "30000",
            "SPEECHNEXUS_JOB_DISPATCH_POLL_SECONDS": "1",
            "SPEECHNEXUS_JOB_DISPATCH_JOB_TIMEOUT_SECONDS": "600",
            "SPEECHNEXUS_JOB_DISPATCH_MAX_ATTEMPTS": "5",
            # 排队上限就是这一次取值:派发器每轮结束等 `interval_seconds`
            # (`job_dispatch_worker.py:72`),所以空闲 Job 的 `queued → running`
            # 上界 ≈ 这个值 + 一轮认领/提交(实测 0.1-1.2 s)。取 1 s 而不是 5 s:
            # 5 s 时实测 p95 5.38 s / max 5.57 s,已经越过「5 s 内开始执行」的验收
            # 判据(`docs/validation/2026-11-29-admission-claim-budget.md` §2);
            # 1 s 时上界约 1.2 s,留四倍余量。代价只是一整圈扫描的频次:单轮占用
            # 0.24-0.29 s,本轮次 12 → 60 次/分,仍在个位数 CPU 百分比。
            # 调回 5 s 会让排队上限重新变成 5.5 s,不要为了少扫几圈这么做。
            "SPEECHNEXUS_JOB_DISPATCH_INTERVAL_SECONDS": "1",
            "SPEECHNEXUS_JOB_DISPATCH_STORAGE_TIMEOUT_SECONDS": "3",
            "SPEECHNEXUS_ARTIFACT_RETENTION_SECONDS": "2592000",
            "SPEECHNEXUS_OBJECT_STORAGE_ENDPOINT": "http://minio:9000",
            "SPEECHNEXUS_OBJECT_STORAGE_BUCKET": BUCKET,
            "SPEECHNEXUS_EXECUTION_RESULT_BUCKET": BUCKET,
            "SPEECHNEXUS_OBJECT_STORAGE_ACCESS_KEY": env["MINIO_ROOT_USER"],
            "SPEECHNEXUS_OBJECT_STORAGE_SECRET_KEY": env["MINIO_ROOT_PASSWORD"],
        }
        registration = {
            "SPEECHNEXUS_REGISTRATION_DATABASE_URL": env["SPEECHNEXUS_REGISTRATION_DATABASE_URL"],
        }
        # Background units from the reference assembly. Variable names are the
        # reference names; where the two-host link goes through the bridge the
        # timeout budget is raised, because the tunnel adds a round trip that the
        # in-process defaults (3 s) do not survive.
        artifact_retention = {
            "SPEECHNEXUS_PROCESS_ROLE": "scheduler",
            "SPEECHNEXUS_NODE_ID": "node-app-1",
            "SPEECHNEXUS_INSTANCE_ID": "retention-1",
            "SPEECHNEXUS_DATABASE_SCHEMA": "speech",
            "SPEECHNEXUS_DATABASE_URL": env["SPEECHNEXUS_ARTIFACT_RETENTION_DATABASE_URL"],
            "SPEECHNEXUS_ARTIFACT_RETENTION_INTERVAL_SECONDS": "60",
            "SPEECHNEXUS_ARTIFACT_RETENTION_BATCH_SIZE": "10",
            "SPEECHNEXUS_OBJECT_STORAGE_ENDPOINT": "http://minio:9000",
            "SPEECHNEXUS_OBJECT_STORAGE_HEALTHCHECK_URL": "http://minio:9000/minio/health/live",
            "SPEECHNEXUS_OBJECT_STORAGE_BUCKET": BUCKET,
            "SPEECHNEXUS_OBJECT_STORAGE_ACCESS_KEY": env["MINIO_ROOT_USER"],
            "SPEECHNEXUS_OBJECT_STORAGE_SECRET_KEY": env["MINIO_ROOT_PASSWORD"],
        }
        admission_watch = {
            "SPEECHNEXUS_PROCESS_ROLE": "scheduler",
            "SPEECHNEXUS_DATABASE_SCHEMA": "speech",
            "SPEECHNEXUS_JOB_ADMISSION_DATABASE_URL": role_dsn(
                env, "sn_job_admission", "SPEECHNEXUS_JOB_ADMISSION_ROLE_PASSWORD"
            ),
            "SPEECHNEXUS_ADMISSION_WATCH_ENABLED": "true",
            "SPEECHNEXUS_ADMISSION_WATCH_INTERVAL_SECONDS": "60",
            "SPEECHNEXUS_ADMISSION_WATCH_ALERT_AFTER": "3",
            "SPEECHNEXUS_ADMISSION_WATCH_WORKSPACES": "workspace-default",
            "SPEECHNEXUS_ADMISSION_WATCH_TRANSACTION_TIMEOUT_SECONDS": "10",
        }
        # #1248's coordinator-side sweep runs under the operator release identity,
        # so its Secret carries exactly that DSN and the schema and nothing else:
        # a scheduled Pod does not get to read the API's tokens through `api-env`.
        # The values are taken from `api` instead of re-deriving the DSN, so the
        # role/password pair exists once.
        lease_reconciler = {
            "SPEECHNEXUS_QUARANTINE_RELEASE_DATABASE_URL": api[
                "SPEECHNEXUS_QUARANTINE_RELEASE_DATABASE_URL"
            ],
            # The schema is not one of `api`'s keys: the API learns it from its
            # own default, while a scheduled sweep needs it spelled out. Same
            # literal as every other rendered unit above.
            "SPEECHNEXUS_DATABASE_SCHEMA": "speech",
        }
        job_cancellation = job_cancellation_env(dispatch, topology)
        # The readiness units are the only ones rendered for every topology. Which
        # endpoint each of them reads is decided in `readiness_env` above.
        readiness = readiness_env(env, topology)
        runtime_check = runtime_check_env(api, readiness, env)

        # Workbench control plane. The migrate identity comes from the migration
        # credential set; the serving and cleanup identities are the two roles the
        # workbench namespace grants target after the migration bootstraps it.
        workbench_migrate = {
            "SPEECHNEXUS_MIGRATION_DATABASE_URL": env["SPEECHNEXUS_MIGRATION_DATABASE_URL"],
            "SPEECHNEXUS_WORKBENCH_DATABASE_SCHEMA": env.get(
                "SPEECHNEXUS_WORKBENCH_DATABASE_SCHEMA", "workbench"
            ),
            "SPEECHNEXUS_WORKBENCH_DATABASE_URL": env["SPEECHNEXUS_WORKBENCH_DATABASE_URL"],
            "SPEECHNEXUS_WORKBENCH_CLEANUP_DATABASE_URL": env[
                "SPEECHNEXUS_WORKBENCH_CLEANUP_DATABASE_URL"
            ],
        }
        workbench_api = {
            "SPEECHNEXUS_WORKBENCH_DATABASE_SCHEMA": workbench_migrate[
                "SPEECHNEXUS_WORKBENCH_DATABASE_SCHEMA"
            ],
            "SPEECHNEXUS_WORKBENCH_DATABASE_URL": env["SPEECHNEXUS_WORKBENCH_DATABASE_URL"],
            "SPEECHNEXUS_WORKBENCH_CLEANUP_DATABASE_URL": env[
                "SPEECHNEXUS_WORKBENCH_CLEANUP_DATABASE_URL"
            ],
            "SPEECHNEXUS_WORKBENCH_WORKSPACE_ID": env.get(
                "SPEECHNEXUS_WORKBENCH_WORKSPACE_ID", "workspace-default"
            ),
            "SPEECHNEXUS_WORKBENCH_DEPLOYMENT_ID": env.get(
                "SPEECHNEXUS_WORKBENCH_DEPLOYMENT_ID", "deployment-minimal-cluster"
            ),
            "SPEECHNEXUS_WORKBENCH_CURSOR_KEY": env["SPEECHNEXUS_WORKBENCH_CURSOR_KEY"],
            "SPEECHNEXUS_WORKBENCH_ALLOWED_ORIGINS": json.dumps(list(browser_origins)),
            **workbench_saved_asset_zone(env),
        }

        sources = {
            "postgres-credentials": postgres,
            "minio-credentials": minio,
            "migrate-credentials": migrate,
            "api-env": api,
            "registration-credentials": registration,
            "asset-inspector-token": inspector_token,
            "dispatch-env": dispatch,
            "artifact-retention-env": artifact_retention,
            "admission-watch-env": admission_watch,
            "lease-reconciler-env": lease_reconciler,
            "job-cancellation-env": job_cancellation,
            "readiness-env": readiness,
            "runtime-check-env": runtime_check,
            "workbench-migrate-env": workbench_migrate,
            "workbench-api-env": workbench_api,
        }
        if role_admin_dsn := env.get("SPEECHNEXUS_ROLE_ADMIN_DATABASE_URL", "").strip():
            sources["role-admin-credentials"] = {
                "SPEECHNEXUS_ROLE_ADMIN_DATABASE_URL": role_admin_dsn,
            }
        elif env.get("SPEECHNEXUS_ROLE_ADMIN_ROLE_PASSWORD", "").strip():
            sources["role-admin-credentials"] = {
                "SPEECHNEXUS_ROLE_ADMIN_DATABASE_URL": role_dsn(
                    env, "sn_role_admin", "SPEECHNEXUS_ROLE_ADMIN_ROLE_PASSWORD"
                ),
            }
        reconciler_mux_dsn = env.get("SPEECHNEXUS_RECONCILER_MUX_DATABASE_URL", "").strip()
        if (
            not reconciler_mux_dsn
            and env.get("SPEECHNEXUS_RECONCILER_MUX_ROLE_PASSWORD", "").strip()
        ):
            reconciler_mux_dsn = role_dsn(
                env, "sn_reconciler_mux", "SPEECHNEXUS_RECONCILER_MUX_ROLE_PASSWORD"
            )
        if reconciler_mux_dsn:
            sources["reconciler-env"] = reconciler_env(
                mux_dsn=reconciler_mux_dsn,
                api=api,
                dispatch=dispatch,
                readiness=readiness,
                env=env,
                topology=topology,
            )
        if release is not None:
            sources[_REALTIME_CLEANUP_SECRET] = release.cleanup_env
            realtime_gateway_env: dict[str, str] = {
                "SPEECHNEXUS_ENVIRONMENT": "development",
                "SPEECHNEXUS_PROCESS_ROLE": "realtime-gateway",
                "SPEECHNEXUS_NODE_ID": "node-app-1",
                "SPEECHNEXUS_INSTANCE_ID": "realtime-gateway-1",
                "SPEECHNEXUS_HOST": "0.0.0.0",
                "SPEECHNEXUS_PORT": "8000",
                "SPEECHNEXUS_DATABASE_SCHEMA": "speech",
                "SPEECHNEXUS_ASSET_ALLOWED_ORIGINS": api["SPEECHNEXUS_ASSET_ALLOWED_ORIGINS"],
                **release.api,
            }
            if release.gateway_routes is None:
                realtime_gateway_env["SPEECHNEXUS_EXECUTION_GATEWAY_COMPONENT_CREDENTIAL"] = env[
                    "SPEECHNEXUS_EXECUTION_GATEWAY_COMPONENT_CREDENTIAL"
                ]
            if "SPEECHNEXUS_GATEWAY_LANE_CATALOG_FILE" in api:
                realtime_gateway_env["SPEECHNEXUS_GATEWAY_LANE_CATALOG_FILE"] = api[
                    "SPEECHNEXUS_GATEWAY_LANE_CATALOG_FILE"
                ]
            if shared_slot := api.get("SPEECHNEXUS_SPEECH_SHARED_TTS_SLOT_ENABLED"):
                realtime_gateway_env["SPEECHNEXUS_SPEECH_SHARED_TTS_SLOT_ENABLED"] = shared_slot
            if rt_mux_dsn := env.get("SPEECHNEXUS_REALTIME_MUX_DATABASE_URL", "").strip():
                realtime_gateway_env["SPEECHNEXUS_REALTIME_MUX_DATABASE_URL"] = rt_mux_dsn
            elif env.get("SPEECHNEXUS_REALTIME_MUX_ROLE_PASSWORD", "").strip():
                realtime_gateway_env["SPEECHNEXUS_REALTIME_MUX_DATABASE_URL"] = role_dsn(
                    env, "sn_realtime_mux", "SPEECHNEXUS_REALTIME_MUX_ROLE_PASSWORD"
                )
            sources["realtime-gateway-env"] = realtime_gateway_env
        if topology == "tunnel":
            # Deliberately only the readiness units: everything else would name
            # services that this assembly does not have, and rendering them here
            # would make an empty coordination domain look assembled.
            sources = {"readiness-env": readiness}
        elif topology == "data-plane":
            # The three objects the database move itself needs: the two
            # credential Sets its StatefulSet and migration Job read, and the
            # readiness units that are moved onto it first. The application
            # plane's Secrets stay out -- their writers are still on the old
            # database, and rendering them here would assemble a second one.
            sources = {name: sources[name] for name in _DATA_PLANE_SECRETS}
        for name, values in sources.items():
            gateway_routes = (
                release.gateway_routes
                if release is not None
                and name in ("api-env", "realtime-gateway-env", _REALTIME_CLEANUP_SECRET)
                else None
            )
            apply_secret(name, values, tmp, output, gateway_routes=gateway_routes)

        apply_file_secret(_PRIVATE_CONFIG_SECRET, recipes, output)
        if topology in ("tunnel", "data-plane"):
            printable = sorted(sources)
            where = str(output) if output is not None else NAMESPACE
            print(f"[{topology}] rendered secrets {printable} + private-config -> {where}")
            return 0

        emit(
            "minio-init-script",
            [
                "-n",
                NAMESPACE,
                "create",
                "configmap",
                "minio-init-script",
                f"--from-file=init-object-storage.py={ROOT / 'deploy/init-object-storage.py'}",
            ],
            output,
        )

        # The scheduled endpoint-generation check runs the same script the operator
        # does, from the same file: the ConfigMap is the only place it is copied to,
        # so a fix to the checker cannot leave the alarm reading a stale copy (#1280).
        emit(
            "endpoint-generation-check-script",
            [
                "-n",
                NAMESPACE,
                "create",
                "configmap",
                "endpoint-generation-check-script",
                f"--from-file=render-endpoint.py={ROOT / 'deploy/cluster/render-endpoint.py'}",
            ],
            output,
        )

        emit(
            "workbench-startup-gate",
            [
                "-n",
                NAMESPACE,
                "create",
                "configmap",
                "workbench-startup-gate",
                f"--from-file=workbench-startup-gate.py="
                f"{ROOT / 'deploy/workbench-startup-gate.py'}",
            ],
            output,
        )

        emit(
            "workbench-nginx-template",
            [
                "-n",
                NAMESPACE,
                "create",
                "configmap",
                "workbench-nginx-template",
                "--from-file=default.conf.template="
                f"{CLUSTER / 'app-plane/workbench-nginx.conf.template'}",
            ],
            output,
        )
        if release is not None:
            emit_manifest(release.cleanup, output)
            if release.ingress is not None:
                emit_manifest(release.ingress, output)
                print(f"[{topology}] rendered realtime-session-cleanup and workbench-realtime")
            else:
                print(f"[{topology}] rendered realtime-session-cleanup for an external TLS proxy")

        where = str(output) if output is not None else NAMESPACE
        print(
            f"[{topology}] rendered secrets {sorted(sources)} + private-config, "
            "configmaps minio-init-script, workbench-startup-gate, workbench-nginx-template, "
            "endpoint-generation-check-script "
            f"-> {where}"
        )
        return 0
    finally:
        for leftover in tmp.iterdir():
            leftover.unlink()
        tmp.rmdir()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

"""Guard the reference deployment's bounded lease sweep against drift.

#1248 is a wiring-shaped defect, not a schema one: a Job that reaches a terminal
state before any dispatcher claims it keeps its admission lease ``reserved``, and
nothing in the product returns that capacity, so the next Job of that instance class
is refused with ``capacity_exhausted``. The fix is a scheduled coordinator pass; the
schedule is the part that can silently disappear (a deleted CronJob looks exactly
like a deployment where nothing has leaked yet).

This module parses text only, like the other ``tests/ci`` guards. It runs under the
system interpreter and never imports the backend, renders manifests, connects to
PostgreSQL or starts a container. Mutations that must turn it red:

- dropping the console script from ``backend/pyproject.toml``;
- deleting the ``lease-reconciler`` CronJob from the reference manifests, its
  ``schedule``/``concurrencyPolicy``, its ``--limit`` bound, or pointing it at a
  Secret name the renderer does not produce;
- widening that Secret's envelope: it must carry the release DSN and the schema and
  nothing else (a scheduled Pod must not read ``api-env``);
- dropping the sweep from ``deploy/compose.yaml``, or forwarding its DSN with a
  ``:?`` guard that breaks the base render;
- removing the service's image classification from ``deploy/release-assets.py``, so
  the published release Compose stops rendering;
- renaming the DSN variable on either end: the CLI's constant and the rendered
  Secret key are compared with each other, not with a copy written here.

The behaviour behind this wiring -- which leases are eligible, what the release does
to the four projections, idempotency and the two-engine parity -- is
``tests/integration/test_lease_reconciliation.py`` (PostgreSQL, real release role)
and ``tests/integration/test_lease_reconciliation_innodb.py`` (InnoDB). This guard
only requires that the deployment keeps assembling the entry point they describe.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKERS = ROOT / "deploy/cluster/app-plane/workers.yaml"
RENDER_CONFIG = ROOT / "deploy/cluster/app-plane/render-config.py"
COMPOSE = ROOT / "deploy/compose.yaml"
RELEASE_ASSETS = ROOT / "deploy/release-assets.py"
PYPROJECT = ROOT / "backend/pyproject.toml"
CLI = ROOT / "backend/src/speechnexus_backend/workers/lease_reconciler.py"

COMMAND = "speechnexus-lease-reconciler"
CRONJOB = "lease-reconciler"
SECRET = "lease-reconciler-env"
SCHEDULE = "*/5 * * * *"
LIMIT = "8"
#: The operator release identity, shared with ``speechnexus-quarantine-release``.
DSN_VARIABLE = "SPEECHNEXUS_QUARANTINE_RELEASE_DATABASE_URL"
SCHEMA_VARIABLE = "SPEECHNEXUS_DATABASE_SCHEMA"


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def cronjob_block(document: str, name: str) -> str:
    """Return one manifest document whose ``metadata.name`` is ``name``."""
    parts = re.split(r"(?m)^---$", document)
    for part in parts:
        if re.search(rf"(?m)^  name: {re.escape(name)}$", part) and "kind: CronJob" in part:
            return part
    raise AssertionError(f"deploy/cluster/app-plane/workers.yaml has no {name} CronJob")


def compose_service(document: str, name: str) -> str:
    header = re.search(rf"(?m)^  {re.escape(name)}:\n", document)
    if header is None:
        raise AssertionError(f"deploy/compose.yaml has no {name} service")
    rest = document[header.end() :]
    sibling = re.search(r"(?m)^  [a-z][a-z0-9-]*:\n", rest)
    return rest[: sibling.start()] if sibling is not None else rest


class ConsoleScriptTests(unittest.TestCase):
    def test_the_image_installs_the_sweep_entry_point(self) -> None:
        self.assertIn(
            f'{COMMAND} = "speechnexus_backend.workers.lease_reconciler:main"',
            read(PYPROJECT),
        )


RECONCILER_DEPLOYMENT = ROOT / "deploy/cluster/app-plane/reconciler-deployment.yaml"


class ReferenceManifestTests(unittest.TestCase):
    def test_the_cronjob_is_retired_and_converged_into_reconciler_deployment(self) -> None:
        self.assertNotIn("kind: CronJob", read(WORKERS))
        self.assertNotIn(f"name: {CRONJOB}", read(WORKERS))
        reconciler = read(RECONCILER_DEPLOYMENT)
        self.assertIn("kind: Deployment", reconciler)
        self.assertIn("name: speechnexus-reconciler", reconciler)
        self.assertIn("replicas: 2", reconciler)
        self.assertIn("path: /livez", reconciler)
        self.assertIn("path: /readyz", reconciler)
        self.assertIn("containerPort: 8081", reconciler)
        self.assertIn("name: reconciler-env", reconciler)
        self.assertNotIn("api-env", reconciler)

    def test_the_secret_carries_the_release_dsn_and_the_schema_only(self) -> None:
        renderer = read(RENDER_CONFIG)
        self.assertIn(f'"{SECRET}": lease_reconciler', renderer)
        envelope = renderer[renderer.index("lease_reconciler = {") :]
        envelope = envelope[: envelope.index("}\n")]
        self.assertIn(f'"{DSN_VARIABLE}"', envelope)
        self.assertIn(f'"{SCHEMA_VARIABLE}"', envelope)
        # Two keys, no more: a broader envelope would hand the API's credentials to
        # a scheduled Pod.
        # Names, not mentions: the DSN variable appears twice because the value is
        # borrowed from the API block. A third *distinct* key still fails.
        self.assertEqual(
            set(re.findall(r'"(SPEECHNEXUS_[A-Z0-9_]+)"', envelope)),
            {DSN_VARIABLE, SCHEMA_VARIABLE},
        )

    def test_the_cli_and_the_rendered_secret_name_the_same_variable(self) -> None:
        module = read(CLI)
        declared = re.search(r'(?m)^DSN_VARIABLE: Final = "([A-Z0-9_]+)"$', module)
        assert declared is not None, "lease_reconciler.py no longer names its DSN"
        self.assertEqual(declared.group(1), DSN_VARIABLE)


class ComposeTests(unittest.TestCase):
    def test_the_opt_in_one_shot_exists_and_is_not_part_of_up(self) -> None:
        block = compose_service(read(COMPOSE), CRONJOB)
        self.assertIn(f'profiles: ["{CRONJOB}"]', block)
        self.assertIn(f'command: ["{COMMAND}", "--limit", "{LIMIT}"]', block)
        self.assertIn('restart: "no"', block)

    def test_the_forwarded_dsn_keeps_an_empty_default(self) -> None:
        # A `:?` guard fails `docker compose config` for deployments that never
        # enable this profile; an empty value instead fails the process at startup.
        block = compose_service(read(COMPOSE), CRONJOB)
        self.assertIn(f"{DSN_VARIABLE}: ${{{DSN_VARIABLE}:-}}", block)

    def test_the_release_compose_can_pin_the_service_image(self) -> None:
        self.assertIn(
            f'"{CRONJOB}": "speechnexus-python"',
            read(RELEASE_ASSETS),
        )


class ReconcilerSecretInputsTests(unittest.TestCase):
    """The rendered Secret may only read keys ``render-config`` actually defines.

    #1287 shipped a Secret derivation that pulled ``SPEECHNEXUS_DATABASE_SCHEMA``
    out of the ``api`` dict, which never carries it: every render failed with
    ``KeyError`` before writing anything, so the sweep could not be deployed at
    all. A text guard is enough here -- it is the same file that would have to
    change, and the failure mode is a missing literal, not a runtime path.
    """

    def test_every_key_the_reconciler_secret_borrows_exists_in_the_api_block(self) -> None:
        source = read(RENDER_CONFIG)
        block = reconciler_secret_block(source)
        borrowed = set(re.findall(r'api\[\s*"([A-Z0-9_]+)"\s*\]', block))
        declared = set(re.findall(r'"([A-Z0-9_]+)":', api_block(source)))
        self.assertTrue(borrowed, "the reconciler Secret borrows nothing from api")
        self.assertEqual(
            borrowed - declared,
            set(),
            "the reconciler Secret reads api keys the API block does not define",
        )

    def test_the_reconciler_secret_states_the_schema_itself(self) -> None:
        # The sweep needs the schema spelled out; the API learns it from a default,
        # so borrowing it from `api` is impossible by construction.
        block = reconciler_secret_block(read(RENDER_CONFIG))
        self.assertIn(f'"{SCHEMA_VARIABLE}": "speech"', block)


def reconciler_secret_block(source: str) -> str:
    start = source.index("lease_reconciler = {")
    end = source.index("}", source.index("\n", start))
    return source[start : end + 1]


def api_block(source: str) -> str:
    start = source.index("        api = {")
    end = source.index("\n        }\n", start)
    return source[start:end]

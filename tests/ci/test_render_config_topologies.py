"""The read side reads the database its assembly state says it reads.

#1280 moves the coordination database into the compute cluster in stages. The
dangerous state is the intermediate one: the readiness report and renewal are the
first units moved, and if the renderer kept sending them through the reverse tunnel
(or sent them to a ``minio``/engine Service that the compute cluster does not have)
the receipts would keep being signed from the old database -- green, and wrong, the
same shape as #1253. The engine/object-storage hop and the database hop therefore
have to be two switches, and ``data-plane`` is the one topology where they disagree.

This test imports ``render-config.py`` and calls the pure function that decides the
readiness values. It never calls kubectl, reads ``.runtime`` or touches a cluster.

Mutations that must turn it red:

- collapsing the two switches into one (making ``database_loopback`` equal
  ``loopback``): the ``data-plane`` case then expects the tunnel DSN and fails;
- sending the engine health URL to the host loopback in ``tunnel``/``data-plane``
  (the shape the deleted port shim needed): those two cases then assert the Service
  name and fail, which is what keeps the shim from being re-introduced as a "harmless"
  loopback hop;
- moving the database with the object storage (making ``data-plane`` a synonym of
  ``in-cluster``): the object-storage/engine loopback assertions fail;
- sending ``data-plane`` at ``minio:9000`` / ``engine-asr-1`` before those Services
  exist in the compute cluster: the same assertions fail;
- adding an application-plane Secret to the ``data-plane`` render set, which is how
  a second coordination domain would get assembled while the writers are still on
  the old database;
- rendering the in-cluster gateway origin as a name only the other cluster can
  resolve, or deploying the credential-presenting units without the host network
  that loopback origin depends on (``GatewayOriginTests``).
"""

from __future__ import annotations

import importlib.util
import re
import unittest
from pathlib import Path
from typing import Protocol, cast

ROOT = Path(__file__).resolve().parents[2]
RENDER_CONFIG = ROOT / "deploy/cluster/app-plane/render-config.py"

ENV = {
    "SPEECHNEXUS_REGISTRATION_DATABASE_URL": "postgresql://speechnexus:pw@postgres:5432/speechnexus",
    "MINIO_ROOT_USER": "speechnexus",
    "MINIO_ROOT_PASSWORD": "pw",
}

TUNNEL_PG = "postgresql://speechnexus:pw@127.0.0.1:15440/speechnexus"
CLUSTER_PG = "postgresql://speechnexus:pw@postgres:5432/speechnexus"
TUNNEL_S3 = "http://127.0.0.1:19100"
CLUSTER_S3 = "http://minio:9000"
# One engine address in every topology: the readiness units are hostNetwork with
# ClusterFirstWithHostNet, so the Service name resolves; the host-loopback form only
# existed for the port shim, which is gone.
ENGINE_HEALTH = "http://engine-asr-1:18190/health"


class Renderer(Protocol):
    """The two things this test reads from the deployment renderer."""

    _DATA_PLANE_SECRETS: tuple[str, ...]

    def readiness_env(self, env: dict[str, str], topology: str) -> dict[str, str]: ...

    def gateway_origin(self, topology: str) -> str: ...

    def workbench_saved_asset_zone(self, env: dict[str, str]) -> dict[str, str]: ...

    WORKBENCH_ORIGINS: tuple[str, ...]


def load() -> Renderer:
    spec = importlib.util.spec_from_file_location("render_config", RENDER_CONFIG)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return cast(Renderer, module)


RENDERER = load()


class ReadinessEndpointTests(unittest.TestCase):
    def readiness(self, topology: str) -> dict[str, str]:
        return RENDERER.readiness_env(ENV, topology)

    def test_tunnel_reads_the_old_database_and_storage_but_the_service_engine(self) -> None:
        values = self.readiness("tunnel")
        self.assertEqual(values["SPEECHNEXUS_DATABASE_URL"], TUNNEL_PG)
        self.assertEqual(values["SPEECHNEXUS_OBJECT_STORAGE_ENDPOINT"], TUNNEL_S3)
        self.assertEqual(values["SPEECHNEXUS_ENGINE_HEALTH_URL"], ENGINE_HEALTH)

    def test_data_plane_reads_the_cluster_database_while_storage_stays_on_loopback(
        self,
    ) -> None:
        values = self.readiness("data-plane")
        self.assertEqual(values["SPEECHNEXUS_DATABASE_URL"], CLUSTER_PG)
        self.assertEqual(values["SPEECHNEXUS_OBJECT_STORAGE_ENDPOINT"], TUNNEL_S3)
        self.assertEqual(values["SPEECHNEXUS_ENGINE_HEALTH_URL"], ENGINE_HEALTH)

    def test_in_cluster_reaches_everything_by_cluster_name(self) -> None:
        values = self.readiness("in-cluster")
        self.assertEqual(values["SPEECHNEXUS_DATABASE_URL"], CLUSTER_PG)
        self.assertEqual(values["SPEECHNEXUS_OBJECT_STORAGE_ENDPOINT"], CLUSTER_S3)
        self.assertEqual(values["SPEECHNEXUS_ENGINE_HEALTH_URL"], ENGINE_HEALTH)

    def test_the_engine_health_url_never_points_at_host_loopback(self) -> None:
        # The deleted port shim was the only thing that could answer `127.0.0.1:18190`
        # on a compute host; keeping that URL would make the shim's absence a latent
        # outage instead of a rendered fact.
        for topology in ("tunnel", "data-plane", "in-cluster"):
            with self.subTest(topology=topology):
                url = self.readiness(topology)["SPEECHNEXUS_ENGINE_HEALTH_URL"]
                self.assertNotIn("127.0.0.1", url)
                self.assertIn("engine-asr-1", url)

    def test_the_database_switch_is_separate_from_the_loopback_hop(self) -> None:
        # If the two switches were collapsed this pair would be equal, and the
        # intermediate state could not be rendered at all.
        self.assertNotEqual(TUNNEL_PG, CLUSTER_PG)
        states = {
            topology: self.readiness(topology)["SPEECHNEXUS_DATABASE_URL"]
            for topology in ("tunnel", "data-plane", "in-cluster")
        }
        self.assertEqual(states["data-plane"], states["in-cluster"])
        self.assertEqual(states["tunnel"], TUNNEL_PG)
        self.assertEqual(states["data-plane"], CLUSTER_PG)


class WorkbenchZoneTests(unittest.TestCase):
    """The workbench's transcription zone is rendered from facts, not asked of operators.

    WorkbenchSettings refuses a partial saved-asset zone at startup, and with none of it
    the deployment reports `transcription: disabled` -- so a renderer that emits four of
    the five keys would turn a wiring gap into a crash, and one that emits none would leave
    a capability nobody can explain from the deployment (#1354). This pins the exact set:
    dropping any key, or hard-coding an origin the pods cannot resolve, fails here.
    """

    KEYS = (
        "SPEECHNEXUS_WORKBENCH_SPEECH_BASE_URL",
        "SPEECHNEXUS_WORKBENCH_OBJECT_ENDPOINT",
        "SPEECHNEXUS_WORKBENCH_OBJECT_BUCKET",
        "SPEECHNEXUS_WORKBENCH_OBJECT_ACCESS_KEY",
        "SPEECHNEXUS_WORKBENCH_OBJECT_SECRET_KEY",
    )

    def zone(self) -> dict[str, str]:
        return RENDERER.workbench_saved_asset_zone(ENV)

    def test_all_five_keys_are_rendered(self) -> None:
        self.assertEqual(tuple(sorted(self.zone())), tuple(sorted(self.KEYS)))

    def test_the_speech_origin_is_the_in_cluster_api_service(self) -> None:
        self.assertEqual(self.zone()["SPEECHNEXUS_WORKBENCH_SPEECH_BASE_URL"], "http://api:8000")

    def test_the_browser_origins_have_one_definition_point(self) -> None:
        # The file-task upload is a same-origin call from the UI *through* the workbench
        # proxy, so the speech API's asset ingress sees the workbench origin. Both
        # allowlists must be rendered from the same tuple; a UI origin missing from the
        # asset list is a `403 asset_origin_rejected` the user cannot explain (#1354).
        self.assertEqual(
            RENDERER.WORKBENCH_ORIGINS,
            ("http://127.0.0.1:8081", "http://workbench.speechnexus.svc:8080"),
        )

    def test_the_object_zone_is_the_same_minio_endpoint_and_bucket_as_the_api(self) -> None:
        zone = self.zone()
        self.assertEqual(zone["SPEECHNEXUS_WORKBENCH_OBJECT_ENDPOINT"], CLUSTER_S3)
        self.assertEqual(zone["SPEECHNEXUS_WORKBENCH_OBJECT_ACCESS_KEY"], ENV["MINIO_ROOT_USER"])
        self.assertEqual(
            zone["SPEECHNEXUS_WORKBENCH_OBJECT_SECRET_KEY"], ENV["MINIO_ROOT_PASSWORD"]
        )
        self.assertTrue(zone["SPEECHNEXUS_WORKBENCH_OBJECT_BUCKET"])


class DataPlaneObjectSetTests(unittest.TestCase):
    """The database move renders its own objects and nothing of the writing side."""

    def test_the_render_set_is_the_database_move_and_the_read_side(self) -> None:
        self.assertEqual(
            tuple(RENDERER._DATA_PLANE_SECRETS),
            ("postgres-credentials", "migrate-credentials", "readiness-env"),
        )

    def test_no_application_plane_secret_is_rendered(self) -> None:
        rendered = set(RENDERER._DATA_PLANE_SECRETS)
        for writer in ("api-env", "dispatch-env", "admission-watch-env", "workbench-api-env"):
            self.assertNotIn(writer, rendered)


GATEWAY_APPS = ("api", "job-dispatch")

DOCUMENT = re.compile(r"(?m)^---\s*$")
KIND = re.compile(r"(?m)^kind:\s*(\w+)\s*$")
NAME_UNDER_METADATA = re.compile(r"(?m)^metadata:\n  name:\s*([\w.-]+)\s*$")


def deployment_text(path: Path, select: str) -> str:
    """Return ``select``'s Deployment document, so the pod-spec fields can be asserted.

    The manifest text is scanned rather than parsed: this file also runs in the
    dependency-free guards job, which installs nothing (no PyYAML there), and the
    fields under test (``hostNetwork``, ``dnsPolicy``) are single lines.
    """
    for document in DOCUMENT.split(path.read_text(encoding="utf-8")):
        kind = KIND.search(document)
        name = NAME_UNDER_METADATA.search(document)
        if kind is None or name is None:
            continue
        if kind.group(1) == "Deployment" and name.group(1) == select:
            return document
    raise AssertionError(f"{path.name} has no Deployment named {select}")


def host_network(path: Path, select: str) -> bool:
    return "hostNetwork: true" in deployment_text(path, select)


class GatewayOriginTests(unittest.TestCase):
    """The credential-presenting units name the gateway address their pods can reach.

    The compute gateway binds the host's loopback and nothing broader, so the
    app plane reaches it two different ways depending on which cluster it runs in:
    through the bridge from the other host, or through the host network from inside
    the compute cluster. The origin is one switch, and the host network is the fact
    that switch depends on -- if the deployment drops it, the origin becomes
    unresolvable and the API cannot submit anything, which is exactly the kind of
    "green pods, dead product" state the rest of this file guards against.
    """

    def test_in_cluster_names_the_address_its_pods_can_reach(self) -> None:
        self.assertEqual(RENDERER.gateway_origin("in-cluster"), "http://127.0.0.1:8010")

    def test_the_bridge_is_used_while_the_app_plane_lives_on_the_other_host(self) -> None:
        for topology in ("tunnel", "data-plane"):
            self.assertEqual(
                RENDERER.gateway_origin(topology), "http://bridge.speechnexus.svc:18010"
            )

    def test_the_units_that_present_the_credential_join_the_host_network(self) -> None:
        app_plane = ROOT / "deploy/cluster/app-plane"
        for name in GATEWAY_APPS:
            source = app_plane / ("api.yaml" if name == "api" else "workers.yaml")
            with self.subTest(unit=name):
                pod = deployment_text(source, name)
                self.assertIn("hostNetwork: true", pod, f"{name} must join the host network")
                self.assertIn(
                    "dnsPolicy: ClusterFirstWithHostNet",
                    pod,
                    "the host network must not take the cluster DNS with it, or "
                    "postgres/minio/asset-inspector stop resolving",
                )

    def test_units_that_do_not_present_the_credential_do_not_join_it(self) -> None:
        # Joining the host network is not free: the API takes port 8000 there. Only
        # the units that must reach the gateway should be paying that price.
        pod = deployment_text(ROOT / "deploy/cluster/app-plane/workbench.yaml", "workbench-api")
        self.assertNotIn("hostNetwork", pod)


if __name__ == "__main__":
    unittest.main()

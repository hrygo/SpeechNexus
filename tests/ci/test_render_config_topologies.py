"""The read side reads the database its assembly state says it reads.

#1280 moves the coordination database into the compute cluster in stages. The
dangerous state is the intermediate one: the readiness report and renewal are the
first units moved, and if the renderer kept sending them through the reverse tunnel
(or sent them to a ``minio``/engine Service that the compute cluster does not have)
the receipts would keep being signed from the old database -- green, and wrong, the
same shape as #1253. The engine/object-storage hop and the database hop therefore
have to be two switches, and ``data-plane`` is the one topology where they disagree.

This test imports ``render-config.py`` to check readiness and run the full renderer.
The render uses synthetic inputs and a client-side kubectl stand-in. It never reads
``.runtime`` or touches a cluster.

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
import io
import json
import re
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from pathlib import Path
from textwrap import dedent
from types import SimpleNamespace
from typing import Any, Protocol, cast
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
RENDER_CONFIG = ROOT / "deploy/cluster/app-plane/render-config.py"
SPEECH_RECIPE_EXAMPLE = ROOT / "deploy/private/speech-recipe.example.json"
REALTIME_GATEWAY_ROUTES_KEY = "SPEECHNEXUS_REALTIME_GATEWAY_ROUTES"
REALTIME_GATEWAY_ORIGIN_KEY = "SPEECHNEXUS_REALTIME_GATEWAY_BASE_URL"
REALTIME_GATEWAY_CA_KEY = "SPEECHNEXUS_REALTIME_GATEWAY_CA_FILE"
REALTIME_GATEWAY_ROUTES_FILE = "realtime-gateway-routes.json"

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
    """Configuration and full rendering entry points under test."""

    _DATA_PLANE_SECRETS: tuple[str, ...]

    def readiness_env(self, env: dict[str, str], topology: str) -> dict[str, str]: ...

    def gateway_origin(self, topology: str) -> str: ...

    def workbench_saved_asset_zone(self, env: dict[str, str]) -> dict[str, str]: ...

    def main(self, argv: list[str]) -> int: ...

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


class FileTtsRenderTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.runtime = Path(temp.name)
        self.output = self.runtime / "out"
        self.private = self.runtime / "private"
        self.private.mkdir()
        self.recipe = self.private / "speech-recipe.json"
        self.versions = self.runtime / "versions.env"
        self.env_file = self.runtime / "compose.env"
        env = dict(ENV, POSTGRES_USER="tester", POSTGRES_PASSWORD="test", POSTGRES_DB="speech")
        for role in (
            "API",
            "ARTIFACT_RETENTION",
            "JOB_DISPATCH",
            "JOB_WRITER",
            "MIGRATION",
            "WORKBENCH",
            "WORKBENCH_CLEANUP",
        ):
            env[f"SPEECHNEXUS_{role}_DATABASE_URL"] = CLUSTER_PG
        for role in (
            "ARTIFACT_READER",
            "AUDIT_READER",
            "BINDING_ADMIN_READER",
            "BINDING_LIFECYCLE",
            "BINDING_LIST_READER",
            "BINDING_WRITER",
            "CATALOG_READER",
            "JOB_ADMISSION",
            "MODEL_INSTANCE_READER",
            "QUARANTINE_RELEASE",
            "RESOURCE_POOL_READER",
            "SPEECH_SETTLEMENT",
            "WORKSPACE_WRITER",
        ):
            env[f"SPEECHNEXUS_{role}_ROLE_PASSWORD"] = "synthetic"
        env["SPEECHNEXUS_WORKBENCH_CURSOR_KEY"] = "synthetic"
        env["SPEECHNEXUS_EXECUTION_GATEWAY_COMPONENT_CREDENTIAL"] = "synthetic"
        self.env_file.write_text("".join(f"{key}={value}\n" for key, value in env.items()))
        self.enterContext(
            patch.multiple(
                RENDERER,
                RUNTIME=self.runtime,
                ENV_FILE=self.env_file,
                PRIVATE=self.private,
                VERSIONS=self.versions,
                create=True,
            )
        )
        self.kubectl_calls: list[list[str]] = []
        self.enterContext(patch.object(RENDERER, "subprocess", SimpleNamespace(run=self.dry_run)))
        self.stdout = self.enterContext(redirect_stdout(io.StringIO()))

    def dry_run(self, args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        self.kubectl_calls.append(args)
        self.assertEqual(args[:4], ["kubectl", "-n", "speechnexus", "create"])
        self.assertEqual(args[-3:], ["--dry-run=client", "-o", "yaml"])
        data = {}
        first_source = 7 if args[4] == "secret" else 6
        sources = args[first_source:-3]
        if any(source.startswith("--from-env-file=") for source in sources):
            self.assertTrue(all(source.startswith("--from-env-file=") for source in sources))
        for source in sources:
            if source.startswith("--from-env-file="):
                for line in Path(source.split("=", 1)[1]).read_text().splitlines():
                    key, _, value = line.partition("=")
                    data[key] = value
            else:
                option, key, path = source.split("=", 2)
                self.assertEqual(option, "--from-file")
                data[key] = Path(path).read_bytes().decode("utf-8")
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps(data), stderr="")

    def render(self, topology: str = "in-cluster") -> None:
        self.assertEqual(
            RENDERER.main(["--topology", topology, "--output-dir", str(self.output)]), 0
        )

    def rendered(self, name: str) -> dict[str, str]:
        return cast(dict[str, str], json.loads((self.output / f"{name}.yaml").read_text()))

    def configure_realtime(self, **overrides: str) -> None:
        self.versions.write_text(
            "REALTIME_ASR_ENABLED=true\nREALTIME_TTS_ENABLED=true\nPYTHON_IMAGE=python:synthetic\n"
        )
        values = {
            "SPEECHNEXUS_REALTIME_DEPLOYMENT_ID": "deployment-demo",
            REALTIME_GATEWAY_ORIGIN_KEY: "https://gateway.mesh.test:18444",
            "SPEECHNEXUS_REALTIME_PUBLIC_TRUSTED_PROXY_IPS": '["10.0.0.17"]',
            "SPEECHNEXUS_REALTIME_SESSION_ROLE_PASSWORD": "session@synthetic",
            "SPEECHNEXUS_REALTIME_CLEANUP_ROLE_PASSWORD": "cleanup-synthetic",
            "REALTIME_PUBLIC_ORIGIN": "https://workbench.mesh.test",
            "REALTIME_PUBLIC_INGRESS_CLASS": "private-ingress",
            "REALTIME_PUBLIC_TLS_SECRET": "workbench-tls",
            **overrides,
        }
        with self.env_file.open("a") as handle:
            handle.writelines(f"{key}={value}\n" for key, value in values.items())
        for name in ("asr-recipe.json", "tts-recipe.json", "duplex-recipe.json", "gateway-ca.pem"):
            path = self.private / ("realtime-" + name)
            path.write_text("synthetic " + name)
            path.chmod(0o600)

    def test_realtime_release_wires_one_deployment_and_the_workbench_tls_origin(self) -> None:
        sdk_defaults = {
            "model": "asr-sdk",
            "profile": {"id": "approved-profile", "revision": "3"},
            "binding": {"id": "approved-binding", "revision": "8"},
        }
        sdk_key = "SPEECHNEXUS_REALTIME_ASR_SDK_DEFAULTS"
        self.configure_realtime(**{sdk_key: json.dumps(sdk_defaults)})
        self.render()
        api = self.rendered("api-env")
        self.assertEqual(api["SPEECHNEXUS_EXECUTION_GATEWAY_BASE_URL"], "http://127.0.0.1:8010")
        self.assertEqual(
            api["SPEECHNEXUS_REALTIME_GATEWAY_BASE_URL"], "https://gateway.mesh.test:18444"
        )
        self.assertEqual(
            api["SPEECHNEXUS_REALTIME_SESSION_DATABASE_URL"],
            "postgresql://sn_realtime_session:session%40synthetic@postgres:5432/speech",
        )
        self.assertEqual(json.loads(api[sdk_key]), sdk_defaults)
        self.assertNotIn(sdk_key, self.rendered("workbench-api-env"))
        self.assertNotIn("SPEECHNEXUS_REALTIME_CLEANUP_DATABASE_URL", api)
        self.assertEqual(
            self.rendered("realtime-session-cleanup-env"),
            {
                "SPEECHNEXUS_REALTIME_CLEANUP_DATABASE_URL": (
                    "postgresql://sn_realtime_cleanup:cleanup-synthetic@postgres:5432/speech"
                )
            },
        )
        self.assertIn("https://workbench.mesh.test", api["SPEECHNEXUS_ASSET_ALLOWED_ORIGINS"])
        self.assertIn("workbench.mesh.test", api["SPEECHNEXUS_ASSET_ALLOWED_HOSTS"])
        self.assertIn(
            "https://workbench.mesh.test",
            self.rendered("workbench-api-env")["SPEECHNEXUS_WORKBENCH_ALLOWED_ORIGINS"],
        )
        private = self.rendered("private-config")
        for kind in ("asr", "tts", "duplex"):
            name = f"realtime-{kind}-recipe.json"
            self.assertEqual(
                api[f"SPEECHNEXUS_REALTIME_{kind.upper()}_RECIPE_FILE"],
                f"/run/speechnexus-private/{name}",
            )
            self.assertIn(name, private)
        self.assertIn("realtime-gateway-ca.pem", private)
        self.assertEqual(api["SPEECHNEXUS_REALTIME_PUBLIC_TRUSTED_PROXY_IPS"], '["10.0.0.17"]')

        worker = json.loads((self.output / "realtime-session-cleanup.yaml").read_text())
        container = worker["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(container["image"], "python:synthetic")
        self.assertEqual(container["args"][1], api["SPEECHNEXUS_REALTIME_DEPLOYMENT_ID"])
        self.assertEqual(
            container["env"][0]["valueFrom"]["secretKeyRef"]["name"],
            "realtime-session-cleanup-env",
        )
        ingress = json.loads((self.output / "workbench-realtime.yaml").read_text())["spec"]
        self.assertEqual(ingress["ingressClassName"], "private-ingress")
        self.assertEqual(
            ingress["tls"], [{"hosts": ["workbench.mesh.test"], "secretName": "workbench-tls"}]
        )
        ws, web = ingress["rules"][0]["http"]["paths"]
        self.assertEqual(
            (ws["path"], ws["pathType"], ws["backend"]["service"]["name"]),
            ("/v1/realtime", "Exact", "realtime-gateway"),
        )
        self.assertEqual((web["path"], web["backend"]["service"]["name"]), ("/", "workbench"))
        rt_gw = self.rendered("realtime-gateway-env")
        self.assertEqual(rt_gw["SPEECHNEXUS_PROCESS_ROLE"], "realtime-gateway")
        self.assertEqual(
            rt_gw["SPEECHNEXUS_REALTIME_DEPLOYMENT_ID"],
            api["SPEECHNEXUS_REALTIME_DEPLOYMENT_ID"],
        )

    def test_realtime_external_proxy_uses_the_existing_tls_origin_without_an_ingress(self) -> None:
        origin = "https://192.0.2.20:18481"
        self.configure_realtime(
            REALTIME_PUBLIC_INGRESS_MODE="external",
            REALTIME_PUBLIC_ORIGIN=origin,
            REALTIME_PUBLIC_INGRESS_CLASS="",
            REALTIME_PUBLIC_TLS_SECRET="",
        )
        self.render()
        api = self.rendered("api-env")
        self.assertIn(origin, json.loads(api["SPEECHNEXUS_ASSET_ALLOWED_ORIGINS"]))
        self.assertIn("192.0.2.20", json.loads(api["SPEECHNEXUS_ASSET_ALLOWED_HOSTS"]))
        self.assertEqual(api["SPEECHNEXUS_REALTIME_PUBLIC_TRUSTED_PROXY_IPS"], '["10.0.0.17"]')
        self.assertIn(
            origin,
            json.loads(self.rendered("workbench-api-env")["SPEECHNEXUS_WORKBENCH_ALLOWED_ORIGINS"]),
        )
        self.assertTrue((self.output / "realtime-session-cleanup.yaml").is_file())
        self.assertFalse((self.output / "workbench-realtime.yaml").exists())

    def test_realtime_external_proxy_refuses_a_stale_ingress_in_the_output_directory(self) -> None:
        self.configure_realtime(REALTIME_PUBLIC_INGRESS_MODE="external")
        self.output.mkdir()
        old_ingress = self.output / "workbench-realtime.yaml"
        old_ingress.write_text("previous Kubernetes ingress")
        with self.assertRaisesRegex(SystemExit, "workbench-realtime.yaml.*fresh output directory"):
            self.render()
        self.assertEqual(list(self.output.iterdir()), [old_ingress])
        self.assertEqual(old_ingress.read_text(), "previous Kubernetes ingress")
        self.assertEqual(self.kubectl_calls, [])

    def test_invalid_realtime_ingress_mode_refuses_rendering(self) -> None:
        self.configure_realtime(REALTIME_PUBLIC_INGRESS_MODE="external-typo")
        with self.assertRaisesRegex(SystemExit, "REALTIME_PUBLIC_INGRESS_MODE"):
            self.render()
        self.assertFalse(self.output.exists())

    def test_invalid_realtime_inputs_fail_before_emitting_objects(self) -> None:
        self.configure_realtime(SPEECHNEXUS_REALTIME_GATEWAY_BASE_URL="http://gateway.mesh.test")
        with self.assertRaisesRegex(SystemExit, "GATEWAY_BASE_URL must be an HTTPS origin"):
            self.render()
        self.assertFalse(self.output.exists())

    def write_gateway_routes(self) -> Path:
        path = self.private / REALTIME_GATEWAY_ROUTES_FILE
        routes = [
            {
                "gateway_id": f"gateway-{index}",
                "host_node_id": f"node-{index}",
                "origin": f"https://gateway-{index}.mesh.test:18444",
                "credential": f"synthetic-route-credential-{index}",
            }
            for index in (1, 2)
        ]
        path.write_bytes((json.dumps(routes, indent=2).replace("\n", "\r\n") + "\r\n").encode())
        path.chmod(0o600)
        return path

    def test_gateway_routes_are_file_sources_for_api_and_cleanup_only(self) -> None:
        self.configure_realtime(**{REALTIME_GATEWAY_ORIGIN_KEY: ""})
        path = self.write_gateway_routes()
        self.render()
        cleanup_secret = "realtime-session-cleanup-env"
        recipients = {"api-env", "realtime-gateway-env", cleanup_secret}
        flag = f"--from-file={REALTIME_GATEWAY_ROUTES_KEY}={path}"
        self.assertEqual({args[6] for args in self.kubectl_calls if flag in args}, recipients)
        actual_recipients = set()
        for manifest in self.output.glob("*.yaml"):
            values = json.loads(manifest.read_text())
            if REALTIME_GATEWAY_ROUTES_KEY in values:
                actual_recipients.add(manifest.stem)
                self.assertEqual(values[REALTIME_GATEWAY_ROUTES_KEY].encode(), path.read_bytes())
                self.assertEqual(manifest.stat().st_mode & 0o777, 0o600)
            else:
                self.assertNotIn("synthetic-route-credential", manifest.read_text())
        self.assertEqual(actual_recipients, recipients)
        self.assertNotIn("synthetic-route-credential", str(self.kubectl_calls))
        self.assertNotIn("synthetic-route-credential", self.stdout.getvalue())

        api = self.rendered("api-env")
        self.assertNotIn(REALTIME_GATEWAY_ORIGIN_KEY, api)
        self.assertEqual(api["SPEECHNEXUS_EXECUTION_GATEWAY_BASE_URL"], "http://127.0.0.1:8010")
        ca_name = "realtime-gateway-ca.pem"
        self.assertEqual(api[REALTIME_GATEWAY_CA_KEY], f"/run/speechnexus-private/{ca_name}")
        self.assertIn(ca_name, self.rendered("private-config"))
        self.assertNotIn(REALTIME_GATEWAY_ROUTES_FILE, self.rendered("private-config"))

        worker = json.loads((self.output / "realtime-session-cleanup.yaml").read_text())
        pod = worker["spec"]["template"]["spec"]
        container = pod["containers"][0]
        worker_env = {entry["name"]: entry for entry in container["env"]}
        self.assertEqual(
            worker_env[REALTIME_GATEWAY_ROUTES_KEY]["valueFrom"]["secretKeyRef"],
            {"name": cleanup_secret, "key": REALTIME_GATEWAY_ROUTES_KEY},
        )
        self.assertFalse(pod["automountServiceAccountToken"])
        self.assertEqual(pod["securityContext"]["runAsUser"], 10001)
        self.assertEqual(len(pod["volumes"]), 1)
        volume = pod["volumes"][0]
        projection = volume["secret"]
        self.assertEqual(projection["secretName"], "private-config")
        self.assertEqual(projection["items"], [{"key": ca_name, "path": ca_name}])
        self.assertTrue(projection["defaultMode"] & 0o004)
        self.assertEqual(len(container["volumeMounts"]), 1)
        mount = container["volumeMounts"][0]
        self.assertTrue(mount["readOnly"])
        self.assertEqual(mount["name"], volume["name"])
        self.assertEqual(
            worker_env[REALTIME_GATEWAY_CA_KEY]["value"], f"{mount['mountPath']}/{ca_name}"
        )

    def test_gateway_routes_can_use_system_trust_without_a_ca_projection(self) -> None:
        self.configure_realtime(**{REALTIME_GATEWAY_ORIGIN_KEY: ""})
        self.write_gateway_routes()
        (self.private / "realtime-gateway-ca.pem").unlink()
        self.render()
        self.assertNotIn(REALTIME_GATEWAY_CA_KEY, self.rendered("api-env"))
        worker = json.loads((self.output / "realtime-session-cleanup.yaml").read_text())
        pod = worker["spec"]["template"]["spec"]
        self.assertNotIn("volumes", pod)
        self.assertNotIn(
            REALTIME_GATEWAY_CA_KEY, {entry["name"] for entry in pod["containers"][0]["env"]}
        )

    def test_gateway_routes_conflict_with_an_explicit_single_gateway_origin(self) -> None:
        self.configure_realtime()
        self.write_gateway_routes()
        with self.assertRaisesRegex(SystemExit, "cannot combine.*GATEWAY_BASE_URL"):
            self.render()
        self.assertEqual(self.kubectl_calls, [])
        self.assertFalse(self.output.exists())

    def test_gateway_routes_refuse_files_with_unsafe_metadata(self) -> None:
        self.configure_realtime(**{REALTIME_GATEWAY_ORIGIN_KEY: ""})
        path = self.write_gateway_routes()
        path.chmod(0o640)
        with self.assertRaisesRegex(SystemExit, "realtime-gateway-routes.json must be a nonempty"):
            self.render()
        self.assertEqual(self.kubectl_calls, [])
        self.assertFalse(self.output.exists())

    def test_gateway_routes_require_the_private_source_file(self) -> None:
        self.configure_realtime(**{REALTIME_GATEWAY_ORIGIN_KEY: ""})
        with self.assertRaisesRegex(SystemExit, "requires realtime-gateway-routes.json"):
            self.render()
        (self.private / REALTIME_GATEWAY_ROUTES_FILE).symlink_to("missing.json")
        with self.assertRaisesRegex(SystemExit, "realtime-gateway-routes.json must be a nonempty"):
            self.render()
        self.assertEqual(self.kubectl_calls, [])
        self.assertFalse(self.output.exists())

    def test_gateway_routes_never_use_the_compose_env_as_a_source(self) -> None:
        self.configure_realtime(**{REALTIME_GATEWAY_ROUTES_KEY: "synthetic-route-credential"})
        with self.assertRaisesRegex(SystemExit, "GATEWAY_ROUTES must be supplied through"):
            self.render()
        self.assertEqual(self.kubectl_calls, [])
        self.assertFalse(self.output.exists())

    def test_gateway_routes_suppress_kubectl_errors_that_may_echo_secret_data(self) -> None:
        self.configure_realtime(**{REALTIME_GATEWAY_ORIGIN_KEY: ""})
        path = self.write_gateway_routes()
        flag = f"--from-file={REALTIME_GATEWAY_ROUTES_KEY}={path}"
        for phase, argv, message in (
            ("create", ["--output-dir", str(self.output)], "render api-env failed"),
            ("apply", [], "apply api-env failed"),
        ):
            with self.subTest(phase=phase):

                def run(
                    args: list[str], *, failure_phase: str = phase, **kwargs: object
                ) -> subprocess.CompletedProcess[str]:
                    if args[1] == "get":
                        return subprocess.CompletedProcess(args, 0)
                    if args[3] == "apply":
                        body = cast(str, kwargs["input"])
                        if REALTIME_GATEWAY_ROUTES_KEY in body:
                            return subprocess.CompletedProcess(args, 1, stderr=body)
                        return subprocess.CompletedProcess(args, 0)
                    if failure_phase == "create" and flag in args:
                        return subprocess.CompletedProcess(
                            args, 1, stderr=path.read_bytes().decode()
                        )
                    return self.dry_run(args, **kwargs)

                with (
                    patch.object(RENDERER, "subprocess", SimpleNamespace(run=run)),
                    redirect_stderr(io.StringIO()) as stderr,
                    self.assertRaisesRegex(SystemExit, message),
                ):
                    RENDERER.main(argv)
                self.assertNotIn("synthetic-route-credential", stderr.getvalue())

    def test_realtime_requires_each_enabled_lane_recipe_before_render(self) -> None:
        self.configure_realtime()
        (self.private / "realtime-tts-recipe.json").rename(self.private / "unused-recipe.json")
        with self.assertRaisesRegex(SystemExit, "requires realtime-tts-recipe.json"):
            self.render()
        self.assertFalse(self.output.exists())

    def test_realtime_rejects_a_proxy_network_instead_of_an_exact_peer(self) -> None:
        self.configure_realtime(SPEECHNEXUS_REALTIME_PUBLIC_TRUSTED_PROXY_IPS='["10.0.0.0/24"]')
        with self.assertRaisesRegex(SystemExit, "must list exact ingress peer IPs as JSON"):
            self.render()
        self.assertFalse(self.output.exists())

    def test_partial_topology_has_no_realtime_objects(self) -> None:
        self.configure_realtime(**{REALTIME_GATEWAY_ORIGIN_KEY: ""})
        self.write_gateway_routes()
        self.render("data-plane")
        self.assertFalse((self.output / "workbench-realtime.yaml").exists())
        self.assertFalse((self.output / "realtime-session-cleanup-env.yaml").exists())
        self.assertNotIn("realtime-asr-recipe.json", self.rendered("private-config"))
        self.assertFalse(
            any(
                REALTIME_GATEWAY_ROUTES_KEY in argument
                for args in self.kubectl_calls
                for argument in args
            )
        )

    def opt_in(self) -> None:
        self.versions.write_text(
            "FILE_TTS_ENABLED=true\nENGINE_ADDRESS=10.20.30.40:18190\n"
            "FILE_TTS_ENGINE_ADDRESS=10.20.30.41:18290\n"
        )

    def private_recipe(self) -> dict[str, Any]:
        recipe = json.loads(
            SPEECH_RECIPE_EXAMPLE.read_text()
            .replace("-compose-example", "-render-test")
            .replace("node-local-1", "node-render-test")
            .replace("gateway-1", "gateway-render-test")
            .replace("instance-tts-1", "instance-tts-render-test")
        )
        binding = recipe["runtime_plan"]["binding"]
        binding["config_digest"] = "sha256:" + sha256(b"render-test-config").hexdigest()
        for field in ("topology_digest", "qualification_digest"):
            recipe["runtime_plan"][field] = "sha256:" + sha256(field.encode()).hexdigest()
        return cast(dict[str, Any], recipe)

    def write_recipe(self, recipe: dict[str, Any]) -> str:
        recipe.pop("recipe_digest", None)
        canonical = json.dumps(recipe, sort_keys=True, separators=(",", ":")).encode()
        recipe["recipe_digest"] = "sha256:" + sha256(canonical).hexdigest()
        raw = json.dumps(recipe)
        self.recipe.write_text(raw)
        self.recipe.chmod(0o600)
        return raw

    def test_default_renders_asr_and_preserves_shared_settlement(self) -> None:
        self.render()

        api = self.rendered("api-env")
        self.assertEqual(api["SPEECHNEXUS_SPEECH_ENABLED"], "false")
        self.assertNotIn("SPEECHNEXUS_SPEECH_RECIPE_FILE", api)
        self.assertEqual(
            api["SPEECHNEXUS_SPEECH_SETTLEMENT_DATABASE_URL"],
            "postgresql://sn_speech_settlement:synthetic@postgres:5432/speech",
        )
        self.assertEqual(
            api["SPEECHNEXUS_TRANSCRIPTION_RECIPE_FILE"],
            "/run/speechnexus-private/transcription-recipe.json",
        )
        self.assertEqual(api["SPEECHNEXUS_JOB_DISPATCH_KINDS"], "asr")
        self.assertEqual(self.rendered("dispatch-env")["SPEECHNEXUS_JOB_DISPATCH_KINDS"], "asr")
        self.assertEqual(set(self.rendered("private-config")), {"transcription-recipe.json"})
        self.assertFalse(self.recipe.exists())

    def test_explicit_disable_ignores_an_existing_speech_recipe(self) -> None:
        self.versions.write_text("FILE_TTS_ENABLED=false\n")
        self.recipe.write_text(SPEECH_RECIPE_EXAMPLE.read_text())

        self.render()

        self.assertEqual(self.rendered("api-env")["SPEECHNEXUS_SPEECH_ENABLED"], "false")
        self.assertEqual(set(self.rendered("private-config")), {"transcription-recipe.json"})

    def test_opt_in_renders_private_recipe_and_both_dispatch_kinds(self) -> None:
        self.opt_in()
        asr_example = ROOT / "deploy/private/transcription-recipe.example.json"
        original_asr = "\n" + asr_example.read_text()
        (self.private / "transcription-recipe.json").write_text(original_asr)
        original_tts = self.write_recipe(self.private_recipe())

        self.render()

        api = self.rendered("api-env")
        self.assertEqual(api["SPEECHNEXUS_SPEECH_ENABLED"], "true")
        self.assertEqual(
            api["SPEECHNEXUS_SPEECH_RECIPE_FILE"], "/run/speechnexus-private/speech-recipe.json"
        )
        self.assertEqual(api["SPEECHNEXUS_JOB_DISPATCH_KINDS"], "asr,tts")
        self.assertEqual(self.rendered("dispatch-env")["SPEECHNEXUS_JOB_DISPATCH_KINDS"], "asr,tts")
        private = self.rendered("private-config")
        self.assertEqual(private["speech-recipe.json"], original_tts)
        self.assertEqual(private["transcription-recipe.json"], original_asr)

    def test_enabled_renderer_refuses_missing_or_malformed_private_recipe(self) -> None:
        self.opt_in()
        for invalid in (None, "{", "{}"):
            with self.subTest(invalid=invalid):
                if invalid is not None:
                    self.recipe.write_text(invalid)
                    self.recipe.chmod(0o600)
                with self.assertRaisesRegex(SystemExit, "speech-recipe.json"):
                    self.render()
                self.assertFalse(self.output.exists())

    def test_enabled_renderer_refuses_a_recipe_with_a_sample_identity(self) -> None:
        self.opt_in()
        recipe = self.private_recipe()
        recipe["stage"]["stage_id"] = "stage-tts-compose-example"
        self.write_recipe(recipe)

        with self.assertRaisesRegex(SystemExit, "speech-recipe.json.*example"):
            self.render()
        self.assertFalse(self.output.exists())

    def test_enabled_renderer_refuses_a_recipe_with_a_malformed_nested_value(self) -> None:
        self.opt_in()
        recipe = self.private_recipe()
        recipe["stage"]["minimum_slots"] = True
        self.write_recipe(recipe)

        with self.assertRaisesRegex(SystemExit, "speech-recipe.json.*stage.minimum_slots"):
            self.render()
        self.assertFalse(self.output.exists())

    def test_full_render_rejects_invalid_switch_or_missing_enabled_address(self) -> None:
        for flag, field in (("TRUE", "FILE_TTS_ENABLED"), ("true", "FILE_TTS_ENGINE_ADDRESS")):
            with self.subTest(flag=flag):
                self.versions.write_text(f"FILE_TTS_ENABLED={flag}\n")
                with self.assertRaisesRegex(SystemExit, field):
                    self.render()
                self.assertFalse(self.output.exists())

    def test_partial_topologies_render_only_existing_readiness_and_data_objects(self) -> None:
        self.opt_in()
        for topology, expected in (
            ("tunnel", {"readiness-env", "private-config"}),
            (
                "data-plane",
                {"readiness-env", "private-config", "postgres-credentials", "migrate-credentials"},
            ),
        ):
            with self.subTest(topology=topology):
                self.output = self.runtime / topology
                self.render(topology)
                self.assertEqual({path.stem for path in self.output.iterdir()}, expected)
                self.assertEqual(
                    set(self.rendered("private-config")), {"transcription-recipe.json"}
                )
                self.assertFalse(self.recipe.exists())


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


class RecipeStagingTests(unittest.TestCase):
    def test_api_stages_the_required_asr_recipe_and_an_optional_tts_recipe(self) -> None:
        api = deployment_text(ROOT / "deploy/cluster/app-plane/api.yaml", "api")
        command = re.search(
            r"(?ms)^        - name: stage-recipes\n.*?^            - -c\n"
            r"^            - (.*?)^          securityContext:",
            api,
        )
        assert command is not None
        shell = command[1]
        if shell.startswith("|\n"):
            shell = dedent(shell.removeprefix("|\n"))
        else:
            shell = " ".join(line.strip() for line in shell.splitlines())

        for include_tts in (False, True):
            with self.subTest(include_tts=include_tts), tempfile.TemporaryDirectory() as temp:
                src = Path(temp) / "source"
                dst = Path(temp) / "staged"
                src.mkdir()
                dst.mkdir()
                recipes = {"transcription-recipe.json": "asr\n"}
                if include_tts:
                    recipes["speech-recipe.json"] = "tts\n"
                    for name in (
                        "asr-recipe.json",
                        "tts-recipe.json",
                        "duplex-recipe.json",
                        "gateway-ca.pem",
                    ):
                        recipes["realtime-" + name] = "synthetic\n"
                for name, fixture in recipes.items():
                    (src / name).write_text(fixture)
                stage = shell.replace("/src/", f"{src}/").replace(
                    "/run/speechnexus-private/", f"{dst}/"
                )
                result = subprocess.run(["/bin/sh", "-c", stage], capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual({path.name: path.read_text() for path in dst.iterdir()}, recipes)
                self.assertTrue(all(path.stat().st_mode & 0o777 == 0o400 for path in dst.iterdir()))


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
        worker_pod = deployment_text(
            ROOT / "deploy/cluster/app-plane/workbench.yaml", "workbench-worker"
        )
        self.assertNotIn("hostNetwork", worker_pod)
        rt_pod = deployment_text(
            ROOT / "deploy/cluster/app-plane/realtime-gateway.yaml", "realtime-gateway"
        )
        self.assertNotIn("hostNetwork", rt_pod)


_FIXED_SECRET_SCHEMAS: dict[str, frozenset[str]] = {
    "postgres-credentials": frozenset({"POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB"}),
    "minio-credentials": frozenset({"MINIO_ROOT_USER", "MINIO_ROOT_PASSWORD"}),
    "migrate-credentials": frozenset({"SPEECHNEXUS_MIGRATION_DATABASE_URL"}),
    "role-admin-credentials": frozenset({"SPEECHNEXUS_ROLE_ADMIN_DATABASE_URL"}),
    "registration-credentials": frozenset({"SPEECHNEXUS_REGISTRATION_DATABASE_URL"}),
    "asset-inspector-token": frozenset({"SPEECHNEXUS_ASSET_INSPECTION_TOKEN"}),
    "lease-reconciler-env": frozenset(
        {"SPEECHNEXUS_QUARANTINE_RELEASE_DATABASE_URL", "SPEECHNEXUS_DATABASE_SCHEMA"}
    ),
    "workbench-migrate-env": frozenset(
        {
            "SPEECHNEXUS_MIGRATION_DATABASE_URL",
            "SPEECHNEXUS_WORKBENCH_DATABASE_SCHEMA",
            "SPEECHNEXUS_WORKBENCH_DATABASE_URL",
            "SPEECHNEXUS_WORKBENCH_CLEANUP_DATABASE_URL",
        }
    ),
}

_PRIVATE_CONFIG_KEYS: frozenset[str] = frozenset(
    {
        "transcription-recipe.json",
        "speech-recipe.json",
        "realtime-asr-recipe.json",
        "realtime-tts-recipe.json",
        "realtime-duplex-recipe.json",
        "realtime-gateway-ca.pem",
        "gateway-lane-catalog.json",
    }
)

_NARROW_SURFACE_SECRETS: dict[str, tuple[str, frozenset[str]]] = {
    "reconciler-env": ("reconciler_worker", frozenset()),
    "job-cancellation-env": ("job_cancellation", frozenset()),
    "admission-watch-env": ("admission_watch", frozenset({"SPEECHNEXUS_PROCESS_ROLE"})),
    "dispatch-env": (
        "job_dispatch",
        frozenset({"SPEECHNEXUS_PROCESS_ROLE", "SPEECHNEXUS_NODE_ID", "SPEECHNEXUS_INSTANCE_ID"}),
    ),
}

_BACKEND_ENV_SECRETS: frozenset[str] = frozenset(
    {
        "api-env",
        "realtime-gateway-env",
        "artifact-retention-env",
        "readiness-env",
        "runtime-check-env",
        "realtime-session-cleanup-env",
    }
)


def validate_rendered_secret_schema(name: str, values: dict[str, str]) -> list[str]:
    """Verify every rendered Secret key against its consuming service schema (WS-4 S2.3)."""
    from tests.ci.service_environment_keys import (
        BACKEND_ENVIRONMENT,
        BACKEND_PREFIX,
        WORKBENCH_PREFIX,
        WORKBENCH_REGISTRY,
        registered_planes,
        surface_keys,
    )

    surfaces = surface_keys()
    backend_keys = surfaces["backend"]
    backend_planes = registered_planes(BACKEND_ENVIRONMENT, "PLANES")
    workbench_keys = surfaces["workbench"]
    workbench_planes = registered_planes(*WORKBENCH_REGISTRY)
    keys = set(values)

    if name == "private-config":
        unknown = sorted(keys - _PRIVATE_CONFIG_KEYS)
        return [f"{name}: undeclared private file key(s): {unknown}"] if unknown else []
    if name in _FIXED_SECRET_SCHEMAS:
        expected = _FIXED_SECRET_SCHEMAS[name]
        if keys != expected:
            return [f"{name}: keys {sorted(keys)} != expected {sorted(expected)}"]
        return []
    if name == "workbench-api-env":
        bad = sorted(
            key for key in keys if not key.startswith(WORKBENCH_PREFIX) or key not in workbench_keys
        )
        return [f"{name}: undeclared workbench key(s): {bad}"] if bad else []
    if name == "workbench-migrate-env":
        bad = sorted(
            key
            for key in keys
            if key not in workbench_keys and not any(p.matches(key) for p in workbench_planes)
        )
        return [f"{name}: undeclared workbench migration key(s): {bad}"] if bad else []
    if name in _NARROW_SURFACE_SECRETS:
        surface_id, allowed_extras = _NARROW_SURFACE_SECRETS[name]
        allowed = surfaces[surface_id] | allowed_extras
        bad = sorted(
            key
            for key in keys
            if not key.startswith(BACKEND_PREFIX)
            or key not in allowed
            or (key not in backend_keys and not any(p.matches(key) for p in backend_planes))
        )
        return [f"{name}: undeclared {surface_id} key(s): {bad}"] if bad else []
    if name in _BACKEND_ENV_SECRETS:
        bad = sorted(
            key
            for key in keys
            if not key.startswith(BACKEND_PREFIX)
            or (key not in backend_keys and not any(p.matches(key) for p in backend_planes))
        )
        return [f"{name}: undeclared backend key(s): {bad}"] if bad else []
    return [f"{name}: unclassified rendered Secret object"]


class SecretKeySchemaConformanceTests(FileTtsRenderTests):
    """Every Secret rendered in tunnel / data-plane / in-cluster conforms to declared keys."""

    _CONFIGMAP_OBJECTS = frozenset(
        {
            "minio-init-script",
            "endpoint-generation-check-script",
            "workbench-startup-gate",
            "workbench-nginx-template",
            "realtime-session-cleanup",
            "workbench-realtime",
        }
    )

    def _assert_all_rendered_secrets_conform(self, directory: Path) -> set[str]:
        checked: set[str] = set()
        for manifest in sorted(directory.glob("*.yaml")):
            if manifest.stem in self._CONFIGMAP_OBJECTS:
                continue
            payload = cast(dict[str, str], json.loads(manifest.read_text()))
            problems = validate_rendered_secret_schema(manifest.stem, payload)
            self.assertEqual(problems, [], f"{manifest.stem} failed Secret schema check")
            checked.add(manifest.stem)
        self.assertTrue(checked, f"no Secrets checked in {directory}")
        return checked

    def test_every_topology_emits_only_declared_secret_keys(self) -> None:
        probe_dsn = CLUSTER_PG.replace("speechnexus:pw@", "sn_cancel_probe:pw@")
        with self.env_file.open("a") as handle:
            handle.write("SPEECHNEXUS_API_MUX_ROLE_PASSWORD=mux-synthetic\n")
            handle.write("SPEECHNEXUS_REALTIME_MUX_ROLE_PASSWORD=rt-mux-synthetic\n")
            handle.write("SPEECHNEXUS_RECONCILER_MUX_ROLE_PASSWORD=rec-mux-synthetic\n")
            handle.write("SPEECHNEXUS_ROLE_ADMIN_ROLE_PASSWORD=role-admin-synthetic\n")
            handle.write("SPEECHNEXUS_DB_POOL_MODE=multiplexed\n")
            handle.write(f"SPEECHNEXUS_READINESS_CANCELLATION_DSN={probe_dsn}\n")
        self.write_recipe(self.private_recipe())
        self.configure_realtime(**{REALTIME_GATEWAY_ORIGIN_KEY: ""})
        self.write_gateway_routes()
        with self.versions.open("a") as handle:
            handle.write(
                "FILE_TTS_ENABLED=true\n"
                "ENGINE_ADDRESS=10.20.30.40:18190\n"
                "FILE_TTS_ENGINE_ADDRESS=10.20.30.41:18290\n"
            )

        expected_minimum = {
            "tunnel": {"readiness-env", "private-config"},
            "data-plane": {
                "postgres-credentials",
                "migrate-credentials",
                "readiness-env",
                "private-config",
            },
            "in-cluster": {
                "postgres-credentials",
                "minio-credentials",
                "migrate-credentials",
                "role-admin-credentials",
                "reconciler-env",
                "api-env",
                "realtime-gateway-env",
                "dispatch-env",
                "lease-reconciler-env",
                "job-cancellation-env",
                "admission-watch-env",
                "artifact-retention-env",
                "readiness-env",
                "runtime-check-env",
                "realtime-session-cleanup-env",
                "workbench-api-env",
                "workbench-migrate-env",
                "private-config",
            },
        }
        for topology, minimum in expected_minimum.items():
            with self.subTest(topology=topology):
                self.output = self.runtime / f"schema-{topology}"
                self.render(topology)
                checked = self._assert_all_rendered_secrets_conform(self.output)
                self.assertTrue(minimum <= checked, (topology, minimum - checked))

    def test_injecting_an_undeclared_secret_key_turns_red_across_surfaces(self) -> None:
        self.render("in-cluster")
        cases = (
            ("api-env", "SPEECHNEXUS_UNDECLARED_SECRET_KNOB"),
            ("readiness-env", "SPEECHNEXUS_READINESS_BOGUS_URL"),
            ("dispatch-env", "SPEECHNEXUS_JOB_DISPATCH_BOGUS_LIMIT"),
            ("job-cancellation-env", "SPEECHNEXUS_JOB_CANCELLATION_BOGUS"),
            ("workbench-api-env", "SPEECHNEXUS_WORKBENCH_BOGUS_KEY"),
            ("workbench-api-env", "SPEECHNEXUS_DATABASE_URL"),
            ("postgres-credentials", "SPEECHNEXUS_EXTRA_CREDENTIAL"),
            ("private-config", "unexpected-secret.json"),
        )
        for secret_name, bogus_key in cases:
            with self.subTest(secret=secret_name, bogus_key=bogus_key):
                mutated = dict(self.rendered(secret_name))
                mutated[bogus_key] = "injected"
                problems = validate_rendered_secret_schema(secret_name, mutated)
                self.assertNotEqual(problems, [], f"{secret_name} silently accepted {bogus_key}")
                self.assertIn(bogus_key, problems[0])


if __name__ == "__main__":
    unittest.main()

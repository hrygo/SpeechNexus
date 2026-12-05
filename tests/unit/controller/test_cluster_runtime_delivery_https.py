"""Verify the optional cluster HTTPS proxy against the real controller entry point."""

from __future__ import annotations

import contextlib
import os
import shutil
import socket
import ssl
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from tests.support.runtime_controller_tls import tls_files

ROOT = Path(__file__).resolve().parents[3]
COMPUTE = ROOT / "deploy/cluster/compute"
OVERLAY = COMPUTE / "controller-https"
NODE = "node-megacube-1"
TOKEN = "synthetic-runtime-delivery-controller-token"
PATH = f"/internal/v1/nodes/{NODE}/instance-intents"


def _manifest(values: Path, mode: str) -> dict[tuple[str, str], dict[str, Any]]:
    result = subprocess.run(
        [
            sys.executable,
            str(COMPUTE / "render-controller.py"),
            "--mode",
            mode,
            "--node-id",
            NODE,
            "--node-name",
            "fixture-node",
            "--compute-values",
            str(values),
            "--proxy-image",
            "fixture/proxy:test",
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    return {
        (doc["kind"], doc["metadata"]["name"]): doc for doc in yaml.safe_load_all(result.stdout)
    }


@pytest.mark.skipif(shutil.which("kubectl") is None, reason="requires offline Kustomize renderer")
def test_runtime_delivery_https_is_opt_in_and_keeps_the_controller_identity(tmp_path: Path) -> None:
    values = tmp_path / "compute.env"
    values.write_text(f"COMPUTE_NODE_ID={NODE}\nCONTROLLER_IMAGE=fixture/controller:test\n")
    base = _manifest(values, "controller")
    enabled = _manifest(values, "https")
    deployment = enabled[("Deployment", "node-controller")]
    assert deployment["spec"]["replicas"] == 1
    assert deployment["spec"]["strategy"]["type"] == "Recreate"
    assert ("Service", "runtime-delivery-controller") not in base
    pod = deployment["spec"]["template"]["spec"]
    assert pod["hostNetwork"] is True
    assert pod["automountServiceAccountToken"] is False
    controller, proxy = pod["containers"]
    if controller["name"] != "controller":
        controller, proxy = proxy, controller
    assert controller["name"] == "controller"
    assert proxy["name"] == "runtime-delivery-tls"
    env = {item["name"]: item for item in controller["env"]}
    assert env["SPEECHNEXUS_CONTROLLER_HOST"]["value"] == "127.0.0.1"
    assert env["SPEECHNEXUS_CONTROLLER_PORT"]["value"] == "8022"
    assert env["SPEECHNEXUS_CONTROLLER_KUBERNETES_NODE_NAME"]["valueFrom"]["fieldRef"] == {
        "fieldPath": "spec.nodeName"
    }
    assert env["SPEECHNEXUS_CONTROLLER_ENGINE_AUTH_ROOT_KEY"]["valueFrom"]["secretKeyRef"] == {
        "name": "controller-engine-auth-root",
        "key": "root-key",
        "optional": True,
    }
    assert proxy["env"] == [
        {"name": "CONTROLLER_TLS_POD_IP", "valueFrom": {"fieldRef": {"fieldPath": "status.podIP"}}}
    ]
    assert proxy["securityContext"]["runAsNonRoot"] is True
    assert proxy["securityContext"]["allowPrivilegeEscalation"] is False
    assert proxy["securityContext"]["readOnlyRootFilesystem"] is True
    assert proxy["securityContext"]["capabilities"]["drop"] == ["ALL"]
    volume = {entry["name"]: entry for entry in pod["volumes"]}
    credentials = volume["controller-api-credentials"]["projected"]["sources"]
    assert credentials[0]["serviceAccountToken"] == {"path": "token", "expirationSeconds": 3607}
    assert credentials[1]["configMap"]["name"] == "kube-root-ca.crt"
    assert {
        "name": "controller-api-credentials",
        "mountPath": "/var/run/secrets/kubernetes.io/serviceaccount",
        "readOnly": True,
    } in controller["volumeMounts"]
    assert "controller-api-credentials" not in {it["name"] for it in proxy["volumeMounts"]}
    assert "controller-runtime-delivery-tls" not in {
        it["name"] for it in controller["volumeMounts"]
    }
    assert volume["controller-runtime-delivery-tls"]["secret"]["secretName"] == (
        "controller-runtime-delivery-tls"
    )
    assert volume["controller-runtime-delivery-tls"]["secret"].get("optional", False) is False
    config_name = volume["controller-runtime-delivery-proxy"]["configMap"]["name"]
    config = enabled[("ConfigMap", config_name)]["data"]
    assert config == {
        name: (OVERLAY / name).read_text() for name in ("nginx.conf.template", "start.sh")
    }
    service = enabled[("Service", "runtime-delivery-controller")]["spec"]
    assert service["type"] == "ClusterIP"
    assert service["ports"] == [
        {"name": "delivery-https", "port": 18443, "targetPort": "delivery-https"}
    ]
    labels = deployment["spec"]["template"]["metadata"]["labels"]
    assert all(labels[key] == value for key, value in service["selector"].items())
    assert service["selector"]["speechnexus.io/runtime-delivery-https"] == "true"


@pytest.mark.parametrize("address", ["", "0.0.0.0", "127.0.0.1", "8.8.8.8", "192.168.0.2;bad"])
def test_proxy_startup_refuses_a_non_private_listener(address: str) -> None:
    result = subprocess.run(
        ["/bin/sh", str(OVERLAY / "start.sh")],
        env={"PATH": os.defpath, "CONTROLLER_TLS_POD_IP": address},
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    assert result.returncode != 0
    assert "requires a private host-network Pod IP" in result.stderr


def _port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


@contextlib.contextmanager
def _listen(
    command: list[str], *, directory: Path, env: dict[str, str], port: int
) -> Iterator[None]:
    with subprocess.Popen(
        command, cwd=directory, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
    ) as process:
        try:
            deadline = time.monotonic() + 8
            while process.poll() is None and time.monotonic() < deadline:
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                        break
                except OSError:
                    time.sleep(0.02)
            else:
                assert process.stderr is not None
                if process.poll() is None:
                    pytest.fail("listener did not bind within eight seconds")
                pytest.fail(process.stderr.read().decode(errors="replace"))
            yield
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


@pytest.mark.skipif(
    not shutil.which("nginx") or not shutil.which("openssl"),
    reason="requires native Nginx and TLS tools",
)
def test_proxy_enforces_ip_san_and_preserves_controller_authentication(tmp_path: Path) -> None:
    certificate = tls_files(tmp_path / "pki")
    upstream_port, proxy_port = _port(), _port()
    config = tmp_path / "nginx.conf"
    config.write_text(
        (OVERLAY / "nginx.conf.template")
        .read_text()
        .replace("/tmp/controller-", f"{tmp_path}/controller-")
        .replace("@CONTROLLER_TLS_LISTEN@", "127.0.0.1")
        .replace(":18443 ssl;", f":{proxy_port} ssl;")
        .replace("127.0.0.1:8022", f"127.0.0.1:{upstream_port}")
        .replace("/run/speechnexus-tls/tls.crt", str(certificate.certificate))
        .replace("/run/speechnexus-tls/tls.key", str(certificate.key)),
        encoding="utf-8",
    )
    env = {
        "PATH": os.defpath,
        "SPEECHNEXUS_CONTROLLER_ENVIRONMENT": "production",
        "SPEECHNEXUS_CONTROLLER_NODE_ID": NODE,
        "SPEECHNEXUS_CONTROLLER_HOST": "127.0.0.1",
        "SPEECHNEXUS_CONTROLLER_PORT": str(upstream_port),
        "SPEECHNEXUS_CONTROLLER_COMPONENT_TOKEN": TOKEN,
        "SPEECHNEXUS_CONTROLLER_APPROVED_TEMPLATES_FILE": str(COMPUTE / "approved-templates.json"),
        "SPEECHNEXUS_CONTROLLER_INTENT_STORE_PATH": str(tmp_path / "intents.sqlite3"),
        "SPEECHNEXUS_CONTROLLER_DOCKER_SOCKET_PATH": str(tmp_path / "unavailable.sock"),
        "SPEECHNEXUS_CONTROLLER_LOCAL_OBSERVER_ENABLED": "false",
    }
    controller = str(Path(sys.executable).parent / "speechnexus-node-controller")
    nginx = shutil.which("nginx")
    assert nginx is not None
    with (
        _listen([controller], directory=tmp_path, env=env, port=upstream_port),
        _listen(
            [nginx, "-c", str(config), "-g", "daemon off;"],
            directory=tmp_path,
            env={"PATH": os.defpath},
            port=proxy_port,
        ),
        httpx.Client(
            base_url=f"https://127.0.0.1:{proxy_port}",
            verify=certificate.client_context(),
            trust_env=False,
        ) as client,
    ):
        assert client.get(f"{PATH}/missing").status_code == 401
        bad_auth = {"Authorization": "Bearer synthetic-wrong-component-token"}
        assert client.post(PATH, headers=bad_auth, json={}).status_code == 401
        authorized = {"Authorization": f"Bearer {TOKEN}"}
        assert client.get(f"{PATH}/missing", headers=authorized).json()["error"]["code"] == (
            "runtime_intent_not_found"
        )
        observation = client.get(f"{PATH}/missing/qualification-observation", headers=authorized)
        assert observation.status_code == 404
        assert observation.json()["error"]["code"] == "runtime_intent_not_found"
        continuity_path = f"{PATH}/missing/continuity-observation"
        assert client.get(continuity_path, headers=bad_auth).status_code == 401
        continuity = client.get(continuity_path, headers=authorized)
        assert continuity.status_code == 404
        assert continuity.json()["error"]["code"] == "runtime_intent_not_found"
        instance = f"/internal/v1/nodes/{NODE}/instances/instance-missing"
        verified_stop = f"{instance}/generations/1/verified-stop"
        assert client.get(verified_stop, headers=bad_auth).status_code == 401
        missing = client.get(
            verified_stop, headers={**authorized, "X-Request-ID": "verified-stop-proxy"}
        )
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "runtime_intent_not_found"
        assert missing.headers["X-Request-ID"] == "verified-stop-proxy"
        for method in ("HEAD", "POST"):
            denied = client.request(method, verified_stop, headers=authorized)
            assert denied.status_code == 405
            assert "X-Request-ID" not in denied.headers
        assert client.get(f"{instance}/head", headers=authorized).status_code == 404
        assert client.post(PATH, headers=authorized, json={}).status_code == 422
        assert client.get("/healthz", headers=authorized).status_code == 404
        for context, identity in (
            (ssl.create_default_context(), "127.0.0.1"),
            (certificate.client_context(), "127.0.0.2"),
        ):
            with (
                socket.create_connection(("127.0.0.1", proxy_port), timeout=2) as stream,
                pytest.raises(ssl.SSLCertVerificationError),
            ):
                context.wrap_socket(stream, server_hostname=identity)

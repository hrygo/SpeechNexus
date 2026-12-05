"""Exercise the private TLS listener and route allowlist of the Gateway proxy."""

from __future__ import annotations

import json
import os
import shutil
import socket
import ssl
import subprocess
import tempfile
import time
import unittest
from http.client import HTTPSConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

ROOT = Path(__file__).resolve().parents[2]
ENTRYPOINT = ROOT / "deploy/cluster/compute/gateway-realtime-https/start.sh"
TEMPLATE = ENTRYPOINT.with_name("nginx.conf.template")
BIND_IP = "GATEWAY_REALTIME_TLS_BIND_IP"
RECOVERY_ACCEPT = "application/vnd.speechnexus.execution-recovery.v1+json"
NGINX = shutil.which("nginx")
OPENSSL = shutil.which("openssl")


class ComputeRealtimeTLSBindTests(unittest.TestCase):
    def start(self, address: str | None) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as temporary:
            nginx = Path(temporary) / "nginx"
            nginx.write_text('#!/bin/sh\ncat "$2"\n', encoding="utf-8")
            nginx.chmod(0o700)
            env = {"PATH": f"{temporary}:{os.defpath}", "TMPDIR": temporary}
            if address is not None:
                env[BIND_IP] = address
            return subprocess.run(
                ["sh", str(ENTRYPOINT)], capture_output=True, text=True, env=env, check=False
            )

    def test_renders_the_selected_private_ipv4_listener(self) -> None:
        for address in ("10.2.3.4", "172.16.2.3", "172.31.2.3", "192.168.2.3"):
            with self.subTest(address=address):
                result = self.start(address)
                self.assertEqual(result.returncode, 0, result.stderr)
                listeners = [
                    line.strip() for line in result.stdout.splitlines() if "listen " in line
                ]
                self.assertEqual(listeners, [f"listen {address}:18444 ssl;"])

    def test_refuses_missing_wildcard_public_and_malformed_addresses(self) -> None:
        for address in (
            None,
            "",
            "0.0.0.0",
            "::",
            "127.0.0.1",
            "172.15.2.3",
            "172.32.2.3",
            "192.0.2.1",
            "10.2.3.256",
            "10.2.3.04",
            "10.2.3",
            "10.2.3.4\n0.0.0.0",
            "10.2.3.4;",
        ):
            with self.subTest(address=address):
                result = self.start(address)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(BIND_IP, result.stderr)
                self.assertEqual(result.stdout, "")


class _EchoGateway(BaseHTTPRequestHandler):
    def echo(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        encoded = json.dumps(
            {
                "method": self.command,
                "path": self.path,
                "headers": {name.lower(): value for name, value in self.headers.items()},
                "body": body.decode(),
            }
        ).encode()
        self.send_response_only(200)
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    do_GET = echo  # noqa: N815 - BaseHTTPRequestHandler dispatch hook
    do_POST = echo  # noqa: N815 - BaseHTTPRequestHandler dispatch hook


@unittest.skipUnless(NGINX and OPENSSL, "the loopback TLS probe requires nginx and openssl")
class ComputeRealtimeTLSRecoveryTests(unittest.TestCase):
    def test_recovery_routes_forward_only_the_private_http_contract(self) -> None:
        assert NGINX is not None and OPENSSL is not None
        temporary = Path(self.enterContext(tempfile.TemporaryDirectory()))
        upstream = self.enterContext(HTTPServer(("127.0.0.1", 0), _EchoGateway))
        Thread(target=upstream.serve_forever, daemon=True).start()
        self.addCleanup(upstream.shutdown)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            proxy_port = listener.getsockname()[1]

        certificate, key = temporary / "tls.crt", temporary / "tls.key"
        subprocess.run(
            [
                OPENSSL,
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=127.0.0.1",
                "-addext",
                "subjectAltName=IP:127.0.0.1",
                "-keyout",
                str(key),
                "-out",
                str(certificate),
            ],
            check=True,
            capture_output=True,
            timeout=10,
        )
        context = ssl.create_default_context(cafile=str(certificate))
        config = temporary / "nginx.conf"
        config.write_text(
            TEMPLATE.read_text()
            .replace("@GATEWAY_REALTIME_TLS_BIND_IP@:18444", f"127.0.0.1:{proxy_port}")
            .replace("127.0.0.1:8010", f"127.0.0.1:{upstream.server_port}")
            .replace("/tmp/gateway-", str(temporary / "gateway-"))
            .replace("/run/speechnexus-tls/tls.crt", str(certificate))
            .replace("/run/speechnexus-tls/tls.key", str(key))
        )
        log = self.enterContext((temporary / "nginx.log").open("w"))
        process = subprocess.Popen(
            [NGINX, "-p", str(temporary), "-c", str(config), "-g", "daemon off;"],
            stdout=subprocess.DEVNULL,
            stderr=log,
        )
        self.addCleanup(process.wait, timeout=5)
        self.addCleanup(process.terminate)
        deadline = time.monotonic() + 5
        while True:
            self.assertIsNone(process.poll(), (temporary / "nginx.log").read_text())
            try:
                with socket.create_connection(("127.0.0.1", proxy_port), timeout=0.2):
                    break
            except ConnectionRefusedError:
                self.assertLess(time.monotonic(), deadline, "nginx failed to accept connections")
                time.sleep(0.02)

        base = "/internal/v1/executions"
        intent = "submit-example-1"
        realtime = f"{base}/realtime"
        recovery = f"{realtime}/{intent}/recovery"
        abort = f"{realtime}/{intent}/abort-intents"
        readiness = "/internal/v1/realtime-readiness-observation"
        tts_ready = f"{readiness}/tts-realtime"
        asr_ready = f"{readiness}/asr-realtime"
        tts_evidence = "/internal/v1/tts-configuration-evidence"
        pcm_evidence = f"{tts_evidence}?pool_id=tts-realtime"
        for method, path, headers, expected, proto in (
            ("GET", recovery, {"Accept": RECOVERY_ACCEPT}, 200, "https"),
            ("POST", abort, {}, 200, "https"),
            ("POST", recovery, {"Accept": RECOVERY_ACCEPT}, 404, None),
            ("GET", abort, {"Accept": RECOVERY_ACCEPT}, 404, None),
            ("GET", recovery, {}, 404, None),
            ("GET", recovery, {"Accept": "application/json"}, 404, None),
            ("GET", recovery, {"Accept": f"{RECOVERY_ACCEPT}, */*"}, 404, None),
            ("GET", recovery + "?x=1", {"Accept": RECOVERY_ACCEPT}, 404, None),
            ("POST", abort.replace("/submit", "/%73ubmit"), {}, 404, None),
            ("GET", tts_ready, {}, 200, None),
            ("GET", f"{tts_ready}?instance_id=instance-tts-vivian-shared", {}, 200, None),
            ("GET", f"{asr_ready}?instance_id=instance%3Aasr-review", {}, 200, None),
            ("GET", f"{tts_ready}?instance_id=one&instance_id=two", {}, 404, None),
            ("GET", f"{tts_ready}?instance_id=one&extra=two", {}, 404, None),
            ("GET", f"{tts_ready}?instance_id=one%2Ftwo", {}, 404, None),
            ("GET", f"{readiness}/%74ts-realtime?instance_id=instance-one", {}, 404, None),
            ("GET", pcm_evidence, {}, 200, None),
            ("GET", tts_evidence, {}, 404, None),
            ("GET", f"{tts_evidence}?pool_id=tts-batch", {}, 404, None),
            ("GET", f"{pcm_evidence}&pool_id=tts-batch", {}, 404, None),
            (
                "GET",
                pcm_evidence.replace("/tts-configuration", "/%74ts-configuration"),
                {},
                404,
                None,
            ),
            ("GET", pcm_evidence, {"Upgrade": "websocket"}, 400, None),
            ("POST", pcm_evidence, {}, 404, None),
            ("GET", recovery, {"Accept": RECOVERY_ACCEPT, "Upgrade": "websocket"}, 400, None),
            ("POST", abort, {"Upgrade": "websocket"}, 400, None),
            ("GET", f"{base}/{intent}", {"Accept": RECOVERY_ACCEPT}, 404, None),
            ("POST", f"{base}/{intent}/abort-intents", {}, 404, None),
            ("POST", f"{base}/submit", {}, 404, None),
            ("POST", f"{realtime}/prepare", {}, 200, None),
            (
                "GET",
                f"{realtime}/stream",
                {"Upgrade": "websocket", "Connection": "upgrade"},
                200,
                "https",
            ),
        ):
            with self.subTest(method=method, path=path, headers=headers):
                connection = HTTPSConnection("127.0.0.1", proxy_port, context=context, timeout=2)
                body = "{}" if method == "POST" else None
                try:
                    connection.request(
                        method,
                        path,
                        body=body,
                        headers={
                            "Authorization": "Bearer synthetic-component",
                            "X-Forwarded-Proto": "http",
                            "X-Forwarded-For": "192.0.2.1",
                            "Forwarded": "for=192.0.2.1;proto=http",
                            **headers,
                        },
                    )
                    response = connection.getresponse()
                    response_body = response.read()
                finally:
                    connection.close()
                self.assertEqual(response.status, expected)
                if expected != 200:
                    continue
                echo = json.loads(response_body)
                self.assertEqual(
                    (echo["method"], echo["path"], echo["body"]), (method, path, body or "")
                )
                forwarded = echo["headers"]
                self.assertEqual(forwarded["host"], "execution_gateway")
                self.assertEqual(forwarded["authorization"], "Bearer synthetic-component")
                self.assertEqual(forwarded.get("accept"), headers.get("Accept"))
                self.assertEqual(forwarded.get("x-forwarded-proto"), proto)
                self.assertEqual(forwarded.get("upgrade"), headers.get("Upgrade"))
                self.assertEqual(forwarded.get("connection"), headers.get("Connection"))
                self.assertNotIn("x-forwarded-for", forwarded)
                self.assertNotIn("forwarded", forwarded)

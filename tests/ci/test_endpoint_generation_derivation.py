"""The gateway endpoint's generation comes from the ledger, not from an operator (#1291).

``gateway-file-asr-endpoint.json`` names the ``(instance_id, instance_generation)``
the execution gateway submits to. That generation is a coordination fact:
``runtime_instance_heads.current_generation`` advances when the controller prepares a
new generation, so a number typed into the file is wrong on the next generation and
wrong silently -- submits are refused with ``stale_instance_generation`` while the
read side still reports a valid receipt (#1253/#1286 spent a round on exactly that).

These tests pin the derivation and, as the counterexample, the drift check: when the
ledger's generation changes the rendered file must follow, and a file that kept the
old literal must fail ``--check``. Batch cases use a stubbed ledger read. Realtime
cases run the actual read query against an in-memory relational ledger fixture.

Mutations that must turn this red:

- hard-coding the generation in ``with_generation`` (the counterexample test then
  renders 1 instead of the ledger's 7);
- deleting the ``--check`` comparison, or making it always agree;
- falling back to a default generation when the ledger has no head row, which would
  point the gateway at a generation nobody prepared;
- deriving anything beyond ``instance_generation`` -- the address, port and binding
  revision are operator inputs, and a re-render that moved them would re-point the
  gateway as a side effect.

The lane runs ``unittest`` with no third-party test dependency, so the temporary
directory and the environment overrides are explicit.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Protocol, cast
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "deploy/cluster/render-endpoint.py"

DOCUMENT: dict[str, Any] = {
    "protocol": "vllm_api_key_v1",
    "target": {
        "host_node_id": "node-local-1",
        "gateway_id": "gateway-1",
        "pool_id": "asr-batch",
        "instance_id": "instance-asr-1",
        "instance_generation": 1,
        "binding_revision_id": "binding-revision-compose-example",
    },
    "address": "10.0.0.10",
    "port": 18100,
    "served_model": "asr-compose-example",
    "bearer_token": "0" * 64,
}
GENERATION_INPUT = {key: value for key, value in DOCUMENT.items() if key != "bearer_token"}


class Renderer(Protocol):
    class LedgerError(RuntimeError): ...

    def generation_from_head(self, head: dict[str, Any] | None) -> int: ...

    def with_generation(self, document: dict[str, Any], generation: int) -> dict[str, Any]: ...

    def disagreements(self, document: dict[str, Any], generation: int) -> list[str]: ...


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


RENDERER = cast(Renderer, _load("render_endpoint"))


class DerivationTests(unittest.TestCase):
    def test_the_rendered_generation_is_the_ledger_s(self) -> None:
        rendered = RENDERER.with_generation(GENERATION_INPUT, 7)
        self.assertEqual(rendered["target"]["instance_generation"], 7)
        # The counterexample: a constant writer would have produced 1 here, and the
        # disagreement is exactly what ``--check`` reports.
        self.assertTrue(RENDERER.disagreements(DOCUMENT, 7), "a stale literal must disagree")

    def test_only_the_generation_is_derived(self) -> None:
        rendered = RENDERER.with_generation(GENERATION_INPUT, 7)
        untouched = {key: value for key, value in GENERATION_INPUT.items() if key != "target"}
        self.assertEqual(
            {key: value for key, value in rendered.items() if key != "target"}, untouched
        )
        for key, value in DOCUMENT["target"].items():
            if key == "instance_generation":
                continue
            self.assertEqual(rendered["target"][key], value, key)
        self.assertEqual(DOCUMENT["target"]["instance_generation"], 1)

    def test_agreement_is_quiet(self) -> None:
        self.assertEqual(
            RENDERER.disagreements(RENDERER.with_generation(GENERATION_INPUT, 3), 3), []
        )

    def test_an_absent_head_row_refuses_instead_of_defaulting(self) -> None:
        for head in (None, {"current_generation": None}, {"current_generation": 0}):
            with self.subTest(head=head), self.assertRaises(RENDERER.LedgerError):
                RENDERER.generation_from_head(head)

    def test_the_document_without_a_target_is_refused(self) -> None:
        with self.assertRaises(RENDERER.LedgerError):
            RENDERER.with_generation({"protocol": "vllm_api_key_v1"}, 2)
        self.assertTrue(RENDERER.disagreements({"protocol": "vllm_api_key_v1"}, 2))


class CommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.endpoint = Path(self._directory.name) / "gateway-file-asr-endpoint.json"
        self.endpoint.write_text(json.dumps(DOCUMENT, indent=2) + "\n", encoding="utf-8")
        self._environment = dict(os.environ)
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        os.environ.clear()
        os.environ.update(self._environment)

    def test_check_mode_reads_the_ledger_and_never_writes(self) -> None:
        cli = _load("render_endpoint_cli")
        calls: list[dict[str, Any]] = []

        def fake_ledger(**kwargs: Any) -> int:
            calls.append(kwargs)
            return 9

        cli.read_ledger_generation = fake_ledger
        os.environ["SPEECHNEXUS_DATABASE_URL"] = "postgresql://sn_readiness:pw@postgres:5432/db"
        os.environ["SPEECHNEXUS_DATABASE_SCHEMA"] = "speech"
        # The file still says 1 while the ledger says 9: the check fails and the file
        # is byte-identical afterwards, because answering is not writing.
        original = self.endpoint.read_bytes()
        self.assertEqual(cli.main(["--file", str(self.endpoint), "--check"]), 1)
        self.assertEqual(self.endpoint.read_bytes(), original)
        self.assertTrue(calls)
        self.assertEqual(calls[0]["instance_id"], "instance-asr-1")
        self.assertEqual(calls[0]["schema"], "speech")

        report_output = io.StringIO()
        with redirect_stdout(report_output):
            self.assertEqual(cli.main(["--file", str(self.endpoint), "--check", "--json"]), 1)
        error_output = io.StringIO()
        with redirect_stderr(error_output):
            self.assertEqual(cli.main(["--file", str(self.endpoint)]), 1)
        self.assertIn("credential-free", error_output.getvalue())
        self.assertNotIn(DOCUMENT["bearer_token"], error_output.getvalue())
        self.assertEqual(self.endpoint.read_bytes(), original)
        self.assertIn("credential-free", json.loads(report_output.getvalue())["repair"])

        source = self.endpoint.with_name("gateway-file-asr-input.json")
        source.write_text(json.dumps(GENERATION_INPUT), encoding="utf-8")
        self.assertEqual(cli.main(["--file", str(source)]), 0)
        self.assertEqual(
            json.loads(source.read_bytes()),
            {
                **GENERATION_INPUT,
                "target": {**GENERATION_INPUT["target"], "instance_generation": 9},
            },
        )
        self.assertEqual(cli.main(["--file", str(source), "--check"]), 0)

    def test_a_missing_dsn_is_a_usage_error(self) -> None:
        cli = _load("render_endpoint_cli_dsn")
        os.environ.pop("SPEECHNEXUS_DATABASE_URL", None)
        self.assertEqual(cli.main(["--file", str(self.endpoint)]), 2)


class RealtimeCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.endpoint = Path(directory.name) / "gateway-realtime-endpoint.json"
        self.cli = _load("render_realtime_endpoint_cli")
        self.database = sqlite3.connect(":memory:")
        self.addCleanup(self.database.close)
        self.database.row_factory = lambda cursor, row: dict(
            zip((column[0] for column in cursor.description), row, strict=True)
        )
        self.database.create_function("set_config", 3, lambda *_: None)
        self.database.executescript("""
            CREATE TABLE runtime_instance_heads (
                instance_id TEXT PRIMARY KEY, current_generation INTEGER NOT NULL
            );
            CREATE TABLE engine_instances (
                instance_id TEXT NOT NULL, instance_generation INTEGER NOT NULL,
                host_node_id TEXT NOT NULL, gateway_id TEXT NOT NULL, pool_id TEXT NOT NULL,
                binding_revision_id TEXT NOT NULL, PRIMARY KEY (instance_id, instance_generation)
            );
            INSERT INTO runtime_instance_heads VALUES ('pinned', 7), ('other', 7);
        """)

    def execute(self, sql: str, parameters: tuple[object, ...]) -> sqlite3.Cursor:
        return self.database.execute(sql.replace("%s", "?"), parameters)

    def run_cli(self, *args: str, error: Exception | None = None) -> tuple[int, str]:
        def connect(*_: object, **__: object) -> Any:
            if error is not None:
                raise error
            return nullcontext(self)

        driver = SimpleNamespace(connect=connect, rows=SimpleNamespace(dict_row=object()))
        output = io.StringIO()
        with (
            patch.dict(sys.modules, psycopg=driver),
            redirect_stderr(output),
            redirect_stdout(output),
        ):
            code = self.cli.main(
                ["--file", str(self.endpoint), "--database-url", "synthetic-dsn", *args]
            )
        return code, output.getvalue()

    def descriptor(self, pool: str, *, generation: int = 7) -> dict[str, Any]:
        self.database.execute("DELETE FROM engine_instances")
        self.database.executemany(
            "INSERT INTO engine_instances VALUES (?, ?, ?, ?, ?, ?)",
            (
                ("pinned", 6, "node", "retired-gateway", pool, "old-binding"),
                ("pinned", 7, "node", "new-gateway", pool, "new-binding"),
                ("other", 7, "node", "retired-gateway", pool, "old-binding"),
            ),
        )
        return {
            "protocol": "vllm_api_key_v1",
            "target": {
                "instance_id": "pinned",
                "instance_generation": generation,
                "host_node_id": "node",
                "gateway_id": "new-gateway",
                "pool_id": pool,
                "binding_revision_id": "new-binding",
            },
            "address": "10.0.0.10",
            "port": 18100,
            "served_model": "synthetic-model",
        }

    def write(self, document: dict[str, Any]) -> bytes:
        payload = json.dumps(document).encode()
        self.endpoint.write_bytes(payload)
        return payload

    def test_check_matches_exact_head_in_both_realtime_pools(self) -> None:
        for pool in ("asr-realtime", "tts-realtime"):
            with self.subTest(pool=pool):
                document = self.descriptor(pool)
                document["bearer_token"] = "synthetic-generation-credential"
                original = self.write(document)
                self.assertEqual(self.run_cli("--check")[0], 0)
                self.assertEqual(self.endpoint.read_bytes(), original)

    def test_same_node_and_pool_cannot_substitute_another_instance_or_old_gateway(self) -> None:
        for field, value in (
            ("host_node_id", "different-node"),
            ("gateway_id", "retired-gateway"),
            ("pool_id", "tts-realtime"),
            ("binding_revision_id", "old-binding"),
        ):
            with self.subTest(field=field):
                document = self.descriptor("asr-realtime")
                document["target"][field] = value
                original = self.write(document)
                code, output = self.run_cli("--check")
                self.assertEqual(code, 1)
                self.assertIn(field, output)
                self.assertEqual(self.run_cli()[0], 1)
                self.assertEqual(self.endpoint.read_bytes(), original)

    def test_check_refuses_missing_head_even_when_historical_engine_rows_exist(self) -> None:
        original = self.write(self.descriptor("asr-realtime"))
        self.database.execute("DELETE FROM runtime_instance_heads WHERE instance_id = 'pinned'")
        code, output = self.run_cli("--check")
        self.assertEqual(code, 1)
        self.assertIn("no head row", output)
        self.assertEqual(self.endpoint.read_bytes(), original)

    def test_stale_realtime_descriptor_requires_rederived_credentials(self) -> None:
        document = self.descriptor("tts-realtime", generation=6)
        document["bearer_token"] = "synthetic-old-credential"
        original = self.write(document)
        check_code, report_json = self.run_cli("--check", "--json")
        self.assertEqual(check_code, 1)
        report = json.loads(report_json)
        self.assertEqual((report["file_generation"], report["ledger_generation"]), (6, 7))
        self.assertIn("credential-free", report["repair"])
        self.assertNotIn(document["bearer_token"], report_json)
        code, output = self.run_cli()
        self.assertEqual(code, 1)
        self.assertIn("credential", output)
        self.assertNotIn(document["bearer_token"], output)
        self.assertEqual(self.endpoint.read_bytes(), original)

    def test_repair_updates_only_generation_in_credential_free_input(self) -> None:
        document = self.descriptor("asr-realtime", generation=6)
        original = self.write(document)
        self.assertEqual(self.run_cli("--check")[0], 1)
        self.assertEqual(self.endpoint.read_bytes(), original)
        self.assertEqual(self.run_cli()[0], 0)
        document["target"]["instance_generation"] = 7
        self.assertEqual(json.loads(self.endpoint.read_bytes()), document)

    def test_database_driver_error_does_not_disclose_connection_input(self) -> None:
        original = self.write(self.descriptor("asr-realtime"))
        code, output = self.run_cli("--check", error=RuntimeError("synthetic-dsn"))
        self.assertEqual(code, 1)
        self.assertIn("ledger is unreadable", output)
        self.assertNotIn("synthetic-dsn", output)
        self.assertEqual(self.endpoint.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()

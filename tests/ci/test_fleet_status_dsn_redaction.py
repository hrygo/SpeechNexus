"""Verify scripts/dev-env/fleet-status.sh never leaks DSN credentials on connection failure."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FLEET_STATUS = ROOT / "scripts/dev-env/fleet-status.sh"

DSN_CASES: tuple[tuple[str, str, str], ...] = (
    (
        "URI userinfo password",
        "postgresql://synthetic-user:synthetic-userinfo-password-314@127.0.0.1:1/none",
        "synthetic-userinfo-password-314",
    ),
    (
        "URI query password",
        "postgresql://nobody@127.0.0.1:1/none?password=synthetic-query-password-314",
        "synthetic-query-password-314",
    ),
    (
        "keyword DSN password",
        "host=127.0.0.1 port=1 dbname=none user=nobody password=synthetic-keyword-password-314",
        "synthetic-keyword-password-314",
    ),
)


class FleetStatusDsnRedactionTests(unittest.TestCase):
    def _run_with_stub_psql(
        self,
        script: Path,
        args: list[str],
        *,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_psql = tmp_path / "psql"
            fake_psql.write_text(
                '#!/usr/bin/env bash\necho "psql stub args: $*" >&2\nexit 2\n',
                encoding="utf-8",
            )
            fake_psql.chmod(0o755)
            env = {
                **os.environ,
                "PATH": f"{tmp_path}:{os.environ.get('PATH', '')}",
            }
            if extra_env:
                env.update(extra_env)
            return subprocess.run(
                ["bash", str(script), *args],
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )

    def test_cli_db_flag_redacts_all_dsn_password_forms(self) -> None:
        for label, dsn, secret in DSN_CASES:
            with self.subTest(label=label):
                proc = self._run_with_stub_psql(FLEET_STATUS, ["--db", dsn])
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertNotIn(secret, proc.stdout)
                self.assertNotIn(secret, proc.stderr)
                self.assertIn(
                    "fleet-status: cannot query database",
                    proc.stderr.splitlines(),
                )

    def test_env_dsn_redacts_password_on_failure(self) -> None:
        _, dsn, secret = DSN_CASES[0]
        proc = self._run_with_stub_psql(
            FLEET_STATUS,
            [],
            extra_env={"PAPERCLIP_DATABASE_URL": dsn},
        )
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertNotIn(secret, proc.stdout)
        self.assertNotIn(secret, proc.stderr)
        self.assertIn(
            "fleet-status: cannot query database",
            proc.stderr.splitlines(),
        )


if __name__ == "__main__":
    unittest.main()

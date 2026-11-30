"""未传 ``--profiles`` 时也必须跑出与 CI 相同的判定。

``check-portable-sql.py`` 把 425 条已登记制品(迁移执行的 DDL 与部署期 GRANT)单独计入
``profile-ddl``,但登记表曾经是**可选参数**:照脚本自己 docstring 里的用法跑,那 425 条会被算成
业务 DML,输出 ``new=425 RESULT FAIL``。一个人照着文档跑一次,就会得出「仓库回归了」的结论,
下一次改动很可能去动基线——而基线动一次,真正的回归就被埋了。

判据不是「命令行里有没有这个参数」,而是「默认路径是否等于登记表」:这里直接调用同一个 ``main``,
一次不传 ``--profiles``、一次传一个空登记表,前者必须 OK、后者必须红。参数默认值被删掉时第一步就红。
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[2]
CHECKER = ROOT / "scripts/dev-env/check-portable-sql.py"
BASELINE = ROOT / "scripts/dev-env/portable-sql-baseline.json"
PROFILES = ROOT / "scripts/dev-env/portable-sql-profiles.json"


def _checker() -> ModuleType:
    spec = importlib.util.spec_from_file_location("portable_sql_checker_for_guard", CHECKER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # ``dataclass`` looks its module up by name while the class decorator runs.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _run(argv: list[str]) -> tuple[int, str]:
    module = _checker()
    output = io.StringIO()
    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
        code = module.main(argv)
    return code, output.getvalue()


def _line(output: str, prefix: str) -> str:
    for line in output.splitlines():
        if line.startswith(prefix):
            return line
    raise AssertionError(f"no {prefix!r} line in:\n{output}")


def profile_artifacts(output: str) -> int:
    return int(_line(output, "profile-ddl=").split()[0].split("=")[1])


def new_findings(output: str) -> int:
    """``new=`` from the ``baseline=… new=… fixed=…`` line."""
    fields = dict(part.split("=", 1) for part in _line(output, "baseline=").split())
    return int(fields["new"])


class DefaultRegistryTests(unittest.TestCase):
    def test_the_documented_invocation_uses_the_registry(self) -> None:
        code, output = _run(["--baseline", str(BASELINE)])
        self.assertEqual(code, 0, output)
        # The registry is applied without being named, so the declared artifacts are
        # counted separately instead of appearing as regressions.
        self.assertGreater(profile_artifacts(output), 400, output)
        self.assertEqual(new_findings(output), 0, output)
        self.assertIn("RESULT OK", output)

    def test_naming_the_registry_changes_nothing(self) -> None:
        implicit_code, implicit = _run(["--baseline", str(BASELINE)])
        explicit_code, explicit = _run(["--baseline", str(BASELINE), "--profiles", str(PROFILES)])
        self.assertEqual((implicit_code, explicit_code), (0, 0))
        self.assertEqual(
            (profile_artifacts(implicit), new_findings(implicit)),
            (profile_artifacts(explicit), new_findings(explicit)),
        )

    def test_an_empty_registry_reports_the_regression(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            empty = Path(directory) / "profiles.json"
            # A pattern that matches nothing: the registry exists but declares nothing.
            empty.write_text(json.dumps({"paths": ["__no_such_module__/*.py"], "deploy": []}))
            code, output = _run(["--baseline", str(BASELINE), "--profiles", str(empty)])
        self.assertEqual(code, 1, output)
        self.assertGreater(new_findings(output), 0)
        self.assertIn("RESULT FAIL", output)

    def test_the_default_registry_is_the_one_in_the_repository(self) -> None:
        module = _checker()
        declared = module.DEFAULT_PROFILES
        self.assertEqual(Path(declared).as_posix(), "scripts/dev-env/portable-sql-profiles.json")
        self.assertTrue((ROOT / declared).exists(), "the declared-profile registry moved")

    def test_every_declared_artifact_still_exists(self) -> None:
        payload = json.loads(PROFILES.read_text(encoding="utf-8"))
        missing = [
            path
            for field in ("paths", "deploy")
            for path in payload.get(field, [])
            if not (ROOT / path).exists()
        ]
        # A registered path that no longer exists quietly excuses a new file at the
        # same place; the registry has to name real artifacts.
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()

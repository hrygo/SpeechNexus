"""迁移 revision id 必须能放进 ``alembic_version.version_num``。

集群演练实测:``0074_cancellation_judged_backfill``(33 字符)在真实库上跑到最后一步写版本戳时
撞 ``StringDataRightTruncation: value too long for type character varying(32)``——DDL 已经执行,
整笔事务回滚,库停在旧版本。Alembic 自己建的版本表宽度是 32,而本地 CI 从空库重放时从不写
"更长的名字再回退",所以这个错误只有在真实库上才出现。

这里把宽度写成常量并在 CI 里守:任何新 revision 名字超宽当场红,不必等下一次演练。
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
VERSIONS = ROOT / "backend/src/speechnexus_backend/speech/infrastructure/migrations/versions"
REVISION = re.compile(r'^revision = "([^"]+)"$', re.MULTILINE)
DOWN_REVISION = re.compile(r'^down_revision = "([^"]+)"$', re.MULTILINE)
DOWN_REVISION_NONE = re.compile(r"^down_revision = None$", re.MULTILINE)

#: The width Alembic gives ``alembic_version.version_num``; it never moves on its own.
VERSION_NUM_WIDTH = 32

#: The id this drill actually tried on the cluster: 33 characters, one over the column.
TOO_LONG = "0074_cancellation_judged_backfill"


def revisions(sources: dict[str, str]) -> dict[str, str]:
    """``{file name: revision id}``, failing loudly on a file with no revision line."""
    found: dict[str, str] = {}
    for name, source in sources.items():
        match = REVISION.search(source)
        if match is None:
            raise AssertionError(f"{name} declares no revision")
        found[name] = match.group(1)
    return found


def width_problems(sources: dict[str, str]) -> list[str]:
    return [
        f"{name}: revision {revision!r} is {len(revision)} characters, "
        f"the version column holds {VERSION_NUM_WIDTH}"
        for name, revision in revisions(sources).items()
        if len(revision) > VERSION_NUM_WIDTH
    ]


def chain_problems(sources: dict[str, str]) -> list[str]:
    """Every ``down_revision`` must name an existing revision; one head must remain."""
    found = revisions(sources)
    ids = set(found.values())
    problems: list[str] = []
    for name, source in sources.items():
        down = DOWN_REVISION.search(source)
        if down is None:
            # The root revision may spell the root as ``None``; it is the only one allowed.
            if DOWN_REVISION_NONE.search(source) is None:
                problems.append(f"{name}: declares no down_revision")
            continue
        if down.group(1) not in ids:
            problems.append(f"{name}: down_revision {down.group(1)!r} names no revision")
    parents = {
        down.group(1)
        for source in sources.values()
        for down in (DOWN_REVISION.search(source),)
        if down is not None
    }
    heads = sorted(ids - parents)
    if len(heads) != 1:
        problems.append(f"expected one head, found {heads}")
    return problems


class MigrationRevisionWidthTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sources = {
            path.name: path.read_text(encoding="utf-8") for path in sorted(VERSIONS.glob("*.py"))
        }

    def test_every_revision_fits_the_version_column(self) -> None:
        self.assertEqual(width_problems(self.sources), [])

    def test_the_chain_has_one_head_and_no_dangling_parent(self) -> None:
        self.assertEqual(chain_problems(self.sources), [])

    def test_a_too_long_name_is_reported(self) -> None:
        sources = dict(self.sources)
        sources["0075_too_long_for_the_version_column.py"] = (
            f'revision = "{TOO_LONG}"\ndown_revision = "x"\n'
        )
        problems = width_problems(sources)
        self.assertEqual(len(problems), 1, problems)
        # 33 characters: exactly one over the column, which is the size that broke
        # the cluster run.
        self.assertIn("is 33 characters", problems[0])

    def test_a_dangling_parent_is_reported(self) -> None:
        sources = dict(self.sources)
        sources["bogus.py"] = 'revision = "9999_bogus"\ndown_revision = "does_not_exist"\n'
        self.assertIn("names no revision", " ".join(chain_problems(sources)))


if __name__ == "__main__":
    unittest.main()

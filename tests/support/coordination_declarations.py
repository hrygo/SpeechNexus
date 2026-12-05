"""coordination schema 的声明集合,从它仅有的两个真实来源派生.

schema 只有一个定义点这件事在这里还做不到:声明确实写在两个地方。

1. ``speech/infrastructure/*_schema.py`` 模块导出的 ``*_DDL`` 常量,是产品 bootstrap 与
   「按 DDL 建表」验证库用的那一段文本;
2. ``speech/infrastructure/migrations/versions/*.py`` 里内联的 ``CREATE TABLE``,
   以及按模块常量命名的表和视图。

所以本模块派生的不是「某个模块的名字列表」,而是这两个来源的并集。扫**求值后的** DDL 文本而
不是模块源码:表名有常量拼接与 ``{schema}`` 模板,源码正则看不见(上一轮就是这么把 15 张数成
16 张的)。迁移侧识别内联的字面表名,并从迁移模块解析内联 CREATE 使用的关系名常量。

把名字收到一起还不够,收漏了要当场失败:任何导出 ``*_DDL`` 却一个名字都解析不出来的模块都
直接报错,否则「派生点悄悄少一个模块」会变成新的假判据(这正是本单要修的那类漂移)。

``FRAMEWORK_OBJECTS`` 是唯一的显式例外:``alembic_version`` 由迁移框架自己建、记录的是
revision 号,不是产品 schema,产品代码与授权面都不触碰它。
"""

from __future__ import annotations

import importlib
import pkgutil
import re
from pathlib import Path

import speechnexus_backend.speech.infrastructure as _infrastructure

#: 迁移框架自己的表。不是产品 schema:它只存 revision 号,没有任何产品写入者或读者。
FRAMEWORK_OBJECTS = frozenset({"alembic_version"})

_CREATE_KIND = r"\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:TABLE|VIEW|MATERIALIZED\s+VIEW)\b"
_CREATES_OBJECT = re.compile(_CREATE_KIND, re.IGNORECASE)
_CREATED_OBJECT = re.compile(
    _CREATE_KIND + r'\s+(?:IF\s+NOT\s+EXISTS\s+)?"?([a-z][a-z0-9_]*)"?',
    re.IGNORECASE,
)
#: 迁移里内联建表。只匹配 ``CREATE TABLE``(视图在迁移里由 ``*_DDL`` 或后续 revision 建)。
_MIGRATION_TABLE = re.compile(
    r'\bCREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?"?([a-z][a-z0-9_]*)"?\s*\(',
    re.IGNORECASE,
)
_MIGRATION_FORMATTED_OBJECT = re.compile(
    _CREATE_KIND + r"\s+\{([A-Z][A-Z0-9_]*)\}(?=\s*\(|\s+AS\b)",
    re.IGNORECASE,
)
_SQL_IDENTIFIER = re.compile(r"[a-z][a-z0-9_]*")
#: ``GRANT SELECT ... ON "schema"."table"``;列级授权用同一个 ``ON`` 段,所以按 ``ON`` 后面的
#: 限定名取表,不关心权限列表怎么括号嵌套。
_GRANTED_TABLE = re.compile(
    r"\bON\s+\"?[A-Za-z0-9_]+\"?\s*\.\s*\"?([a-z][a-z0-9_]*)\"?", re.IGNORECASE
)

_SCHEMA_PLACEHOLDER = ("{schema}", "%(schema)s")
_VERSIONS = Path(_infrastructure.__file__).parent / "migrations" / "versions"


def _modules() -> tuple[str, ...]:
    return tuple(
        sorted(
            f"{_infrastructure.__name__}.{info.name}"
            for info in pkgutil.iter_modules(_infrastructure.__path__)
            if info.name.endswith("_schema")
        )
    )


def declared_objects() -> frozenset[str]:
    """``*_DDL`` 求值文本与迁移内联 ``CREATE TABLE`` 的名字并集."""

    declared: set[str] = set()
    for module_name in _modules():
        module = importlib.import_module(module_name)
        found: set[str] = set()
        created = False
        for attribute, value in vars(module).items():
            if not attribute.endswith("_DDL"):
                continue
            statements = (value,) if isinstance(value, str) else value
            try:
                texts = tuple(statements)
            except TypeError:
                raise RuntimeError(
                    f"{module_name}.{attribute} is neither a DDL string nor a sequence of them"
                ) from None
            if not all(isinstance(text, str) for text in texts):
                raise RuntimeError(f"{module_name}.{attribute} holds a non-string DDL entry")
            for text in texts:
                for placeholder in _SCHEMA_PLACEHOLDER:
                    text = text.replace(placeholder, "coordination")
                if _CREATES_OBJECT.search(text):
                    created = True
                found.update(_CREATED_OBJECT.findall(text))
        # 只 ALTER 的模块(如 ``EXECUTION_RESULT_DDL``)合法地不贡献名字;写了 CREATE 却没解析出
        # 名字才是解析漏了 —— 那种漏会让声明集合变小,进而把「库里有但没声明」误报出来。
        if created and not found:
            raise RuntimeError(
                f"{module_name} builds a CREATE statement but no TABLE/VIEW name was parsed "
                "from it: the declaration source must not silently contribute nothing"
            )
        declared |= found
    declared |= migration_declared_tables()
    return frozenset(declared)


def migration_declared_tables() -> frozenset[str]:
    """Extract object names from SQL embedded in migrations."""

    names: set[str] = set()
    for path in sorted(_VERSIONS.glob("*.py")):
        source = path.read_text(encoding="utf-8")
        names.update(_MIGRATION_TABLE.findall(source))
        constants = _MIGRATION_FORMATTED_OBJECT.findall(source)
        if constants:
            migration = importlib.import_module(
                f"{_infrastructure.__name__}.migrations.versions.{path.stem}"
            )
            for constant in constants:
                name = getattr(migration, constant, None)
                if not isinstance(name, str) or _SQL_IDENTIFIER.fullmatch(name) is None:
                    raise RuntimeError(f"{path.name}: invalid relation name {constant}")
                names.add(name)
    return frozenset(names)


def granted_objects(schema: str, grants: tuple[str, ...]) -> frozenset[str]:
    """授权语句点名到的表(角色无关的并集;列级与表级授权都算)."""

    tables: set[str] = set()
    for statement in grants:
        if not statement.lstrip().upper().startswith("GRANT"):
            continue
        for match in _GRANTED_TABLE.finditer(statement):
            tables.add(match.group(1))
    return frozenset(tables)


__all__ = [
    "FRAMEWORK_OBJECTS",
    "declared_objects",
    "granted_objects",
    "migration_declared_tables",
]

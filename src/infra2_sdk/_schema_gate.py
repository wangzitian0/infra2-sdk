"""Internal pre-deploy PostgreSQL schema, enum, and Alembic gate engine."""

from __future__ import annotations

import argparse
import importlib
import json
import math
import os
import re
import subprocess
import sys
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import field_validator

from infra2_sdk._core import (
    ContractModel,
    load_dotted_symbol,
    merge_postgres_options,
    normalize_postgres_dsn,
    redact_value,
    require_optional,
    shared_env_group_names,
    validate_positive_float,
)

EXIT_OK = 0
EXIT_BLOCKED = 1
EXIT_NOT_EVALUATED = 3

ROLLBACK_CLASS_A = "A"
ROLLBACK_CLASS_C = "C"

_DEFAULT_TIMEOUT_SECONDS = 5.0

_OWNED_BY_EXTENSION_SQL = (
    "EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = '{catalog}'::regclass "
    "AND d.objid = {oid} AND d.deptype = 'e')"
)

_DB_ENUMS_SQL = f"""
SELECT n.nspname AS schema_name,
       t.typname AS enum_name,
       e.enumlabel AS enum_label,
       {_OWNED_BY_EXTENSION_SQL.format(catalog="pg_type", oid="t.oid")} AS owned_by_extension
FROM pg_type t
JOIN pg_namespace n ON n.oid = t.typnamespace
JOIN pg_enum e ON e.enumtypid = t.oid
WHERE t.typtype = 'e'
  AND n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND n.nspname NOT LIKE 'pg_%'
ORDER BY n.nspname, t.typname, e.enumsortorder;
"""

_DB_TABLES_SQL = f"""
SELECT n.nspname AS table_schema,
       c.relname AS table_name,
       a.attname AS column_name,
       format_type(a.atttypid, a.atttypmod) AS udt_name,
       (a.attnotnull AND NOT a.atthasdef AND a.attidentity = '' AND a.attgenerated = '')
           AS needs_value,
       {_OWNED_BY_EXTENSION_SQL.format(catalog="pg_class", oid="c.oid")} AS owned_by_extension
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_attribute a ON a.attrelid = c.oid
WHERE c.relkind IN ('r', 'p')
  AND n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND n.nspname NOT LIKE 'pg_%'
  AND c.relname <> 'alembic_version'
  AND a.attnum > 0
  AND NOT a.attisdropped
ORDER BY n.nspname, c.relname, a.attnum;
"""

_SQL_IDENT_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*\Z")
_SQL_CREATE_TEMP_RE = re.compile(
    r"\ACREATE\s+(?:TEMP|TEMPORARY)\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?P<table>[A-Za-z0-9_.\"]+)",
    re.I,
)
_SQL_DROP_TABLE_RE = re.compile(
    r"\ADROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?P<targets>.+?)(?:\s+CASCADE|\s+RESTRICT)?\Z",
    re.I | re.S,
)
_SQL_TRUNCATE_RE = re.compile(
    r"\ATRUNCATE\s+(?:TABLE\s+)?(?:ONLY\s+)?(?P<targets>.+?)(?:\s+(?:RESTART|CONTINUE)\s+IDENTITY|\s+CASCADE|\s+RESTRICT)*\Z",
    re.I | re.S,
)
_SQL_ALTER_TABLE_RE = re.compile(
    r"\AALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?(?P<table>[A-Za-z0-9_.\"]+)\s+(?P<body>.+)\Z",
    re.I | re.S,
)
_SQL_ADD_COL_RE = re.compile(
    r"\AADD\s+(?:COLUMN\s+)?(?:IF\s+NOT\s+EXISTS\s+)?(?P<col>[A-Za-z0-9_\"]+)\s+(?P<spec>.+)\Z",
    re.I | re.S,
)
_SQL_DROP_COL_RE = re.compile(
    r"\ADROP\s+(?:COLUMN\s+)?(?:IF\s+EXISTS\s+)?(?P<col>[A-Za-z0-9_\"]+)(?:\s+(?:CASCADE|RESTRICT))?\Z",
    re.I | re.S,
)
_SQL_ALTER_TYPE_RE = re.compile(
    r"\AALTER\s+(?:COLUMN\s+)?(?P<col>[A-Za-z0-9_\"]+)\s+(?:SET\s+DATA\s+)?TYPE\s+(?P<target_type>.+?)(?:\s+USING\b.*|\Z)",
    re.I | re.S,
)
_SQL_TYPE_ALIASES = {
    "bigint": "int8",
    "int8": "int8",
    "bigserial": "int8",
    "serial8": "int8",
    "integer": "int4",
    "int": "int4",
    "int4": "int4",
    "serial": "int4",
    "serial4": "int4",
    "smallint": "int2",
    "int2": "int2",
    "smallserial": "int2",
    "serial2": "int2",
    "boolean": "bool",
    "bool": "bool",
    "character varying": "varchar",
    "varchar": "varchar",
    "character": "bpchar",
    "char": "bpchar",
    "bpchar": "bpchar",
    "text": "text",
    "timestamp with time zone": "timestamptz",
    "timestamptz": "timestamptz",
    "timestamp without time zone": "timestamp",
    "timestamp": "timestamp",
    "time with time zone": "timetz",
    "timetz": "timetz",
    "time without time zone": "time",
    "time": "time",
    "double precision": "float8",
    "float8": "float8",
    "real": "float4",
    "float4": "float4",
    "numeric": "numeric",
    "decimal": "numeric",
    "jsonb": "jsonb",
    "json": "json",
    "uuid": "uuid",
    "bytea": "bytea",
    "date": "date",
}


def _normalize_pg_sql_type(raw: str) -> str:
    text = " ".join(raw.split()).lower()
    text = re.sub(r"\s+collate\s+\S+", "", text)
    arr_suffix = ""
    while text.endswith("[]") or text.endswith(" array"):
        arr_suffix += "[]"
        text = text[:-2].strip() if text.endswith("[]") else text[:-6].strip()
    mod = ""
    if m := re.search(r"\(\s*([^)]+?)\s*\)", text):
        inner = ",".join(part.strip() for part in m.group(1).split(","))
        mod = f"({inner})"
        text = " ".join(f"{text[: m.start()]} {text[m.end() :]}".split())
    base = _SQL_TYPE_ALIASES.get(text, text)
    return f"{base}{mod}{arr_suffix}"


def _sql_type_matches_udt(target_sql_type: str, live_udt: str) -> bool:
    return _normalize_pg_sql_type(target_sql_type) == _normalize_pg_sql_type(live_udt)


_SQL_NOT_NULL_RE = re.compile(r"\bNOT\s+NULL\b", re.I)
_SQL_SAFE_DEFAULT_RE = re.compile(r"\b(?:DEFAULT|GENERATED|IDENTITY)\b", re.I)


def _strip_sql_comments_and_split(sql_text: str) -> list[str]:
    """Strip ``--`` and ``/* ... */`` comments (preserving quotes) and split statements on ``;``."""
    statements: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(sql_text)
    while i < n:
        ch = sql_text[i]
        if ch == "-" and i + 1 < n and sql_text[i + 1] == "-":
            end = sql_text.find("\n", i + 2)
            buf.append(" ")
            i = n if end < 0 else end + 1
            continue
        if ch == "/" and i + 1 < n and sql_text[i + 1] == "*":
            depth = 1
            i += 2
            while i < n and depth > 0:
                if sql_text[i : i + 2] == "/*":
                    depth += 1
                    i += 2
                elif sql_text[i : i + 2] == "*/":
                    depth -= 1
                    i += 2
                else:
                    i += 1
            buf.append(" ")
            continue
        if ch == "'":
            start = i
            i += 1
            while i < n:
                if sql_text[i] == "'" and i + 1 < n and sql_text[i + 1] == "'":
                    i += 2
                    continue
                if sql_text[i] == "'":
                    i += 1
                    break
                i += 1
            buf.append(sql_text[start:i])
            continue
        if ch == "$":
            tag_match = re.match(r"\$[A-Za-z_][A-Za-z0-9_]*\$|\$\$", sql_text[i:])
            if tag_match:
                tag = tag_match.group(0)
                end = sql_text.find(tag, i + len(tag))
                if end >= 0:
                    buf.append(sql_text[i : end + len(tag)])
                    i = end + len(tag)
                    continue
        if ch == ";":
            stmt = " ".join("".join(buf).split())
            if stmt:
                statements.append(stmt)
            buf.clear()
            i += 1
            continue
        buf.append(ch)
        i += 1
    tail = " ".join("".join(buf).split())
    if tail:
        statements.append(tail)
    return statements


def _unquote_ident(raw: str) -> str:
    return raw.strip().strip('"').strip()


def _parse_sql_table(raw: str, *, default_schema: str = "public") -> tuple[str, str]:
    cleaned = raw.strip()
    if "." in cleaned:
        schema_part, table_part = cleaned.split(".", 1)
        return _unquote_ident(schema_part), _unquote_ident(table_part)
    return default_schema, _unquote_ident(cleaned)


def _split_top_level_commas(text: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    in_quote = False
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "'":
            in_quote = not in_quote
        elif not in_quote:
            if ch == "(":
                depth += 1
            elif ch == ")" and depth > 0:
                depth -= 1
            elif ch == "," and depth == 0:
                part = "".join(buf).strip()
                if part:
                    parts.append(part)
                buf.clear()
                i += 1
                continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _changed_sql_files_offline(sql_dir: Path) -> list[Path]:
    """Return changed/untracked ``.sql`` files in ``sql_dir`` when inspecting offline."""
    resolved = sql_dir.resolve()
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain", "--", str(resolved)],
            cwd=resolved.parent,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        proc = None
    if proc is not None and proc.returncode == 0:
        changed: list[Path] = []
        git_root_proc = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=resolved.parent,
            capture_output=True,
            text=True,
            check=False,
        )
        root = Path(git_root_proc.stdout.strip()) if git_root_proc.returncode == 0 else resolved
        for line in proc.stdout.splitlines():
            rel = line[3:].strip().split(" -> ")[-1]
            cand = (root / rel).resolve()
            if cand.suffix.lower() == ".sql" and cand.is_file() and cand.is_relative_to(resolved):
                changed.append(cand)
        if changed:
            return sorted(dict.fromkeys(changed))
        if proc.stdout == "":
            # Compare diff against HEAD~1 when available; shallow clones fall back to full scan.
            diff = subprocess.run(
                ["git", "diff", "--name-only", "HEAD~1", "HEAD", "--", str(resolved)],
                cwd=resolved.parent,
                capture_output=True,
                text=True,
                check=False,
            )
            if diff.returncode == 0:
                if diff.stdout.strip():
                    return sorted(
                        (root / p.strip()).resolve()
                        for p in diff.stdout.splitlines()
                        if p.strip().endswith(".sql") and (root / p.strip()).is_file()
                    )
                return []
    return sorted(p for p in resolved.rglob("*.sql") if p.is_file())


def _has_sql_files(sql_dir: Path) -> bool:
    """Whether the directory holds a ``.sql`` file at all: an empty one has nothing to check."""
    return any(p.is_file() for p in sql_dir.rglob("*.sql"))


def _scan_sql_migrations(
    sql_dir: Path,
    *,
    live_tables: Mapping[tuple[str, str], Mapping[str, str]] | None,
    default_schema: str = "public",
    ignore_tables: Collection[tuple[str, str]] = (),
) -> list[str]:
    """Scan raw ``.sql`` migrations for destructive DDL and unsafe ``NOT NULL`` additions."""
    if not sql_dir.is_dir():
        raise GateNotEvaluated(f"sql_migrations_dir {sql_dir} is not a directory")
    files = (
        _changed_sql_files_offline(sql_dir)
        if live_tables is None
        else sorted(p for p in sql_dir.rglob("*.sql") if p.is_file())
    )
    ignored = {(str(s), str(t)) for s, t in ignore_tables}
    findings: list[str] = []
    temp_tables: set[str] = set()

    def _is_temp(schema_name: str, table_name: str) -> bool:
        return schema_name == "pg_temp" or table_name in temp_tables

    for path in files:
        text = path.read_text(encoding="utf-8")
        for stmt in _strip_sql_comments_and_split(text):
            if m := _SQL_CREATE_TEMP_RE.match(stmt):
                _, tbl = _parse_sql_table(m.group("table"), default_schema=default_schema)
                temp_tables.add(tbl)
                continue
            if m := _SQL_DROP_TABLE_RE.match(stmt):
                for raw_target in _split_top_level_commas(m.group("targets")):
                    tok = raw_target.split()[0]
                    schema_name, tbl_name = _parse_sql_table(tok, default_schema=default_schema)
                    key = (schema_name, tbl_name)
                    if key in ignored or _is_temp(schema_name, tbl_name):
                        continue
                    if live_tables is None or key in live_tables:
                        findings.append(f"{path.name}: DROP TABLE {schema_name}.{tbl_name}")
                continue
            if m := _SQL_TRUNCATE_RE.match(stmt):
                for raw_target in _split_top_level_commas(m.group("targets")):
                    tok = raw_target.split()[0]
                    schema_name, tbl_name = _parse_sql_table(tok, default_schema=default_schema)
                    key = (schema_name, tbl_name)
                    if key in ignored or _is_temp(schema_name, tbl_name):
                        continue
                    if live_tables is None or key in live_tables:
                        findings.append(f"{path.name}: TRUNCATE {schema_name}.{tbl_name}")
                continue
            if m := _SQL_ALTER_TABLE_RE.match(stmt):
                schema_name, tbl_name = _parse_sql_table(
                    m.group("table"), default_schema=default_schema
                )
                key = (schema_name, tbl_name)
                if key in ignored or _is_temp(schema_name, tbl_name):
                    continue
                for clause in _split_top_level_commas(m.group("body")):
                    if dc := _SQL_DROP_COL_RE.match(clause):
                        col = _unquote_ident(dc.group("col"))
                        if live_tables is None or (key in live_tables and col in live_tables[key]):
                            findings.append(
                                f"{path.name}: DROP COLUMN {schema_name}.{tbl_name}.{col}"
                            )
                    elif at := _SQL_ALTER_TYPE_RE.match(clause):
                        col = _unquote_ident(at.group("col"))
                        target_type = at.group("target_type")
                        if live_tables is None or (
                            key in live_tables
                            and col in live_tables[key]
                            and not _sql_type_matches_udt(target_type, live_tables[key][col])
                        ):
                            findings.append(
                                f"{path.name}: ALTER COLUMN TYPE {schema_name}.{tbl_name}.{col}"
                            )
                    elif ac := _SQL_ADD_COL_RE.match(clause):
                        col = _unquote_ident(ac.group("col"))
                        spec = ac.group("spec")
                        if (
                            _SQL_NOT_NULL_RE.search(spec)
                            and not _SQL_SAFE_DEFAULT_RE.search(spec)
                            and (
                                live_tables is None
                                or (key in live_tables and col not in live_tables[key])
                            )
                        ):
                            findings.append(
                                f"{path.name}: ADD COLUMN NOT NULL without default "
                                f"{schema_name}.{tbl_name}.{col}"
                            )
    return findings


class GateNotEvaluated(RuntimeError):
    """Raised when the schema gate cannot evaluate database or migration state."""


def _fetch_db_enums(
    cur: Any,
) -> tuple[dict[tuple[str, str], tuple[str, ...]], frozenset[tuple[str, str]]]:
    """The labels of each enum type, and the enum types that an extension owns."""
    cur.execute(_DB_ENUMS_SQL)
    grouped: dict[tuple[str, str], list[str]] = {}
    owned: set[tuple[str, str]] = set()
    for schema_name, enum_name, enum_label, owned_by_extension in cur.fetchall():
        key = (str(schema_name), str(enum_name))
        grouped.setdefault(key, []).append(str(enum_label))
        if owned_by_extension:
            owned.add(key)
    return {k: tuple(v) for k, v in grouped.items()}, frozenset(owned)


def _fetch_db_columns(
    cur: Any,
) -> tuple[
    dict[tuple[str, str], dict[str, str]],
    frozenset[tuple[str, str, str]],
    frozenset[tuple[str, str]],
]:
    """The columns of each table, the columns that need a value, and the extension tables.

    A column needs a value when it is NOT NULL and has no default, identity or generation.
    The query does not see a NOT NULL domain, a CHECK constraint or a DEFAULT NULL.
    """
    cur.execute(_DB_TABLES_SQL)
    tables: dict[tuple[str, str], dict[str, str]] = {}
    needs_value: set[tuple[str, str, str]] = set()
    owned: set[tuple[str, str]] = set()
    for schema_name, table_name, column_name, udt_name, required, by_extension in cur.fetchall():
        key = (str(schema_name), str(table_name))
        tables.setdefault(key, {})[str(column_name)] = str(udt_name)
        if required:
            needs_value.add((*key, str(column_name)))
        if by_extension:
            owned.add(key)
    return tables, frozenset(needs_value), frozenset(owned)


def _check_alembic_pending(
    cur: Any,
    *,
    alembic_config_path: str | None = None,
    default_schema: str = "public",
) -> bool:
    if not alembic_config_path:
        return False
    if not _SQL_IDENT_RE.fullmatch(default_schema):
        raise ValueError(f"invalid schema identifier {default_schema!r}")
    try:
        alembic_cfg_mod = importlib.import_module("alembic.config")
        alembic_script_mod = importlib.import_module("alembic.script")
    except ImportError:
        raise RuntimeError(
            "alembic is required in the application environment to evaluate pending migrations"
        ) from None

    cfg = alembic_cfg_mod.Config(alembic_config_path)
    script = alembic_script_mod.ScriptDirectory.from_config(cfg)

    expected_heads = tuple(sorted(script.get_heads()))
    ver_table = f"{default_schema}.alembic_version"
    cur.execute(f"SELECT to_regclass('{ver_table}')")
    reg = cur.fetchone()
    if not reg or reg[0] is None:
        return bool(expected_heads)
    cur.execute(f'SELECT version_num FROM "{default_schema}"."alembic_version"')
    current_heads = tuple(sorted(str(row[0]) for row in cur.fetchall() if row and row[0]))
    return expected_heads != current_heads


def _unwrap_native_enum(column_type: Any) -> Any | None:
    """Unwrap Enum, ARRAY(Enum), or TypeDecorator(Enum) when backed by PostgreSQL native ENUM."""
    for candidate in (
        column_type,
        getattr(column_type, "item_type", None),
        getattr(column_type, "impl_instance", None),
    ):
        if candidate is None:
            continue
        enums = getattr(candidate, "enums", None)
        enum_name = getattr(candidate, "name", None)
        if (
            isinstance(enums, (list, tuple))
            and enums
            and enum_name
            and getattr(candidate, "native_enum", True)
        ):
            return candidate
    return None


def _iter_metadata_enum_columns(
    metadata: Any, *, default_schema: str = "public"
) -> Iterator[tuple[str, str, str, str, tuple[str, ...]]]:
    if metadata is None or not hasattr(metadata, "tables"):
        raise ValueError("metadata with a .tables mapping is required")
    for table_key, table in metadata.tables.items():
        table_schema = str(getattr(table, "schema", None) or default_schema)
        table_name = str(getattr(table, "name", None) or str(table_key).rsplit(".", 1)[-1])
        for col in table.columns:
            enum_type = _unwrap_native_enum(col.type)
            if enum_type is None:
                continue
            enum_schema = str(getattr(enum_type, "schema", None) or table_schema)
            labels = tuple(str(label) for label in enum_type.enums)
            yield table_schema, table_name, enum_schema, str(enum_type.name), labels


def _normalize_expected_tables(
    expected_tables: Mapping[tuple[str, str], Mapping[str, str]] | None,
    metadata: Any = None,
    *,
    default_schema: str = "public",
) -> dict[tuple[str, str], dict[str, str]]:
    out: dict[tuple[str, str], dict[str, str]] = {}
    if metadata is not None and hasattr(metadata, "tables"):
        for table_key, table in metadata.tables.items():
            schema_name = str(getattr(table, "schema", None) or default_schema)
            table_name = str(getattr(table, "name", None) or str(table_key).rsplit(".", 1)[-1])
            out[(schema_name, table_name)] = {
                str(getattr(col, "name", None) or str(col)): str(
                    getattr(col.type, "name", None) or type(col.type).__name__
                )
                for col in table.columns
            }
    if expected_tables:
        for table_key, cols in expected_tables.items():
            schema_name, table_name = str(table_key[0]), str(table_key[1])
            out[(schema_name, table_name)] = {str(k): str(v) for k, v in cols.items()}
    return out


def _unsafe_additive_columns(
    metadata: Any, *, default_schema: str = "public"
) -> set[tuple[str, str, str]]:
    """Return ``(schema, table, column)`` for NOT NULL columns lacking a server default."""
    out: set[tuple[str, str, str]] = set()
    if metadata is None or not hasattr(metadata, "tables"):
        return out
    for table_key, table in metadata.tables.items():
        schema_name = str(getattr(table, "schema", None) or default_schema)
        table_name = str(getattr(table, "name", None) or str(table_key).rsplit(".", 1)[-1])
        for col in table.columns:
            col_name = str(getattr(col, "name", None) or str(col))
            if (
                getattr(col, "nullable", True) is False
                and getattr(col, "server_default", None) is None
                and getattr(col, "identity", None) is None
                and getattr(col, "computed", None) is None
                and not getattr(col, "primary_key", False)
            ):
                out.add((schema_name, table_name, col_name))
    return out


class EnumSchemaSpec(ContractModel):
    schema_name: str = "public"
    name: str
    labels: tuple[str, ...]

    @field_validator("schema_name", "name")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("schema_name and name must be non-empty")
        return text

    @field_validator("labels")
    @classmethod
    def _validate_labels(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value:
            raise ValueError("enum labels must not be empty")
        if len(value) != len(set(value)):
            raise ValueError("enum labels must be unique")
        return value


EnumDiscrepancyKind = Literal[
    "missing_type",
    "extra_type",
    "additive_labels",
    "destructive_labels",
]


class EnumDiscrepancy(ContractModel):
    schema_name: str = "public"
    name: str
    kind: EnumDiscrepancyKind
    expected: tuple[str, ...] = ()
    actual: tuple[str, ...] = ()
    missing_in_db: tuple[str, ...] = ()
    missing_in_code: tuple[str, ...] = ()


class TableColumn(ContractModel):
    schema_name: str = "public"
    table_name: str
    column_name: str
    data_type: str = ""


class SchemaDiffReport(ContractModel):
    """What the gate compared, what differs, and the reason that blocks the deploy."""

    additive_columns: tuple[TableColumn, ...] = ()
    dropped_columns: tuple[TableColumn, ...] = ()
    new_tables: tuple[tuple[str, str], ...] = ()
    dropped_tables: tuple[tuple[str, str], ...] = ()
    enum_discrepancies: tuple[EnumDiscrepancy, ...] = ()
    migrations_pending: bool = False
    migrations_managed: bool = False
    rollback_class: Literal["A", "C"] = ROLLBACK_CLASS_A
    blocking_reason: str = ""
    checked: tuple[str, ...] = ()

    @property
    def is_blocking(self) -> bool:
        return bool(self.blocking_reason)


def _enums_from_metadata(
    metadata: Any, *, default_schema: str = "public"
) -> tuple[EnumSchemaSpec, ...]:
    specs: dict[tuple[str, str], tuple[str, ...]] = {}
    for _t_schema, _t_name, enum_schema, enum_name, labels in _iter_metadata_enum_columns(
        metadata, default_schema=default_schema
    ):
        key = (enum_schema, enum_name)
        if key in specs and set(specs[key]) != set(labels):
            raise ValueError(f"conflicting enum definitions for {enum_schema}.{enum_name}")
        specs.setdefault(key, labels)
    return tuple(
        EnumSchemaSpec(schema_name=k[0], name=k[1], labels=v) for k, v in sorted(specs.items())
    )


def check_enums(
    expected: Sequence[EnumSchemaSpec],
    actual: Mapping[tuple[str, str], Sequence[str]],
) -> tuple[EnumDiscrepancy, ...]:
    out: list[EnumDiscrepancy] = []
    expected_keys: set[tuple[str, str]] = set()
    for spec in expected:
        key = (spec.schema_name, spec.name)
        expected_keys.add(key)
        if key not in actual:
            out.append(
                EnumDiscrepancy(
                    schema_name=spec.schema_name,
                    name=spec.name,
                    kind="missing_type",
                    expected=spec.labels,
                    actual=(),
                    missing_in_db=spec.labels,
                    missing_in_code=(),
                )
            )
            continue
        live = tuple(str(item) for item in actual[key])
        live_set = set(live)
        exp_set = set(spec.labels)
        if live_set == exp_set:
            continue
        missing_in_db = tuple(label for label in spec.labels if label not in live_set)
        missing_in_code = tuple(label for label in live if label not in exp_set)
        kind: EnumDiscrepancyKind = (
            "additive_labels" if not missing_in_code else "destructive_labels"
        )
        out.append(
            EnumDiscrepancy(
                schema_name=spec.schema_name,
                name=spec.name,
                kind=kind,
                expected=spec.labels,
                actual=live,
                missing_in_db=missing_in_db,
                missing_in_code=missing_in_code,
            )
        )
    for key in sorted(set(actual) - expected_keys):
        live = tuple(str(item) for item in actual[key])
        out.append(
            EnumDiscrepancy(
                schema_name=key[0],
                name=key[1],
                kind="extra_type",
                expected=(),
                actual=live,
                missing_in_db=(),
                missing_in_code=live,
            )
        )
    return tuple(out)


def _name_list(items: Sequence[str]) -> str:
    shown = ", ".join(items[:5])
    return shown if len(items) <= 5 else f"{shown} (+{len(items) - 5} more)"


def classify_rollback(
    *,
    extra: Sequence[str] = (),
    extra_breaks_code: Sequence[str] = (),
    missing_tables: Sequence[str] = (),
    missing_columns: Sequence[str] = (),
    missing_enums: Sequence[str] = (),
    additive_breaks_rollback: Sequence[str] = (),
    migrations_pending: bool = False,
    migrations_managed: bool = False,
) -> tuple[Literal["A", "C"], str]:
    """Return the rollback class and the reason that blocks the deploy ("" for none).

    ``extra`` names each table, column, enum type and enum label that the database has
    and the code does not know. ``extra_breaks_code`` is the part of ``extra`` that fails
    the code with no migration: a column that needs a value, an enum type, an enum label.
    ``missing_tables``, ``missing_columns`` and ``missing_enums`` name what the code needs
    and the database lacks. ``additive_breaks_rollback`` names new NOT NULL columns on
    existing tables with no server_default or identity (N-1 code cannot insert).

    - No Alembic configuration: the gate does not know if the release migrates.
      ``extra`` blocks with class C. ``missing_enums`` blocks.
    - A pending migration: ``extra`` and additive ``NOT NULL`` columns without
      ``server_default`` block with class C. The migration adds the rest.
    - No pending migration: nothing is removed, so a table or an optional column in
      ``extra`` is a report only. ``extra_breaks_code``, ``missing_tables``,
      ``missing_columns`` and ``missing_enums`` block.
    """
    if not migrations_managed:
        if extra:
            return ROLLBACK_CLASS_C, f"the release can remove {_name_list(extra)}"
        if missing_enums:
            return ROLLBACK_CLASS_A, f"the database lacks {_name_list(missing_enums)}"
        return ROLLBACK_CLASS_A, ""
    if migrations_pending:
        if extra:
            return ROLLBACK_CLASS_C, f"a pending migration can remove {_name_list(extra)}"
        if additive_breaks_rollback:
            return (
                ROLLBACK_CLASS_C,
                "a pending migration adds non-null column(s) without server_default: "
                f"{_name_list(additive_breaks_rollback)}",
            )
        return ROLLBACK_CLASS_A, ""
    drift = [*missing_tables, *missing_enums, *missing_columns, *extra_breaks_code]
    if drift:
        return (
            ROLLBACK_CLASS_A,
            f"no migration is pending and the database differs: {_name_list(drift)}",
        )
    return ROLLBACK_CLASS_A, ""


def check_schema(
    database_url: str = "",
    *,
    metadata: Any = None,
    expected_tables: Mapping[tuple[str, str], Mapping[str, str]] | None = None,
    expected_enums: Sequence[EnumSchemaSpec] = (),
    alembic_config_path: str | None = None,
    sql_migrations_dir: str | Path | None = None,
    default_schema: str = "public",
    connect_timeout: float = _DEFAULT_TIMEOUT_SECONDS,
    ignore_tables: Collection[tuple[str, str]] = (),
) -> SchemaDiffReport:
    """Compare table names, column names and enum labels of the code with the database."""
    connect_timeout = validate_positive_float(connect_timeout, label="connect_timeout")
    sql_dir_path = Path(sql_migrations_dir) if sql_migrations_dir is not None else None
    if (
        metadata is None
        and not expected_tables
        and not expected_enums
        and not alembic_config_path
        and sql_dir_path is None
    ):
        raise GateNotEvaluated(
            "nothing to compare: give --metadata, --alembic-config, or --sql-migrations-dir"
        )
    if not database_url.strip():
        if sql_dir_path is None:
            raise GateNotEvaluated("DATABASE_URL is required")
        ignored = {(str(schema), str(table)) for schema, table in ignore_tables}
        sql_findings = _scan_sql_migrations(
            sql_dir_path,
            live_tables=None,
            default_schema=default_schema,
            ignore_tables=ignored,
        )
        if not _has_sql_files(sql_dir_path):
            raise GateNotEvaluated(f"sql_migrations_dir {sql_dir_path} holds no .sql file")
        reason = (
            f"sql migrations violate zero-downtime policy: {_name_list(sql_findings)}"
            if sql_findings
            else ""
        )
        return SchemaDiffReport(
            migrations_managed=True,
            rollback_class=ROLLBACK_CLASS_C if sql_findings else ROLLBACK_CLASS_A,
            blocking_reason=reason,
            checked=("sql_migrations",),
        )
    psycopg = require_optional("psycopg", extra="postgres")
    dsn = normalize_postgres_dsn(database_url)
    target_tables = _normalize_expected_tables(
        expected_tables, metadata=metadata, default_schema=default_schema
    )
    unsafe_additive = _unsafe_additive_columns(metadata, default_schema=default_schema)
    merged_enums = list(expected_enums)
    if metadata is not None:
        by_key = {(e.schema_name, e.name): e for e in merged_enums}
        for spec in _enums_from_metadata(metadata, default_schema=default_schema):
            by_key.setdefault((spec.schema_name, spec.name), spec)
        merged_enums = list(by_key.values())

    timeout_arg = max(1, int(math.ceil(connect_timeout)))
    target_dsn, opts = merge_postgres_options(
        dsn,
        f"-c statement_timeout={timeout_arg * 1000}",
        "-c default_transaction_read_only=on",
    )
    try:
        conn = psycopg.connect(target_dsn, connect_timeout=timeout_arg, options=opts)
    except Exception as exc:  # noqa: BLE001
        raise GateNotEvaluated(redact_value(exc, extra_secrets=(database_url, dsn))) from None

    try:
        with conn, conn.cursor() as cur:
            live_enums, extension_enums = _fetch_db_enums(cur)
            live_tables, needs_value, extension_tables = _fetch_db_columns(cur)
            pending = _check_alembic_pending(
                cur,
                alembic_config_path=alembic_config_path,
                default_schema=default_schema,
            )
    except Exception as exc:  # noqa: BLE001
        raise GateNotEvaluated(redact_value(exc, extra_secrets=(database_url, dsn))) from None

    ignored = {(str(schema), str(table)) for schema, table in ignore_tables}
    live_tables = {key: cols for key, cols in live_tables.items() if key not in ignored}

    additive_cols: list[TableColumn] = []
    dropped_cols: list[TableColumn] = []
    new_tables: list[tuple[str, str]] = []
    dropped_tables: list[tuple[str, str]] = []
    scoped_schemas = (
        {s for s, _ in target_tables}
        | {e.schema_name for e in merged_enums}
        | ({default_schema} if (target_tables or merged_enums) else set())
    )
    scoped_live_tables = (
        {k: v for k, v in live_tables.items() if k[0] in scoped_schemas}
        if scoped_schemas
        else live_tables
    )
    scoped_live_enums = (
        {k: v for k, v in live_enums.items() if k[0] in scoped_schemas}
        if scoped_schemas
        else live_enums
    )

    if target_tables:
        # `--ignore-table` removes one table from the two sides. The declared tables still
        # set the scope: the schemas that the gate compares do not change.
        declared = {key: cols for key, cols in target_tables.items() if key not in ignored}
        new_tables = sorted(set(declared) - set(scoped_live_tables))
        # A table that an extension owns is not a table that the release can remove.
        dropped_tables = sorted(set(scoped_live_tables) - set(declared) - extension_tables)
        for table_key in sorted(set(declared) & set(scoped_live_tables)):
            exp_cols = declared[table_key]
            act_cols = scoped_live_tables[table_key]
            for cname in sorted(set(exp_cols) - set(act_cols)):
                additive_cols.append(
                    TableColumn(
                        schema_name=table_key[0],
                        table_name=table_key[1],
                        column_name=cname,
                        data_type=exp_cols[cname],
                    )
                )
            for cname in sorted(set(act_cols) - set(exp_cols)):
                dropped_cols.append(
                    TableColumn(
                        schema_name=table_key[0],
                        table_name=table_key[1],
                        column_name=cname,
                        data_type=act_cols[cname],
                    )
                )

    compares_schema = bool(target_tables or merged_enums or metadata is not None)
    enum_diffs: tuple[EnumDiscrepancy, ...] = ()
    if merged_enums or metadata is not None:
        enum_diffs = tuple(
            diff
            for diff in check_enums(merged_enums, scoped_live_enums)
            if not (diff.kind == "extra_type" and (diff.schema_name, diff.name) in extension_enums)
        )

    def column_name(col: TableColumn) -> str:
        return f"{col.schema_name}.{col.table_name}.{col.column_name}"

    extra = [f"{schema}.{table}" for schema, table in dropped_tables]
    extra += [column_name(col) for col in dropped_cols]
    extra_breaks_code = [
        column_name(col)
        for col in dropped_cols
        if (col.schema_name, col.table_name, col.column_name) in needs_value
    ]
    missing_enums: list[str] = []
    for diff in enum_diffs:
        label = f"enum {diff.schema_name}.{diff.name}"
        if diff.missing_in_db:
            missing_enums.append(label)
        if diff.missing_in_code:
            extra.append(label)
            extra_breaks_code.append(label)

    managed = alembic_config_path is not None
    additive_not_null = [
        column_name(col)
        for col in additive_cols
        if (col.schema_name, col.table_name, col.column_name) in unsafe_additive
    ]
    rollback_class, blocking_reason = classify_rollback(
        extra=extra,
        extra_breaks_code=extra_breaks_code,
        missing_tables=[f"{schema}.{table}" for schema, table in new_tables],
        missing_columns=[column_name(col) for col in additive_cols],
        missing_enums=missing_enums,
        additive_breaks_rollback=additive_not_null,
        migrations_pending=pending,
        migrations_managed=managed,
    )
    checked = ("tables", "columns", "enum_labels") if compares_schema else ()
    if sql_dir_path is not None:
        sql_findings = _scan_sql_migrations(
            sql_dir_path,
            live_tables=live_tables,
            default_schema=default_schema,
            ignore_tables=ignored,
        )
        if _has_sql_files(sql_dir_path):
            checked = (*checked, "sql_migrations")
        if sql_findings:
            sql_reason = f"sql migrations violate zero-downtime policy: {_name_list(sql_findings)}"
            rollback_class = ROLLBACK_CLASS_C
            blocking_reason = f"{blocking_reason}; {sql_reason}" if blocking_reason else sql_reason
    if sql_dir_path is not None and not checked and not managed:
        raise GateNotEvaluated(f"sql_migrations_dir {sql_dir_path} holds no .sql file")
    return SchemaDiffReport(
        additive_columns=tuple(additive_cols),
        dropped_columns=tuple(dropped_cols),
        new_tables=tuple(new_tables),
        dropped_tables=tuple(dropped_tables),
        enum_discrepancies=enum_diffs,
        migrations_pending=pending,
        migrations_managed=managed or sql_dir_path is not None,
        rollback_class=rollback_class,
        blocking_reason=blocking_reason,
        checked=checked + (("alembic_heads",) if managed else ()),
    )


def _qualified_table(name: str, *, default_schema: str = "public") -> tuple[str, str]:
    schema, sep, table = name.strip().rpartition(".")
    parts = (schema if sep else default_schema, table)
    if not all(_SQL_IDENT_RE.fullmatch(part) for part in parts):
        raise ValueError(f"invalid table name {name!r}; use SCHEMA.TABLE")
    return parts


def run_check_schema_cli(
    argv: Sequence[str] | None = None,
    *,
    manifest_loader: Callable[[Path], Any] | None = None,
    load_hooks_manifest: Callable[[str | Path], Any] | None = None,
) -> int:
    """Execute the ``check-schema`` subcommand arguments."""
    parser = argparse.ArgumentParser(prog="python -m infra2_sdk.delivery check-schema")
    db_env_key = "DATABASE_URL"
    assert db_env_key in shared_env_group_names("storage")
    parser.add_argument(
        "--database-url",
        "--db-url",
        dest="database_url",
        default=os.environ.get(db_env_key, ""),
    )
    parser.add_argument(
        "--manifest",
        "--hooks-manifest",
        dest="manifest",
        type=Path,
        default=None,
        help="Path to runtime-hooks.manifest.json providing schema_check defaults",
    )
    parser.add_argument(
        "--import",
        action="append",
        dest="import_modules",
        default=[],
        help="Dotted module name to import before loading --metadata",
    )
    parser.add_argument("--metadata", help="Dotted module:ATTR pointing to MetaData or enum stub")
    parser.add_argument("--label", default="", help="Optional service label for output")
    parser.add_argument("--alembic-config")
    parser.add_argument(
        "--sql-migrations-dir",
        default=None,
        help="Directory of raw .sql migrations to scan against live DB (or git diff if offline)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=15.0,
        help="Connection and statement timeout in seconds (default: 15.0)",
    )
    parser.add_argument(
        "--ignore-table",
        action="append",
        dest="ignore_tables",
        default=[],
        metavar="SCHEMA.TABLE",
        help="Table that the gate does not compare (repeatable)",
    )
    parser.add_argument("--json", action="store_true", dest="as_json")

    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        schema_spec = None
        if args.manifest is not None:
            if manifest_loader is not None:
                schema_spec = manifest_loader(args.manifest)
            else:
                loader = (
                    load_hooks_manifest
                    if load_hooks_manifest is not None
                    else importlib.import_module(
                        "infra2_sdk.delivery"
                    ).RuntimeHooksManifest.from_file
                )
                schema_spec = getattr(loader(args.manifest), "schema_check", None)
            if (
                schema_spec is None
                and args.metadata is None
                and args.alembic_config is None
                and args.sql_migrations_dir is None
            ):
                raise GateNotEvaluated(
                    f"{args.manifest} has no schema_check; "
                    "give --metadata, --alembic-config, or --sql-migrations-dir"
                )
        import_modules = list(args.import_modules)
        if not import_modules and schema_spec is not None:
            import_modules = list(getattr(schema_spec, "imports", ()) or ())
        metadata_spec = args.metadata or (
            getattr(schema_spec, "metadata", None) if schema_spec is not None else None
        )
        alembic_config = args.alembic_config
        if (
            alembic_config is None
            and schema_spec is not None
            and getattr(schema_spec, "alembic_config", None)
        ):
            raw_cfg = str(schema_spec.alembic_config)
            cfg_path = Path(raw_cfg)
            if (
                not cfg_path.is_absolute()
                and not cfg_path.exists()
                and args.manifest is not None
                and (args.manifest.parent / cfg_path).is_file()
            ):
                alembic_config = str(args.manifest.parent / cfg_path)
            else:
                alembic_config = raw_cfg
        sql_migrations_dir = args.sql_migrations_dir
        if (
            sql_migrations_dir is None
            and schema_spec is not None
            and getattr(schema_spec, "sql_migrations_dir", None)
        ):
            raw_sql = str(schema_spec.sql_migrations_dir)
            sql_path = Path(raw_sql)
            if (
                not sql_path.is_absolute()
                and not sql_path.exists()
                and args.manifest is not None
                and (args.manifest.parent / sql_path).is_dir()
            ):
                sql_migrations_dir = str(args.manifest.parent / sql_path)
            else:
                sql_migrations_dir = raw_sql
        if not args.database_url and sql_migrations_dir is None:
            print("DATABASE_URL is required", file=sys.stderr)
            return EXIT_NOT_EVALUATED
        ignore_tables = list(args.ignore_tables)
        if not ignore_tables and schema_spec is not None:
            ignore_tables = list(getattr(schema_spec, "ignore_tables", ()) or ())

        if import_modules:
            if "" not in sys.path:
                sys.path.insert(0, "")
            for mod_name in import_modules:
                importlib.import_module(mod_name)
        metadata = load_dotted_symbol(metadata_spec) if metadata_spec else None
        report = check_schema(
            args.database_url,
            metadata=metadata,
            alembic_config_path=alembic_config,
            sql_migrations_dir=sql_migrations_dir,
            connect_timeout=args.timeout,
            ignore_tables=[_qualified_table(name) for name in ignore_tables],
        )
    except (
        GateNotEvaluated,
        RuntimeError,
        ValueError,
        ImportError,
        AttributeError,
        OSError,
    ) as exc:
        print(redact_value(exc, extra_secrets=(args.database_url,)), file=sys.stderr)
        return EXIT_NOT_EVALUATED
    payload = report.to_dict()
    if args.label:
        payload["label"] = args.label
    if args.as_json:
        print(json.dumps(payload, sort_keys=True))
    else:
        prefix = f"[{args.label}] " if args.label else ""
        print(
            f"{prefix}ROLLBACK_CLASS: {report.rollback_class} pending={report.migrations_pending}"
        )
    if report.is_blocking:
        print(f"BLOCKED: {report.blocking_reason}", file=sys.stderr)
        return EXIT_BLOCKED
    return EXIT_OK

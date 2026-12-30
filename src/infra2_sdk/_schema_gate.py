"""Internal pre-deploy PostgreSQL schema, enum, and Alembic gate engine."""

from __future__ import annotations

import argparse
import contextlib
import importlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal, TypeVar

from pydantic import field_validator, model_validator

from infra2_sdk._core import (
    ContractModel,
    ceil_min_one,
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
  AND n.nspname NOT LIKE 'pg\\_%'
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
  AND n.nspname NOT LIKE 'pg\\_%'
  AND c.relname <> 'alembic_version'
  AND a.attnum > 0
  AND NOT a.attisdropped
ORDER BY n.nspname, c.relname, a.attnum;
"""

_IDENT_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*\Z")

_USER_SCHEMA_SQL = (
    "n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg\\_%'"
)

# The catalog snapshot: what an older release of the App needs from the database. Each query
# leaves out the objects of an extension and the Alembic version table, as `_DB_TABLES_SQL` does.
_CATALOG_RELATIONS_SQL = f"""
SELECT n.nspname, c.relname, c.relkind::text, a.attname,
       format_type(a.atttypid, a.atttypmod), a.attnotnull,
       COALESCE(pg_get_expr(d.adbin, d.adrelid),
                CASE WHEN a.attidentity <> '' THEN 'GENERATED AS IDENTITY' END, '')
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
WHERE c.relkind IN ('r', 'p', 'v', 'm')
  AND {_USER_SCHEMA_SQL}
  AND c.relname <> 'alembic_version'
  AND NOT {_OWNED_BY_EXTENSION_SQL.format(catalog="pg_class", oid="c.oid")}
ORDER BY n.nspname, c.relname, a.attnum;
"""

_CATALOG_CHECKS_SQL = f"""
SELECT n.nspname, c.relname, k.conname, pg_get_constraintdef(k.oid)
FROM pg_constraint k
JOIN pg_class c ON c.oid = k.conrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE k.contype = 'c'
  AND c.relkind IN ('r', 'p')
  AND {_USER_SCHEMA_SQL}
  AND c.relname <> 'alembic_version'
  AND NOT {_OWNED_BY_EXTENSION_SQL.format(catalog="pg_class", oid="c.oid")}
ORDER BY n.nspname, c.relname, k.conname;
"""

# One row per role and privilege. A NULL ACL means the default one (the owner holds every
# privilege), so `acldefault` makes the owner's rows appear: an owner change then shows as the
# old owner losing its privileges. A role that is NULL in `pg_roles` is PUBLIC.
_CATALOG_GRANTS_SQL = f"""
SELECT 'schema', n.nspname, '', COALESCE(g.rolname, 'PUBLIC'), x.privilege_type
FROM pg_namespace n
CROSS JOIN LATERAL aclexplode(COALESCE(n.nspacl, acldefault('n', n.nspowner))) x
LEFT JOIN pg_roles g ON g.oid = x.grantee
WHERE {_USER_SCHEMA_SQL}
UNION ALL
SELECT CASE c.relkind WHEN 'v' THEN 'view' WHEN 'm' THEN 'matview' ELSE 'table' END,
       n.nspname, c.relname, COALESCE(g.rolname, 'PUBLIC'), x.privilege_type
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
CROSS JOIN LATERAL aclexplode(COALESCE(c.relacl, acldefault('r', c.relowner))) x
LEFT JOIN pg_roles g ON g.oid = x.grantee
WHERE c.relkind IN ('r', 'p', 'v', 'm')
  AND {_USER_SCHEMA_SQL}
  AND c.relname <> 'alembic_version'
  AND NOT {_OWNED_BY_EXTENSION_SQL.format(catalog="pg_class", oid="c.oid")}
ORDER BY 1, 2, 3, 4, 5;
"""

_DB_UNIQUE_CONSTRAINTS_SQL = f"""
SELECT n.nspname,
       c.relname,
       k.conname,
       ARRAY(
           SELECT a.attname
           FROM unnest(k.conkey) WITH ORDINALITY AS u(attnum, ord)
           JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = u.attnum
           ORDER BY u.ord
       ) AS column_names,
       pg_get_constraintdef(k.oid) AS definition
FROM pg_constraint k
JOIN pg_class c ON c.oid = k.conrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE k.contype = 'u'
  AND c.relkind IN ('r', 'p')
  AND {_USER_SCHEMA_SQL}
  AND c.relname <> 'alembic_version'
  AND NOT {_OWNED_BY_EXTENSION_SQL.format(catalog="pg_class", oid="c.oid")}
ORDER BY n.nspname, c.relname, k.conname;
"""

_DB_UNIQUE_INDEXES_SQL = f"""
SELECT n.nspname,
       t.relname,
       ic.relname,
       ARRAY(
           SELECT COALESCE(a.attname, pg_get_indexdef(i.indexrelid, u.ord::int, false))
           FROM unnest(i.indkey::smallint[]) WITH ORDINALITY AS u(attnum, ord)
           LEFT JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = u.attnum
           WHERE u.ord <= i.indnkeyatts
           ORDER BY u.ord
       ) AS key_exprs,
       pg_get_indexdef(i.indexrelid) AS definition,
       COALESCE(pg_get_expr(i.indpred, i.indrelid), '') AS predicate
FROM pg_index i
JOIN pg_class t ON t.oid = i.indrelid
JOIN pg_class ic ON ic.oid = i.indexrelid
JOIN pg_namespace n ON n.oid = t.relnamespace
WHERE i.indisunique
  AND NOT i.indisprimary
  AND t.relkind IN ('r', 'p')
  AND {_USER_SCHEMA_SQL}
  AND t.relname <> 'alembic_version'
  AND NOT {_OWNED_BY_EXTENSION_SQL.format(catalog="pg_class", oid="t.oid")}
  AND NOT EXISTS (
      SELECT 1 FROM pg_constraint k
      WHERE k.conindid = i.indexrelid AND k.contype IN ('p', 'u', 'x')
  )
ORDER BY n.nspname, t.relname, ic.relname;
"""

_DB_FOREIGN_KEYS_SQL = f"""
SELECT n.nspname,
       c.relname,
       k.conname,
       ARRAY(
           SELECT a.attname
           FROM unnest(k.conkey) WITH ORDINALITY AS u(attnum, ord)
           JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = u.attnum
           ORDER BY u.ord
       ) AS local_cols,
       rn.nspname AS ref_schema,
       rc.relname AS ref_table,
       ARRAY(
           SELECT ra.attname
           FROM unnest(k.confkey) WITH ORDINALITY AS u(attnum, ord)
           JOIN pg_attribute ra ON ra.attrelid = rc.oid AND ra.attnum = u.attnum
           ORDER BY u.ord
       ) AS ref_cols,
       k.confdeltype::text AS on_delete
FROM pg_constraint k
JOIN pg_class c ON c.oid = k.conrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_class rc ON rc.oid = k.confrelid
JOIN pg_namespace rn ON rn.oid = rc.relnamespace
WHERE k.contype = 'f'
  AND c.relkind IN ('r', 'p')
  AND {_USER_SCHEMA_SQL}
  AND c.relname <> 'alembic_version'
  AND NOT {_OWNED_BY_EXTENSION_SQL.format(catalog="pg_class", oid="c.oid")}
ORDER BY n.nspname, c.relname, k.conname;
"""

_RELKIND_NAMES = {"r": "table", "p": "table", "v": "view", "m": "matview"}
_KIND_LABELS = {
    "table": "table",
    "view": "view",
    "matview": "materialized view",
    "schema": "schema",
}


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


def _fetch_db_constraints(
    cur: Any,
) -> tuple[
    dict[tuple[str, str], list[tuple[str, tuple[str, ...], str]]],
    dict[tuple[str, str], list[tuple[str, tuple[str, ...], str, str]]],
    dict[tuple[str, str], list[tuple[str, str]]],
]:
    """Read UNIQUE constraints, standalone unique indexes, and CHECK constraints per table."""
    cur.execute(_DB_UNIQUE_CONSTRAINTS_SQL)
    unique_constraints: dict[tuple[str, str], list[tuple[str, tuple[str, ...], str]]] = {}
    for schema_name, table_name, con_name, col_names, definition in cur.fetchall():
        key = (str(schema_name), str(table_name))
        cols = tuple(str(c) for c in (col_names or ()))
        unique_constraints.setdefault(key, []).append((str(con_name), cols, str(definition or "")))

    cur.execute(_DB_UNIQUE_INDEXES_SQL)
    unique_indexes: dict[tuple[str, str], list[tuple[str, tuple[str, ...], str, str]]] = {}
    for schema_name, table_name, idx_name, key_exprs, definition, predicate in cur.fetchall():
        key = (str(schema_name), str(table_name))
        exprs = tuple(str(e) for e in (key_exprs or ()))
        unique_indexes.setdefault(key, []).append(
            (str(idx_name), exprs, str(definition or ""), str(predicate or ""))
        )

    cur.execute(_CATALOG_CHECKS_SQL)
    checks: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for schema_name, table_name, con_name, definition in cur.fetchall():
        key = (str(schema_name), str(table_name))
        checks.setdefault(key, []).append((str(con_name), str(definition or "")))

    return unique_constraints, unique_indexes, checks


_ForeignKeyRow = tuple[str, str, str, tuple[str, ...], str, str, tuple[str, ...], str]


def _fetch_db_foreign_keys(cur: Any) -> list[_ForeignKeyRow]:
    """Read live FOREIGN KEY constraints with resolved column names and ON DELETE action."""
    cur.execute(_DB_FOREIGN_KEYS_SQL)
    out: list[_ForeignKeyRow] = []
    for (
        schema_name,
        table_name,
        con_name,
        local_cols,
        ref_schema,
        ref_table,
        ref_cols,
        on_delete,
    ) in cur.fetchall():
        out.append(
            (
                str(schema_name),
                str(table_name),
                str(con_name),
                tuple(str(c) for c in (local_cols or ())),
                str(ref_schema),
                str(ref_table),
                tuple(str(c) for c in (ref_cols or ())),
                str(on_delete or ""),
            )
        )
    return out


_TYPE_ALIASES: dict[str, str] = {
    "int": "integer",
    "int4": "integer",
    "integer": "integer",
    "serial": "integer",
    "serial4": "integer",
    "int2": "smallint",
    "smallint": "smallint",
    "smallserial": "smallint",
    "serial2": "smallint",
    "int8": "bigint",
    "bigint": "bigint",
    "bigserial": "bigint",
    "serial8": "bigint",
    "bool": "boolean",
    "boolean": "boolean",
    "varchar": "varchar",
    "character varying": "varchar",
    "nvarchar": "varchar",
    "string": "varchar",
    "text": "text",
    "unicodetext": "text",
    "char": "char",
    "character": "char",
    "bpchar": "char",
    "float": "double precision",
    "float8": "double precision",
    "double precision": "double precision",
    "double": "double precision",
    "float4": "real",
    "real": "real",
    "numeric": "numeric",
    "decimal": "numeric",
    "timestamp": "timestamp without time zone",
    "timestamp without time zone": "timestamp without time zone",
    "datetime": "timestamp without time zone",
    "timestamptz": "timestamp with time zone",
    "timestamp with time zone": "timestamp with time zone",
    "time": "time without time zone",
    "time without time zone": "time without time zone",
    "timetz": "time with time zone",
    "time with time zone": "time with time zone",
    "bytea": "bytea",
    "blob": "bytea",
    "largebinary": "bytea",
}

_TYPE_ARGS_RE = re.compile(r"\A(.+?)\s*\(\s*([^)]+)\s*\)(?:\s+(with(?:out)?\s+time\s+zone))?\Z")
_SQL_STRING_LIT_RE = re.compile(r"('(?:''|[^'])*')")
_PG_CAST_RE = re.compile(
    r"::\s*(?:"
    r"character\s+varying|double\s+precision|"
    r"timestamp(?:\s*\([^)]*\))?\s+with(?:out)?\s+time\s+zone|"
    r"time(?:\s*\([^)]*\))?\s+with(?:out)?\s+time\s+zone|"
    r"[a-z_][a-z0-9_.]*"
    r")(?:\s*\([^)]*\))?(?:\s*\[\s*\])*"
)
_LIT_TOKEN = r"\x00lit\d+\x00"
_LIT_TOKEN_RE = re.compile(r"\x00lit(\d+)\x00")
_ANY_ARRAY_RE = re.compile(
    r"([a-z_][a-z0-9_.]*)\s*=\s*any\s*\(\s*"
    r"(?:\(\s*array\s*\[([^\]']+)\]\s*\)|array\s*\[([^\]']+)\])"
    r"\s*\)"
)
_WRAPPED_ATOM_RE = re.compile(
    rf"(?<![a-z0-9_])\(\s*(-?\d+(?:\.\d+)?|{_LIT_TOKEN}|[a-z_][a-z0-9_.]*)\s*\)"
)
_WRAPPED_CMP_RE = re.compile(
    rf"(?<![a-z0-9_])\(\s*"
    rf"([a-z_][a-z0-9_.]*\s*(?:>=|<=|<>|!=|=|>|<)\s*(?:{_LIT_TOKEN}|-?\d+(?:\.\d+)?|true|false|null))"
    rf"\s*\)"
)

_PG_DIALECT_CACHE: list[Any] = []


def _pg_dialect() -> Any | None:
    if not _PG_DIALECT_CACHE:
        try:
            pg_mod = importlib.import_module("sqlalchemy.dialects.postgresql")
            _PG_DIALECT_CACHE.append(pg_mod.dialect())
        except ImportError:
            _PG_DIALECT_CACHE.append(None)
    return _PG_DIALECT_CACHE[0]


def _compile_column_type(col_type: Any, *, table_schema: str = "public") -> str:
    """Compile a SQLAlchemy column type (or stub) to a PostgreSQL-comparable type string."""
    enum_type = _unwrap_native_enum(col_type)
    if enum_type is not None and getattr(col_type, "item_type", None) is None:
        enum_schema = str(getattr(enum_type, "schema", None) or table_schema)
        return f"{enum_schema}.{enum_type.name}"
    if hasattr(col_type, "compile"):
        dialect = _pg_dialect()
        try:
            return str(col_type.compile(dialect=dialect) if dialect is not None else col_type)
        except (AttributeError, NotImplementedError, TypeError):
            pass
    return str(getattr(col_type, "name", None) or type(col_type).__name__)


def _parse_column_type(raw: str) -> tuple[str, tuple[int | str, ...], int]:
    """Parse a SQL type string into ``(canonical_base, args, array_dims)``."""
    text = " ".join(raw.strip().lower().split())
    array_dims = 0
    while text.endswith("[]"):
        array_dims += 1
        text = text[:-2].strip()
    args: tuple[int | str, ...] = ()
    match = _TYPE_ARGS_RE.fullmatch(text)
    if match:
        base_head, raw_args, tz_suffix = match.groups()
        base = f"{base_head.strip()} {' '.join(tz_suffix.split())}" if tz_suffix else base_head
        parsed_args: list[int | str] = []
        for part in raw_args.split(","):
            token = part.strip()
            parsed_args.append(int(token) if token.isdigit() else token)
        args = tuple(parsed_args)
    else:
        base = text
    base = re.sub(r'"([a-z_][a-z0-9_]*)"', r"\1", base.strip())
    if base == "float" and len(args) == 1 and isinstance(args[0], int):
        return ("real" if args[0] <= 24 else "double precision"), (), array_dims
    canonical = _TYPE_ALIASES.get(base, base)
    return canonical, args, array_dims


def _column_type_mismatch(
    expected_raw: str, actual_raw: str, *, table_schema: str = "public"
) -> str | None:
    """Return a mismatch description if ``actual_raw`` is incompatible with ``expected_raw``."""
    exp_base, exp_args, exp_dims = _parse_column_type(expected_raw)
    act_base, act_args, act_dims = _parse_column_type(actual_raw)
    if exp_dims != act_dims:
        return f"{expected_raw} -> {actual_raw}"
    # Unqualified enum name on the table's own schema matches the qualified form.
    prefix = f"{table_schema.lower()}."
    if exp_base.startswith(prefix) and "." not in act_base and exp_base == f"{prefix}{act_base}":
        act_base = exp_base
    elif act_base.startswith(prefix) and "." not in exp_base and act_base == f"{prefix}{exp_base}":
        exp_base = act_base

    string_family = {"varchar", "text"}
    if exp_base in string_family and act_base in string_family:
        exp_len = exp_args[0] if (exp_base == "varchar" and len(exp_args) == 1) else None
        act_len = act_args[0] if (act_base == "varchar" and len(act_args) == 1) else None
        if act_len is None:
            return None
        if exp_len is None:
            return f"{expected_raw} -> {actual_raw} (string length narrowed)"
        if isinstance(exp_len, int) and isinstance(act_len, int):
            if act_len >= exp_len:
                return None
            return f"{expected_raw} -> {actual_raw} (string length narrowed)"
        return None if exp_len == act_len else f"{expected_raw} -> {actual_raw}"

    if exp_base != act_base:
        return f"{expected_raw} -> {actual_raw}"

    if exp_base == "char":
        if not act_args:
            return None
        if not exp_args:
            return f"{expected_raw} -> {actual_raw} (string length narrowed)"
        if isinstance(exp_args[0], int) and isinstance(act_args[0], int):
            return (
                None
                if act_args[0] >= exp_args[0]
                else f"{expected_raw} -> {actual_raw} (string length narrowed)"
            )
    if exp_base == "numeric":
        if not act_args:
            return None
        if not exp_args:
            return f"{expected_raw} -> {actual_raw} (numeric precision narrowed)"
        if all(isinstance(v, int) for v in (*exp_args, *act_args)):
            exp_p = int(exp_args[0])
            exp_s = int(exp_args[1]) if len(exp_args) > 1 else 0
            act_p = int(act_args[0])
            act_s = int(act_args[1]) if len(act_args) > 1 else 0
            if act_s >= exp_s and (act_p - act_s) >= (exp_p - exp_s):
                return None
            return f"{expected_raw} -> {actual_raw} (numeric precision narrowed)"
    if exp_base in {
        "timestamp without time zone",
        "timestamp with time zone",
        "time without time zone",
        "time with time zone",
    }:
        if (
            exp_args
            and act_args
            and isinstance(exp_args[0], int)
            and isinstance(act_args[0], int)
            and act_args[0] < exp_args[0]
        ):
            return f"{expected_raw} -> {actual_raw} (precision narrowed)"
        return None
    if exp_args == act_args:
        return None
    return f"{expected_raw} -> {actual_raw}"


def _strip_outer_parens(expr: str) -> str:
    text = expr.strip()
    while text.startswith("(") and text.endswith(")"):
        depth = 0
        in_quote = False
        matches_end = False
        i = 0
        while i < len(text):
            ch = text[i]
            if ch == "'":
                if in_quote and i + 1 < len(text) and text[i + 1] == "'":
                    i += 2
                    continue
                in_quote = not in_quote
            elif not in_quote:
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        matches_end = i == len(text) - 1
                        break
            i += 1
        if matches_end:
            text = text[1:-1].strip()
        else:
            break
    return text


def _normalize_sql_expr(raw: str, *, table_name: str = "") -> str:
    """Normalize a CHECK or index expression while preserving single-quoted string literals."""
    table_prefix_re = re.compile(rf"\b{re.escape(table_name.lower())}\.") if table_name else None
    literals: list[str] = []

    def _stash_literal(match: re.Match[str]) -> str:
        token = f"\x00lit{len(literals)}\x00"
        literals.append(match.group(0))
        return token

    text = _SQL_STRING_LIT_RE.sub(_stash_literal, raw.strip()).lower()
    text = re.sub(r'"([a-z_][a-z0-9_]*)"', r"\1", text)
    text = _PG_CAST_RE.sub("", text)
    if table_prefix_re is not None:
        text = table_prefix_re.sub("", text)
    text = " ".join(text.split())
    text = re.sub(r"\Acheck\s+", "", text)
    for _ in range(4):
        prev = text
        text = _strip_outer_parens(text)
        text = _WRAPPED_ATOM_RE.sub(r"\1", text)
        text = _WRAPPED_CMP_RE.sub(r"\1", text)
        text = _ANY_ARRAY_RE.sub(
            lambda m: f"{m.group(1)} in ({(m.group(2) or m.group(3)).strip()})", text
        )
        if text == prev:
            break
    text = " ".join(text.split())
    return _LIT_TOKEN_RE.sub(lambda m: literals[int(m.group(1))], text)


def _is_pg_auto_not_null_check(
    table_name: str, con_name: str, definition: str, *, nullable_columns: Collection[str] = ()
) -> bool:
    """Return True for a PostgreSQL auto-generated ``<table>_<col>_not_null`` CHECK
    on a column that is already non-nullable in the older metadata.
    """
    prefix = f"{table_name}_"
    suffix = "_not_null"
    if not (con_name.startswith(prefix) and con_name.endswith(suffix)):
        return False
    col_name = con_name[len(prefix) : -len(suffix)]
    if not col_name or col_name.lower() in {c.lower() for c in nullable_columns}:
        return False
    return (
        _normalize_sql_expr(definition, table_name=table_name) == f"{col_name.lower()} is not null"
    )


def _compile_sa_expr(expr: Any, *, literal_binds: bool = False) -> str:
    if hasattr(expr, "compile"):
        dialect = _pg_dialect()
        kwargs: dict[str, Any] = {}
        if dialect is not None:
            kwargs["dialect"] = dialect
        if literal_binds:
            kwargs["compile_kwargs"] = {"literal_binds": True}
        try:
            return str(expr.compile(**kwargs))
        except (AttributeError, NotImplementedError, TypeError):
            pass
    return str(expr)


class _TableCompatExpectation:
    __slots__ = (
        "column_types",
        "nullable_columns",
        "columns_with_server_default",
        "unique_keys",
        "foreign_keys",
        "checks",
        "raw_checks",
    )

    def __init__(
        self,
        column_types: dict[str, str],
        nullable_columns: set[str],
        unique_keys: set[tuple[frozenset[str], bool, str]],
        checks: set[str],
        raw_checks: tuple[str, ...] = (),
        columns_with_server_default: frozenset[str] = frozenset(),
        foreign_keys: frozenset[tuple[tuple[str, ...], str, str, tuple[str, ...]]] = frozenset(),
    ) -> None:
        self.column_types = column_types
        self.nullable_columns = nullable_columns
        self.columns_with_server_default = columns_with_server_default
        self.unique_keys = unique_keys
        self.foreign_keys = foreign_keys
        self.checks = checks
        self.raw_checks = raw_checks


def _has_pg_serial_default(table: Any, col: Any, col_type_raw: str) -> bool:
    """Return True when SQLAlchemy compiles ``col`` to a PostgreSQL SERIAL/auto-increment column."""
    if _parse_column_type(col_type_raw)[0] not in {"smallint", "integer", "bigint"}:
        return False
    if hasattr(table, "autoincrement_column"):
        return getattr(table, "autoincrement_column", None) is col
    if not getattr(col, "primary_key", False):
        return False
    if getattr(col, "autoincrement", "auto") in (False, "ignore_fk"):
        return False
    if getattr(col, "foreign_keys", ()):
        return False
    pk = getattr(table, "primary_key", None)
    pk_cols = getattr(pk, "columns", ()) if pk is not None else ()
    return len(pk_cols) <= 1


def _parse_fk_element(
    element: Any,
    *,
    table_schema: str,
    default_schema: str,
    metadata: Any,
) -> tuple[str, str, str, str] | None:
    """Extract lowercased ``(local_col, ref_schema, ref_table, ref_col)`` from a FK element."""
    parent = getattr(element, "parent", None)
    local_col = getattr(parent, "name", None)
    target = getattr(element, "target_fullname", None)
    if not local_col or not target:
        return None
    parts = str(target).split(".")
    if len(parts) == 3:
        ref_schema, ref_table, ref_col = parts
    elif len(parts) == 2:
        ref_table, ref_col = parts
        meta_tables = getattr(metadata, "tables", None)
        if isinstance(meta_tables, Mapping) and ref_table in meta_tables:
            ref_obj_schema = getattr(meta_tables[ref_table], "schema", None)
            ref_schema = str(ref_obj_schema or default_schema)
        else:
            ref_schema = table_schema
    else:
        return None
    return (
        str(local_col).lower(),
        ref_schema.lower(),
        ref_table.lower(),
        ref_col.lower(),
    )


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _canonicalize_checks_with_pg(
    database_url: str,
    connect_timeout: float,
    pending_by_table: Mapping[tuple[str, str], Sequence[str]],
) -> dict[tuple[str, str], set[str]]:
    """Ask PostgreSQL to deparse unmatched declared CHECK expressions inside rolled-back
    savepoints on ``pg_temp``. Returns normalized deparsed definitions per table.

    Never commits; on read-only/restricted databases it returns gracefully so callers fall
    back to normalized-text comparison.
    """
    if not pending_by_table:
        return {}
    psycopg = require_optional("psycopg", extra="postgres")
    dsn = normalize_postgres_dsn(database_url)
    timeout_arg = ceil_min_one(connect_timeout)
    target_dsn, opts = merge_postgres_options(dsn, f"-c statement_timeout={timeout_arg * 1000}")
    pg_errors = getattr(psycopg, "errors", None)
    abort_exc_types = tuple(
        cls
        for cls in (
            getattr(pg_errors, "ReadOnlySqlTransaction", None),
            getattr(pg_errors, "InsufficientPrivilege", None),
            getattr(pg_errors, "FeatureNotSupported", None),
        )
        if cls is not None
    )
    psycopg_error_cls = getattr(psycopg, "Error", Exception)
    try:
        conn = psycopg.connect(target_dsn, connect_timeout=timeout_arg, options=opts)
    except Exception:  # noqa: BLE001
        return {}
    out: dict[tuple[str, str], set[str]] = {}
    try:
        with conn.cursor() as cur:
            for (schema_name, table_name), raw_checks in sorted(pending_by_table.items()):
                qualified = f"{_quote_ident(schema_name)}.{_quote_ident(table_name)}"
                deparsed: set[str] = set()
                aborted = False
                for raw_sqltext in raw_checks:
                    try:
                        cur.execute("SAVEPOINT _sdk_check_sp")
                        cur.execute(
                            'CREATE TEMP TABLE pg_temp."_sdk_check_cmp" '
                            f"(LIKE {qualified}) ON COMMIT DROP"
                        )
                        cur.execute(
                            'ALTER TABLE pg_temp."_sdk_check_cmp" '
                            f'ADD CONSTRAINT "_sdk_c" CHECK ({raw_sqltext})'
                        )
                        cur.execute("SET LOCAL search_path TO pg_catalog")
                        cur.execute(
                            "SELECT pg_catalog.pg_get_constraintdef(k.oid) "
                            "FROM pg_catalog.pg_constraint k "
                            "WHERE k.conrelid = pg_catalog.to_regclass("
                            "'pg_temp.\"_sdk_check_cmp\"') "
                            "AND k.conname = '_sdk_c'"
                        )
                        row = cur.fetchone()
                        if row and row[0]:
                            deparsed.add(_normalize_sql_expr(str(row[0]), table_name=table_name))
                    except abort_exc_types:
                        aborted = True
                        with contextlib.suppress(Exception):
                            cur.execute("ROLLBACK TO SAVEPOINT _sdk_check_sp")
                            cur.execute("RELEASE SAVEPOINT _sdk_check_sp")
                        break
                    except psycopg_error_cls:
                        with contextlib.suppress(Exception):
                            cur.execute("ROLLBACK TO SAVEPOINT _sdk_check_sp")
                            cur.execute("RELEASE SAVEPOINT _sdk_check_sp")
                        continue
                    with contextlib.suppress(Exception):
                        cur.execute("ROLLBACK TO SAVEPOINT _sdk_check_sp")
                        cur.execute("RELEASE SAVEPOINT _sdk_check_sp")
                if deparsed:
                    out[(schema_name, table_name)] = deparsed
                if aborted:
                    break
    except Exception:  # noqa: BLE001
        return out
    finally:
        with contextlib.suppress(Exception):
            conn.rollback()
        with contextlib.suppress(Exception):
            conn.close()
    return out


def _extract_metadata_compat(
    metadata: Any, *, default_schema: str = "public"
) -> dict[tuple[str, str], _TableCompatExpectation]:
    """Extract column types, nullability, defaults, unique keys, FKs, and CHECKs from metadata."""
    out: dict[tuple[str, str], _TableCompatExpectation] = {}
    if metadata is None or not hasattr(metadata, "tables"):
        return out
    for table_key, table in metadata.tables.items():
        schema_name = str(getattr(table, "schema", None) or default_schema)
        table_name = str(getattr(table, "name", None) or str(table_key).rsplit(".", 1)[-1])
        column_types: dict[str, str] = {}
        nullable_columns: set[str] = set()
        columns_with_server_default: set[str] = set()
        for col in table.columns:
            col_name = str(getattr(col, "name", None) or str(col))
            col_type_raw = _compile_column_type(col.type, table_schema=schema_name)
            column_types[col_name] = col_type_raw
            # Only flag columns whose metadata explicitly declares nullable=True (avoids false
            # positives on minimal test stubs that omit the attribute altogether).
            col_nullable = getattr(col, "nullable", None)
            if col_nullable is True:
                nullable_columns.add(col_name)
            elif (
                getattr(col, "server_default", None) is not None
                or getattr(col, "identity", None) is not None
                or getattr(col, "computed", None) is not None
                or _has_pg_serial_default(table, col, col_type_raw)
            ):
                columns_with_server_default.add(col_name)

        unique_keys: set[tuple[frozenset[str], bool, str]] = set()
        foreign_keys: set[tuple[tuple[str, ...], str, str, tuple[str, ...]]] = set()
        checks: set[str] = set()
        raw_checks: list[str] = []
        for constraint in getattr(table, "constraints", ()):
            cname = type(constraint).__name__
            if cname in {"UniqueConstraint", "PrimaryKeyConstraint"}:
                cols = frozenset(
                    str(getattr(c, "name", c)).lower() for c in getattr(constraint, "columns", ())
                )
                nnd = False
                if cname == "UniqueConstraint":
                    pg_opts = getattr(constraint, "dialect_options", {}).get("postgresql", {})
                    nnd = bool(pg_opts.get("nulls_not_distinct"))
                if cols:
                    unique_keys.add((cols, nnd, ""))
            elif cname == "ForeignKeyConstraint":
                local_cols: list[str] = []
                ref_cols: list[str] = []
                ref_schemas: set[str] = set()
                ref_tables: set[str] = set()
                valid = True
                for element in getattr(constraint, "elements", ()):
                    parsed = _parse_fk_element(
                        element,
                        table_schema=schema_name,
                        default_schema=default_schema,
                        metadata=metadata,
                    )
                    if parsed is None:
                        valid = False
                        break
                    local_col, ref_schema, ref_table, ref_col = parsed
                    local_cols.append(local_col)
                    ref_schemas.add(ref_schema)
                    ref_tables.add(ref_table)
                    ref_cols.append(ref_col)
                if valid and local_cols and len(ref_schemas) == 1 and len(ref_tables) == 1:
                    foreign_keys.add(
                        (
                            tuple(local_cols),
                            next(iter(ref_schemas)),
                            next(iter(ref_tables)),
                            tuple(ref_cols),
                        )
                    )
            elif cname == "CheckConstraint":
                sqltext = getattr(constraint, "sqltext", None)
                if sqltext is not None:
                    raw_text = _compile_sa_expr(sqltext, literal_binds=True)
                    norm = _normalize_sql_expr(raw_text, table_name=table_name)
                    if norm:
                        checks.add(norm)
                        raw_checks.append(raw_text)

        table_col_ids = {id(col) for col in table.columns}
        for index in getattr(table, "indexes", ()):
            if not getattr(index, "unique", False):
                continue
            exprs: set[str] = set()
            for expr in getattr(index, "expressions", ()):
                if id(expr) in table_col_ids and getattr(expr, "name", None):
                    exprs.add(str(expr.name).lower())
                else:
                    exprs.add(
                        _normalize_sql_expr(
                            _compile_sa_expr(expr, literal_binds=True), table_name=table_name
                        )
                    )
            pg_opts = getattr(index, "dialect_options", {}).get("postgresql", {})
            nnd = bool(pg_opts.get("nulls_not_distinct"))
            where_clause = pg_opts.get("where")
            pred = (
                _normalize_sql_expr(
                    _compile_sa_expr(where_clause, literal_binds=True), table_name=table_name
                )
                if where_clause is not None
                else ""
            )
            if exprs:
                unique_keys.add((frozenset(exprs), nnd, pred))

        out[(schema_name, table_name)] = _TableCompatExpectation(
            column_types=column_types,
            nullable_columns=nullable_columns,
            columns_with_server_default=frozenset(columns_with_server_default),
            unique_keys=unique_keys,
            foreign_keys=frozenset(foreign_keys),
            checks=checks,
            raw_checks=tuple(raw_checks),
        )
    return out


class CatalogColumn(ContractModel):
    name: str
    type: str
    not_null: bool = False
    # The default expression, or ``GENERATED AS IDENTITY``; empty for none.
    default: str = ""


class CatalogRelation(ContractModel):
    schema_name: str
    name: str
    kind: Literal["table", "view", "matview"]
    columns: tuple[CatalogColumn, ...] = ()


class CatalogCheck(ContractModel):
    schema_name: str
    table_name: str
    name: str
    definition: str


class CatalogGrant(ContractModel):
    kind: Literal["schema", "table", "view", "matview"]
    schema_name: str
    # Empty for a schema.
    object_name: str = ""
    role: str
    privilege: str


class CatalogSnapshot(ContractModel):
    """The catalog of a database at one point: tables, views, columns, CHECK constraints, grants.

    ``check-schema --write-snapshot`` writes it and ``--against`` compares a database with it.
    """

    format: Literal[1]
    relations: tuple[CatalogRelation, ...]
    checks: tuple[CatalogCheck, ...]
    grants: tuple[CatalogGrant, ...]


def _read_catalog(cur: Any) -> CatalogSnapshot:
    """Read the catalog snapshot with the cursor of a read-only connection."""
    # `format_type` and `pg_get_expr` print a name without its schema when the search path shows
    # it: with only pg_catalog on the path every user object is qualified, so a role or database
    # `search_path` setting cannot change a type or a default between two snapshots.
    cur.execute("SET search_path TO pg_catalog")
    cur.execute(_CATALOG_RELATIONS_SQL)
    relations: dict[tuple[str, str], tuple[str, list[CatalogColumn]]] = {}
    for schema_name, rel_name, relkind, col_name, col_type, not_null, default in cur.fetchall():
        key = (str(schema_name), str(rel_name))
        columns = relations.setdefault(key, (_RELKIND_NAMES[str(relkind)], []))[1]
        if col_name is not None:
            columns.append(
                CatalogColumn(
                    name=str(col_name),
                    type=str(col_type),
                    not_null=bool(not_null),
                    default=str(default or ""),
                )
            )
    cur.execute(_CATALOG_CHECKS_SQL)
    checks = tuple(
        CatalogCheck(
            schema_name=str(schema_name),
            table_name=str(table_name),
            name=str(name),
            definition=str(definition),
        )
        for schema_name, table_name, name, definition in cur.fetchall()
    )
    cur.execute(_CATALOG_GRANTS_SQL)
    grants = tuple(
        CatalogGrant(
            kind=kind,
            schema_name=str(schema_name),
            object_name=str(object_name),
            role=str(role),
            privilege=str(privilege),
        )
        for kind, schema_name, object_name, role, privilege in cur.fetchall()
    )
    return CatalogSnapshot(
        format=1,
        relations=tuple(
            CatalogRelation(
                schema_name=schema_name, name=rel_name, kind=kind, columns=tuple(columns)
            )
            for (schema_name, rel_name), (kind, columns) in relations.items()
        ),
        checks=checks,
        grants=grants,
    )


def load_catalog_snapshot(path: str | Path) -> CatalogSnapshot:
    """Read a snapshot file that ``write_catalog_snapshot`` wrote."""
    try:
        snapshot = CatalogSnapshot.model_validate_json(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise GateNotEvaluated(f"snapshot {path} cannot be read: {exc}") from None
    if not snapshot.relations:
        raise GateNotEvaluated(f"snapshot {path} holds no table or view: it compares nothing")
    return snapshot


def compare_catalogs(
    older: CatalogSnapshot,
    newer: CatalogSnapshot,
    *,
    ignore_tables: Collection[tuple[str, str]] = (),
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Name what the release of ``older`` loses on the database of ``newer``.

    Returns ``(lost, review)``. ``lost`` blocks: a table, view or column of ``older`` that is
    gone, a column whose type changed, a NOT NULL column without a default that an existing
    table gained (the older release does not write it), and a schema grant that is gone.
    ``review`` does not block: a CHECK constraint that is new or changed, a column that now
    needs a value, and a table or view grant that is gone. An object that is gone is named once:
    its columns, constraints and grants are not.
    """
    ignored = {(str(s), str(t)) for s, t in ignore_tables}

    def relations(snapshot: CatalogSnapshot) -> dict[tuple[str, str], CatalogRelation]:
        return {
            (r.schema_name, r.name): r
            for r in snapshot.relations
            if (r.schema_name, r.name) not in ignored
        }

    before, after = relations(older), relations(newer)
    lost: list[str] = []
    review: list[str] = []
    gone: set[tuple[str, str]] = set()
    for key, old in sorted(before.items()):
        new = after.get(key)
        name = f"{key[0]}.{key[1]}"
        if new is None or new.kind != old.kind:
            gone.add(key)
            lost.append(f"lost {_KIND_LABELS[old.kind]} {name}")
            continue
        new_columns = {c.name: c for c in new.columns}
        for column in old.columns:
            now = new_columns.get(column.name)
            if now is None:
                lost.append(f"lost column {name}.{column.name}")
            elif now.type != column.type:
                lost.append(f"type of {name}.{column.name}: {column.type} -> {now.type}")
            elif now.not_null and not now.default and not (column.not_null and not column.default):
                review.append(f"{name}.{column.name} now needs a value (NOT NULL, no default)")
        if old.kind == "table":
            old_columns = {c.name for c in old.columns}
            lost.extend(
                f"new NOT NULL column without default {name}.{c.name}"
                for c in new.columns
                if c.name not in old_columns and c.not_null and not c.default
            )
    old_checks = {(c.schema_name, c.table_name, c.name): c.definition for c in older.checks}
    for check in newer.checks:
        key = (check.schema_name, check.table_name)
        if key in ignored or key in gone:
            continue
        previous = old_checks.get((*key, check.name))
        if previous != check.definition:
            state = "is new" if previous is None else "changed"
            review.append(f"CHECK {check.name} of {key[0]}.{key[1]} {state}")
    still_granted = {
        (g.kind, g.schema_name, g.object_name, g.role, g.privilege) for g in newer.grants
    }
    for grant in older.grants:
        if (grant.schema_name, grant.object_name) in ignored | gone:
            continue
        if (grant.kind, grant.schema_name, grant.object_name, grant.role, grant.privilege) in (
            still_granted
        ):
            continue
        target = (
            grant.schema_name
            if grant.kind == "schema"
            else f"{grant.schema_name}.{grant.object_name}"
        )
        # A schema revoke takes the whole schema from a role. A table revoke narrows one
        # object, and a least-privilege change does that on purpose (truealpha effe4f80).
        (lost if grant.kind == "schema" else review).append(
            f"revoked {grant.privilege} on {_KIND_LABELS[grant.kind]} {target} from {grant.role}"
        )
    return tuple(lost), tuple(review)


def _inspect_alembic_revisions(
    cur: Any,
    *,
    alembic_config_path: str | None = None,
    default_schema: str = "public",
) -> tuple[bool, tuple[str, ...], tuple[str, ...]]:
    """Return ``(pending, current_revisions, unknown_revisions)`` for ``alembic_version``."""
    if not alembic_config_path:
        return False, (), ()
    if not _IDENT_RE.fullmatch(default_schema):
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
        return bool(expected_heads), (), ()
    cur.execute(f'SELECT version_num FROM "{default_schema}"."alembic_version"')
    current_revisions = tuple(sorted(str(row[0]) for row in cur.fetchall() if row and row[0]))
    unknown: tuple[str, ...] = ()
    if current_revisions:
        if hasattr(script, "walk_revisions"):
            known = {
                str(rev.revision)
                for rev in script.walk_revisions()
                if getattr(rev, "revision", None)
            }
            unknown = tuple(rev for rev in current_revisions if rev not in known)
        elif hasattr(script, "get_revision"):
            missing: list[str] = []
            for rev in current_revisions:
                try:
                    found = script.get_revision(rev)
                except Exception:  # noqa: BLE001
                    found = None
                if found is None:
                    missing.append(rev)
            unknown = tuple(missing)
    return expected_heads != current_revisions, current_revisions, unknown


def _check_alembic_pending(
    cur: Any,
    *,
    alembic_config_path: str | None = None,
    default_schema: str = "public",
) -> bool:
    pending, _current, _unknown = _inspect_alembic_revisions(
        cur,
        alembic_config_path=alembic_config_path,
        default_schema=default_schema,
    )
    return pending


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
    # What the older release loses on the database (blocks), and what to review (does not).
    catalog_changes: tuple[str, ...] = ()
    catalog_review: tuple[str, ...] = ()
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
    target_supports_start_schema: bool = False,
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
      ``server_default`` block with class C; if ``target_supports_start_schema`` is false,
      return class C with an empty ``blocking_reason`` (exit 0) so safe additive deploys
      proceed while ``infra2`` refuses automatic rollback to an older release without
      ``start-schema``. The migration adds the rest.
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
        if not target_supports_start_schema:
            return ROLLBACK_CLASS_C, ""
        return ROLLBACK_CLASS_A, ""
    drift = [*missing_tables, *missing_enums, *missing_columns, *extra_breaks_code]
    if drift:
        return (
            ROLLBACK_CLASS_A,
            f"no migration is pending and the database differs: {_name_list(drift)}",
        )
    return ROLLBACK_CLASS_A, ""


_T = TypeVar("_T")


def _read_database(database_url: str, connect_timeout: float, read: Callable[[Any], _T]) -> _T:
    """Run ``read`` with the cursor of a read-only connection; every failure is "not evaluated"."""
    psycopg = require_optional("psycopg", extra="postgres")
    dsn = normalize_postgres_dsn(database_url)
    timeout_arg = ceil_min_one(connect_timeout)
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
            return read(cur)
    except Exception as exc:  # noqa: BLE001
        raise GateNotEvaluated(redact_value(exc, extra_secrets=(database_url, dsn))) from None


def write_catalog_snapshot(
    database_url: str,
    path: str | Path,
    *,
    connect_timeout: float = _DEFAULT_TIMEOUT_SECONDS,
) -> CatalogSnapshot:
    """Read the catalog of the database and write it to ``path`` as JSON."""
    connect_timeout = validate_positive_float(connect_timeout, label="connect_timeout")
    if not database_url.strip():
        raise GateNotEvaluated("DATABASE_URL is required")
    snapshot = _read_database(database_url, connect_timeout, _read_catalog)
    if not snapshot.relations:
        raise GateNotEvaluated(
            "the database holds no user table or view: a snapshot of nothing compares nothing"
        )
    try:
        Path(path).write_text(
            json.dumps(snapshot.to_dict(), indent=1, sort_keys=True) + "\n", encoding="utf-8"
        )
    except OSError as exc:
        raise GateNotEvaluated(f"snapshot {path} cannot be written: {exc}") from None
    return snapshot


def check_schema(
    database_url: str = "",
    *,
    metadata: Any = None,
    expected_tables: Mapping[tuple[str, str], Mapping[str, str]] | None = None,
    expected_enums: Sequence[EnumSchemaSpec] = (),
    alembic_config_path: str | None = None,
    against: CatalogSnapshot | None = None,
    default_schema: str = "public",
    connect_timeout: float = _DEFAULT_TIMEOUT_SECONDS,
    ignore_tables: Collection[tuple[str, str]] = (),
    target_supports_start_schema: bool = False,
    assume_no_pending_migration: bool = False,
) -> SchemaDiffReport:
    """Compare the code and the older release (``against``) with the database."""
    connect_timeout = validate_positive_float(connect_timeout, label="connect_timeout")
    if (
        metadata is None
        and not expected_tables
        and not expected_enums
        and not alembic_config_path
        and against is None
    ):
        raise GateNotEvaluated(
            "nothing to compare: give --metadata, --alembic-config, or --against"
        )
    if not database_url.strip():
        raise GateNotEvaluated("DATABASE_URL is required")
    target_tables = _normalize_expected_tables(
        expected_tables, metadata=metadata, default_schema=default_schema
    )
    compat_by_table = (
        _extract_metadata_compat(metadata, default_schema=default_schema)
        if assume_no_pending_migration
        else {}
    )
    unsafe_additive = _unsafe_additive_columns(metadata, default_schema=default_schema)
    merged_enums = list(expected_enums)
    if metadata is not None:
        by_key = {(e.schema_name, e.name): e for e in merged_enums}
        for spec in _enums_from_metadata(metadata, default_schema=default_schema):
            by_key.setdefault((spec.schema_name, spec.name), spec)
        merged_enums = list(by_key.values())

    def read(cur: Any) -> tuple[Any, ...]:
        if assume_no_pending_migration:
            cur.execute("SET search_path TO pg_catalog")
        live_enums, extension_enums = _fetch_db_enums(cur)
        live_tables, needs_value, extension_tables = _fetch_db_columns(cur)
        unique_constraints: dict[tuple[str, str], list[tuple[str, tuple[str, ...], str]]] = {}
        unique_indexes: dict[tuple[str, str], list[tuple[str, tuple[str, ...], str, str]]] = {}
        checks: dict[tuple[str, str], list[tuple[str, str]]] = {}
        foreign_keys: list[_ForeignKeyRow] = []
        if assume_no_pending_migration:
            unique_constraints, unique_indexes, checks = _fetch_db_constraints(cur)
            foreign_keys = _fetch_db_foreign_keys(cur)
        pending = (
            False
            if assume_no_pending_migration
            else _check_alembic_pending(
                cur,
                alembic_config_path=alembic_config_path,
                default_schema=default_schema,
            )
        )
        catalog = _read_catalog(cur) if against is not None else None
        return (
            live_enums,
            extension_enums,
            live_tables,
            needs_value,
            extension_tables,
            unique_constraints,
            unique_indexes,
            checks,
            foreign_keys,
            pending,
            catalog,
        )

    (
        live_enums,
        extension_enums,
        live_tables,
        needs_value,
        extension_tables,
        live_unique_constraints,
        live_unique_indexes,
        live_checks,
        live_foreign_keys,
        pending,
        catalog,
    ) = _read_database(database_url, connect_timeout, read)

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
    if assume_no_pending_migration and target_tables:
        declared = {key: cols for key, cols in target_tables.items() if key not in ignored}
        declared_model_tables = set(declared) & set(scoped_live_tables)
        declared_model_lower = {(s.lower(), t.lower()) for s, t in declared_model_tables}
        pending_checks_by_table: dict[tuple[str, str], tuple[str, ...]] = {}
        unmatched_checks_by_table: dict[tuple[str, str], list[tuple[str, str, str]]] = {}
        for table_key in sorted(declared_model_tables):
            compat = compat_by_table.get(table_key)
            if compat is None:
                continue
            schema_name, table_name = table_key
            act_cols = scoped_live_tables[table_key]
            for cname in sorted(set(compat.column_types) & set(act_cols)):
                mismatch = _column_type_mismatch(
                    compat.column_types[cname], act_cols[cname], table_schema=schema_name
                )
                if mismatch:
                    extra_breaks_code.append(
                        f"column type {schema_name}.{table_name}.{cname}: {mismatch}"
                    )
                if cname in compat.nullable_columns and (schema_name, table_name, cname) in (
                    needs_value
                ):
                    extra_breaks_code.append(
                        f"column {schema_name}.{table_name}.{cname} changed from nullable "
                        "to NOT NULL without default"
                    )
                if (
                    cname in compat.columns_with_server_default
                    and (
                        schema_name,
                        table_name,
                        cname,
                    )
                    in needs_value
                ):
                    extra_breaks_code.append(
                        f"dropped server default on NOT NULL column "
                        f"{schema_name}.{table_name}.{cname}"
                    )
            for con_name, col_names, definition in live_unique_constraints.get(table_key, ()):
                ukey = (
                    frozenset(c.lower() for c in col_names),
                    "nulls not distinct" in definition.lower(),
                    "",
                )
                if ukey not in compat.unique_keys:
                    extra_breaks_code.append(
                        f"UNIQUE constraint {con_name} on {schema_name}.{table_name} "
                        f"({', '.join(col_names)})"
                    )
            for idx_name, key_exprs, definition, predicate in live_unique_indexes.get(
                table_key, ()
            ):
                ikey = (
                    frozenset(_normalize_sql_expr(e, table_name=table_name) for e in key_exprs),
                    "nulls not distinct" in definition.lower(),
                    _normalize_sql_expr(predicate, table_name=table_name) if predicate else "",
                )
                if ikey not in compat.unique_keys:
                    where_desc = f" WHERE {predicate}" if predicate else ""
                    extra_breaks_code.append(
                        f"unique index {idx_name} on {schema_name}.{table_name} "
                        f"({', '.join(key_exprs)}){where_desc}"
                    )
            unmatched_checks: list[tuple[str, str, str]] = []
            matched_norms: set[str] = set()
            for con_name, definition in live_checks.get(table_key, ()):
                if _is_pg_auto_not_null_check(
                    table_name, con_name, definition, nullable_columns=compat.nullable_columns
                ):
                    continue
                norm_def = _normalize_sql_expr(definition, table_name=table_name)
                if norm_def in compat.checks:
                    matched_norms.add(norm_def)
                else:
                    unmatched_checks.append((con_name, definition, norm_def))
            if unmatched_checks:
                unmatched_checks_by_table[table_key] = unmatched_checks
                if compat.raw_checks:
                    pending_raw = tuple(
                        raw
                        for raw in compat.raw_checks
                        if _normalize_sql_expr(raw, table_name=table_name) not in matched_norms
                    )
                    if pending_raw:
                        pending_checks_by_table[table_key] = pending_raw
        deparsed_by_table = (
            _canonicalize_checks_with_pg(database_url, connect_timeout, pending_checks_by_table)
            if pending_checks_by_table
            else {}
        )
        for table_key, unmatched_checks in sorted(unmatched_checks_by_table.items()):
            schema_name, table_name = table_key
            deparsed = deparsed_by_table.get(table_key, set())
            for con_name, definition, norm_def in unmatched_checks:
                if norm_def not in deparsed:
                    extra_breaks_code.append(
                        f"CHECK constraint {con_name} on {schema_name}.{table_name} ({definition})"
                    )
        for (
            schema_name,
            table_name,
            con_name,
            local_cols,
            ref_schema,
            ref_table,
            ref_cols,
            on_delete,
        ) in live_foreign_keys:
            if (schema_name, table_name) in ignored:
                continue
            if (schema_name, table_name) in declared_model_tables:
                compat = compat_by_table.get((schema_name, table_name))
                if compat is None:
                    continue
                fkey = (
                    tuple(c.lower() for c in local_cols),
                    ref_schema.lower(),
                    ref_table.lower(),
                    tuple(c.lower() for c in ref_cols),
                )
                if fkey not in compat.foreign_keys:
                    extra_breaks_code.append(
                        f"FOREIGN KEY constraint {con_name} on {schema_name}.{table_name} "
                        f"({', '.join(local_cols)}) -> {ref_schema}.{ref_table} "
                        f"({', '.join(ref_cols)})"
                    )
            elif (ref_schema.lower(), ref_table.lower()) in declared_model_lower and (
                on_delete in ("a", "r")
            ):
                extra_breaks_code.append(
                    f"FOREIGN KEY constraint {con_name} on {schema_name}.{table_name} "
                    f"referencing {ref_schema}.{ref_table} blocks deletes"
                )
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
        target_supports_start_schema=target_supports_start_schema,
    )
    checked = ("tables", "columns", "enum_labels") if compares_schema else ()
    if assume_no_pending_migration and compares_schema:
        checked = (
            *checked,
            "column_types",
            "nullability",
            "constraints",
            "foreign_keys",
            "server_defaults",
        )
    catalog_lost: tuple[str, ...] = ()
    catalog_review: tuple[str, ...] = ()
    if against is not None and catalog is not None:
        catalog_lost, catalog_review = compare_catalogs(against, catalog, ignore_tables=ignored)
        checked = (*checked, "catalog_snapshot")
        if catalog_lost:
            catalog_reason = (
                f"the database lost what the older release needs: {_name_list(catalog_lost)}"
            )
            rollback_class = ROLLBACK_CLASS_C
            blocking_reason = (
                f"{blocking_reason}; {catalog_reason}" if blocking_reason else catalog_reason
            )
    return SchemaDiffReport(
        additive_columns=tuple(additive_cols),
        dropped_columns=tuple(dropped_cols),
        new_tables=tuple(new_tables),
        dropped_tables=tuple(dropped_tables),
        enum_discrepancies=enum_diffs,
        catalog_changes=catalog_lost,
        catalog_review=catalog_review,
        migrations_pending=pending,
        migrations_managed=managed or against is not None,
        rollback_class=rollback_class,
        blocking_reason=blocking_reason,
        checked=checked + (("alembic_heads",) if managed else ()),
    )


def _qualified_table(name: str, *, default_schema: str = "public") -> tuple[str, str]:
    schema, sep, table = name.strip().rpartition(".")
    parts = (schema if sep else default_schema, table)
    if not all(_IDENT_RE.fullmatch(part) for part in parts):
        raise ValueError(f"invalid table name {name!r}; use SCHEMA.TABLE")
    return parts


class _SchemaCheckSpec(ContractModel):
    """The ``schema_check`` object of the file that ``--manifest`` names."""

    metadata: str | None = None
    imports: tuple[str, ...] = ()
    alembic_config: str | None = None
    sql_migrations_dir: str | None = None
    ignore_tables: tuple[str, ...] = ()
    image_repository: str | None = None

    @field_validator("metadata")
    @classmethod
    def _validate_metadata(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = value.strip()
        module_name, sep, attr_path = text.partition(":")
        if not sep or not module_name.strip() or not attr_path.strip():
            raise ValueError(f"schema_check.metadata must be 'module:attr', not {value!r}")
        return text

    @field_validator("imports")
    @classmethod
    def _validate_imports(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        cleaned = tuple(item.strip() for item in value)
        if any(not item for item in cleaned):
            raise ValueError("schema_check.imports entries must be non-empty")
        return cleaned

    @field_validator("alembic_config", "sql_migrations_dir", "image_repository")
    @classmethod
    def _validate_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = value.strip()
        if not text:
            raise ValueError("schema_check optional string fields must not be blank")
        return text

    @field_validator("ignore_tables")
    @classmethod
    def _validate_ignore_tables(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for table_name in value:
            _qualified_table(table_name)
        return tuple(item.strip() for item in value)

    @model_validator(mode="after")
    def _require_target(self) -> _SchemaCheckSpec:
        if (
            self.metadata is None
            and self.alembic_config is None
            and self.sql_migrations_dir is None
        ):
            raise ValueError(
                "schema_check requires metadata, alembic_config, or sql_migrations_dir"
            )
        return self


def _read_schema_check(path: Path) -> _SchemaCheckSpec | None:
    document = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise ValueError(f"{path} is not a JSON object")
    block = document.get("schema_check")
    return None if block is None else _SchemaCheckSpec.model_validate(block)


def _resolve_schema_cli_inputs(
    args: argparse.Namespace,
    *,
    require_target: bool = True,
) -> tuple[list[str], str | None, str | None, list[str]]:
    """Resolve ``(import_modules, metadata_spec, alembic_config, ignore_tables)``."""
    schema_spec = None
    if args.manifest is not None:
        schema_spec = _read_schema_check(args.manifest)
        if (
            require_target
            and schema_spec is None
            and args.metadata is None
            and args.alembic_config is None
            and getattr(args, "against", None) is None
        ):
            raise GateNotEvaluated(
                f"{args.manifest} has no schema_check; "
                "give --metadata, --alembic-config, or --against"
            )
    import_modules = list(args.import_modules)
    if not import_modules and schema_spec is not None:
        import_modules = list(schema_spec.imports)
    metadata_spec = args.metadata or (schema_spec.metadata if schema_spec is not None else None)
    alembic_config = args.alembic_config
    if alembic_config is None and schema_spec is not None and schema_spec.alembic_config:
        raw_cfg = schema_spec.alembic_config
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
    ignore_tables = list(args.ignore_tables)
    if not ignore_tables and schema_spec is not None:
        ignore_tables = list(schema_spec.ignore_tables)
    return import_modules, metadata_spec, alembic_config, ignore_tables


def _add_common_schema_cli_args(parser: argparse.ArgumentParser) -> None:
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
        help="JSON file whose schema_check object gives the defaults of the options below",
    )
    parser.add_argument(
        "--import",
        action="append",
        dest="import_modules",
        default=[],
        help="Dotted module name to import before loading --metadata",
    )
    parser.add_argument("--metadata", help="Dotted module:ATTR pointing to MetaData or enum stub")
    parser.add_argument("--alembic-config")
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


def _load_metadata_spec(import_modules: Sequence[str], metadata_spec: str | None) -> Any:
    if import_modules:
        if "" not in sys.path:
            sys.path.insert(0, "")
        for mod_name in import_modules:
            importlib.import_module(mod_name)
    return load_dotted_symbol(metadata_spec) if metadata_spec else None


def run_check_schema_cli(argv: Sequence[str] | None = None) -> int:
    """Execute the ``check-schema`` subcommand arguments."""
    parser = argparse.ArgumentParser(prog="python -m infra2_sdk.delivery check-schema")
    _add_common_schema_cli_args(parser)
    parser.add_argument("--label", default="", help="Optional service label for output")
    parser.add_argument(
        "--target-supports-start-schema",
        action=argparse.BooleanOptionalAction,
        default=False,
        help=(
            "Whether the older release runs start-schema (default: false; fail-closed). "
            "Pass --target-supports-start-schema to allow automatic Class A rollback "
            "when a migration is pending."
        ),
    )
    snapshot_mode = parser.add_mutually_exclusive_group()
    snapshot_mode.add_argument(
        "--write-snapshot",
        type=Path,
        default=None,
        metavar="FILE",
        help="Write the catalog of the database to FILE and exit; compare nothing",
    )
    snapshot_mode.add_argument(
        "--against",
        type=Path,
        default=None,
        metavar="FILE",
        help="Snapshot of the older release: block when the database lost what it holds",
    )

    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.write_snapshot is not None:
        if args.metadata or args.alembic_config or args.manifest or args.import_modules:
            parser.error(
                "--write-snapshot compares nothing: do not give --metadata, "
                "--alembic-config, --manifest or --import"
            )
        try:
            snapshot = write_catalog_snapshot(
                args.database_url, args.write_snapshot, connect_timeout=args.timeout
            )
        except (RuntimeError, ValueError) as exc:
            print(redact_value(exc, extra_secrets=(args.database_url,)), file=sys.stderr)
            return EXIT_NOT_EVALUATED
        print(
            f"SNAPSHOT: {args.write_snapshot} relations={len(snapshot.relations)} "
            f"checks={len(snapshot.checks)} grants={len(snapshot.grants)}"
        )
        return EXIT_OK
    try:
        import_modules, metadata_spec, alembic_config, ignore_tables = _resolve_schema_cli_inputs(
            args
        )
        if not args.database_url:
            print("DATABASE_URL is required", file=sys.stderr)
            return EXIT_NOT_EVALUATED
        older = load_catalog_snapshot(args.against) if args.against is not None else None
        metadata = _load_metadata_spec(import_modules, metadata_spec)
        report = check_schema(
            args.database_url,
            metadata=metadata,
            alembic_config_path=alembic_config,
            against=older,
            connect_timeout=args.timeout,
            ignore_tables=[_qualified_table(name) for name in ignore_tables],
            target_supports_start_schema=args.target_supports_start_schema,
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
        for item in report.catalog_review:
            print(f"{prefix}REVIEW: {item}")
    if report.is_blocking:
        print(f"BLOCKED: {report.blocking_reason}", file=sys.stderr)
        return EXIT_BLOCKED
    return EXIT_OK


def run_start_schema_cli(
    argv: Sequence[str] | None = None,
    *,
    run_upgrade: Callable[[str, str], int] | None = None,
) -> int:
    """Execute the ``start-schema`` startup migration command.

    - Runs ``alembic -c <config> upgrade head`` when the database has no ``alembic_version``
      table, no revision rows, or only revisions known to the image's migration scripts.
    - When ``alembic_version`` holds a revision unknown to the image, runs the ``check-schema``
      compatibility checks (as if no migration were pending) against ``--metadata``:
      - If compatible: logs the unknown compatible revision(s), skips upgrade, and exits ``0``.
      - If incompatible (or no metadata is available): fails closed and names the offending items.
    """
    parser = argparse.ArgumentParser(prog="python -m infra2_sdk.delivery start-schema")
    _add_common_schema_cli_args(parser)
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        import_modules, metadata_spec, alembic_config, ignore_tables = _resolve_schema_cli_inputs(
            args, require_target=False
        )
        if not args.database_url:
            print("DATABASE_URL is required", file=sys.stderr)
            return EXIT_NOT_EVALUATED
        if not alembic_config:
            raise GateNotEvaluated(
                "--alembic-config is required "
                "(or declare schema_check.alembic_config in --manifest)"
            )
        connect_timeout = validate_positive_float(args.timeout, label="connect_timeout")
        _pending, current_revs, unknown_revs = _read_database(
            args.database_url,
            connect_timeout,
            lambda cur: _inspect_alembic_revisions(cur, alembic_config_path=alembic_config),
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

    if not unknown_revs:
        if run_upgrade is not None:
            rc = int(run_upgrade(alembic_config, args.database_url))
        else:
            env = {**os.environ, "DATABASE_URL": args.database_url}
            proc = subprocess.Popen(
                [sys.executable, "-m", "alembic", "-c", alembic_config, "upgrade", "head"],
                env=env,
            )
            previous_handlers: dict[int, Any] = {}
            if threading.current_thread() is threading.main_thread():

                def _forward_signal(signum: int, _frame: Any) -> None:
                    if proc.poll() is None:
                        with contextlib.suppress(OSError):
                            proc.send_signal(signum)

                for sig in (signal.SIGTERM, signal.SIGHUP):
                    previous_handlers[sig] = signal.getsignal(sig)
                    signal.signal(sig, _forward_signal)
            try:
                raw_rc = proc.wait()
            finally:
                for sig, handler in previous_handlers.items():
                    signal.signal(sig, handler)
            rc = 128 + (-raw_rc) if raw_rc < 0 else raw_rc
        if args.as_json:
            print(
                json.dumps(
                    {
                        "action": "upgraded" if rc == 0 else "upgrade_failed",
                        "exit_code": rc,
                        "current_revisions": list(current_revs),
                        "unknown_revisions": [],
                    },
                    sort_keys=True,
                )
            )
        elif rc == 0:
            revs = ", ".join(current_revs) if current_revs else "empty"
            print(f"start-schema: ran alembic upgrade head (was: {revs})")
        return rc

    try:
        if not metadata_spec:
            raise GateNotEvaluated(
                f"unknown Alembic revision(s) {', '.join(unknown_revs)}; "
                "--metadata is required to verify schema compatibility"
            )
        metadata = _load_metadata_spec(import_modules, metadata_spec)
        if not getattr(metadata, "tables", None):
            raise GateNotEvaluated(
                f"unknown Alembic revision(s) {', '.join(unknown_revs)}; "
                "--metadata defines no tables to verify schema compatibility"
            )
        report = check_schema(
            args.database_url,
            metadata=metadata,
            alembic_config_path=alembic_config,
            connect_timeout=args.timeout,
            ignore_tables=[_qualified_table(name) for name in ignore_tables],
            assume_no_pending_migration=True,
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

    unknown_label = ", ".join(unknown_revs)
    if report.is_blocking:
        blocking_reason = report.blocking_reason
        if blocking_reason.startswith("no migration is pending and "):
            blocking_reason = f"unknown Alembic revision(s) {unknown_label} and " + (
                blocking_reason.removeprefix("no migration is pending and ")
            )
        if args.as_json:
            print(
                json.dumps(
                    {
                        "action": "blocked",
                        "exit_code": EXIT_BLOCKED,
                        "current_revisions": list(current_revs),
                        "unknown_revisions": list(unknown_revs),
                        "blocking_reason": blocking_reason,
                        "report": report.to_dict(),
                    },
                    sort_keys=True,
                )
            )
        print(
            f"BLOCKED: unknown Alembic revision(s) {unknown_label} incompatible with image "
            f"schema: {blocking_reason}",
            file=sys.stderr,
        )
        return EXIT_BLOCKED

    if args.as_json:
        print(
            json.dumps(
                {
                    "action": "skipped_compatible",
                    "exit_code": EXIT_OK,
                    "current_revisions": list(current_revs),
                    "unknown_revisions": list(unknown_revs),
                    "report": report.to_dict(),
                },
                sort_keys=True,
            )
        )
    else:
        print(
            f"start-schema: skipping alembic upgrade head; database holds unknown compatible "
            f"revision(s): {unknown_label}"
        )
    return EXIT_OK

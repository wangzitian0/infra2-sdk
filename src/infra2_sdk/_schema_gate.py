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

_IDENT_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*\Z")

_USER_SCHEMA_SQL = (
    "n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg\\_%'"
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
  AND {_USER_SCHEMA_SQL}
ORDER BY n.nspname, t.typname, e.enumsortorder;
"""

_DB_TABLES_SQL = f"""
SELECT n.nspname, c.relname, a.attname, format_type(a.atttypid, a.atttypmod),
       (a.attnotnull AND NOT a.atthasdef AND a.attidentity = '' AND a.attgenerated = ''),
       {_OWNED_BY_EXTENSION_SQL.format(catalog="pg_class", oid="c.oid")},
       (NOT a.attnotnull AND NOT a.atthasdef AND a.attidentity = '' AND a.attgenerated = ''
        AND NOT EXISTS (SELECT 1 FROM pg_type t WHERE t.oid = a.atttypid AND t.typtype = 'd'))
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_attribute a ON a.attrelid = c.oid
WHERE c.relkind IN ('r', 'p') AND NOT c.relispartition AND {_USER_SCHEMA_SQL}
  AND c.relname <> 'alembic_version' AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY n.nspname, c.relname, a.attnum;
"""

_DB_CHECKS_SQL = f"""
SELECT n.nspname, c.relname, k.conname, pg_get_constraintdef(k.oid),
       ARRAY(SELECT a.attname FROM unnest(k.conkey) AS u(num)
             JOIN pg_attribute a ON a.attrelid = k.conrelid AND a.attnum = u.num ORDER BY u.num)
FROM pg_constraint k
JOIN pg_class c ON c.oid = k.conrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE k.contype = 'c'
  AND c.relkind IN ('r', 'p')
  AND NOT c.relispartition
  AND {_USER_SCHEMA_SQL}
  AND c.relname <> 'alembic_version'
  AND NOT {_OWNED_BY_EXTENSION_SQL.format(catalog="pg_class", oid="c.oid")}
ORDER BY n.nspname, c.relname, k.conname;
"""

# Alembic compare_metadata (1.20) does not detect UNIQUE NULLS NOT DISTINCT or same-name unique
# index predicate drift on PG 15+.
_DB_NND_UNIQUE_SQL = f"""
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
       COALESCE(pg_get_expr(i.indpred, i.indrelid), '') AS predicate,
       (pg_get_indexdef(i.indexrelid) ILIKE '%nulls not distinct%') AS is_nnd
FROM pg_index i
JOIN pg_class t ON t.oid = i.indrelid
JOIN pg_class ic ON ic.oid = i.indexrelid
JOIN pg_namespace n ON n.oid = t.relnamespace
WHERE i.indisunique
  AND NOT i.indisprimary
  AND t.relkind IN ('r', 'p')
  AND NOT t.relispartition
  AND {_USER_SCHEMA_SQL}
  AND t.relname <> 'alembic_version'
  AND NOT {_OWNED_BY_EXTENSION_SQL.format(catalog="pg_class", oid="t.oid")}
ORDER BY n.nspname, t.relname, ic.relname;
"""

# Alembic compare_metadata ignores extra (non-model) tables, so it cannot see NO ACTION / RESTRICT
# foreign keys from additive tables that block deletes on older model tables.
_DB_BLOCKING_FKS_SQL = f"""
SELECT n.nspname,
       c.relname,
       k.conname,
       rn.nspname AS ref_schema,
       rc.relname AS ref_table,
       k.confdeltype::text AS on_delete
FROM pg_constraint k
JOIN pg_class c ON c.oid = k.conrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_class rc ON rc.oid = k.confrelid
JOIN pg_namespace rn ON rn.oid = rc.relnamespace
WHERE k.contype = 'f'
  AND k.confdeltype IN ('a', 'r')
  AND c.relkind IN ('r', 'p')
  AND k.conparentid = 0
  AND {_USER_SCHEMA_SQL}
  AND c.relname <> 'alembic_version'
  AND NOT {_OWNED_BY_EXTENSION_SQL.format(catalog="pg_class", oid="c.oid")}
ORDER BY n.nspname, c.relname, k.conname;
"""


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
    frozenset[tuple[str, str, str]],
    frozenset[tuple[str, str]],
]:
    """The columns of each table, columns needing a value, null-on-omit columns, and extensions.

    A column needs a value when it is NOT NULL and has no default, identity or generation.
    A column is null-on-omit when it is nullable and has no default, identity or generation.
    """
    cur.execute(_DB_TABLES_SQL)
    tables: dict[tuple[str, str], dict[str, str]] = {}
    needs_value: set[tuple[str, str, str]] = set()
    null_on_omit: set[tuple[str, str, str]] = set()
    owned: set[tuple[str, str]] = set()
    for row in cur.fetchall():
        schema_name, table_name, column_name, udt_name, required, by_extension, *extra = row
        key = (str(schema_name), str(table_name))
        col_name = str(column_name)
        tables.setdefault(key, {})[col_name] = str(udt_name)
        if required:
            needs_value.add((*key, col_name))
        omit_is_null = bool(extra[0]) if extra else False
        if omit_is_null:
            null_on_omit.add((*key, col_name))
        if by_extension:
            owned.add(key)
    return tables, frozenset(needs_value), frozenset(null_on_omit), frozenset(owned)


def _fetch_db_checks(cur: Any) -> dict[tuple[str, str], list[tuple[str, str, tuple[str, ...]]]]:
    """Read live CHECK constraints per table with referenced column names."""
    cur.execute(_DB_CHECKS_SQL)
    checks: dict[tuple[str, str], list[tuple[str, str, tuple[str, ...]]]] = {}
    for schema_name, table_name, con_name, definition, *extra in cur.fetchall():
        cols = tuple(str(c) for c in (extra[0] or ())) if extra else ()
        checks.setdefault((str(schema_name), str(table_name)), []).append(
            (str(con_name), str(definition or ""), cols)
        )
    return checks


def _fetch_db_nnd_unique(
    cur: Any,
) -> dict[tuple[str, str], list[tuple[str, tuple[str, ...], str, bool]]]:
    """Read live non-primary UNIQUE indexes/constraints with their NULLS NOT DISTINCT flag."""
    cur.execute(_DB_NND_UNIQUE_SQL)
    out: dict[tuple[str, str], list[tuple[str, tuple[str, ...], str, bool]]] = {}
    for schema_name, table_name, idx_name, key_exprs, predicate, *extra in cur.fetchall():
        key = (str(schema_name), str(table_name))
        exprs = tuple(str(e) for e in (key_exprs or ()))
        is_nnd = bool(extra[0]) if extra else True
        out.setdefault(key, []).append((str(idx_name), exprs, str(predicate or ""), is_nnd))
    return out


def _fetch_db_blocking_fks(cur: Any) -> list[tuple[str, str, str, str, str]]:
    """Read live NO ACTION / RESTRICT foreign keys as (schema, table, name, ref_schema, ref)."""
    cur.execute(_DB_BLOCKING_FKS_SQL)
    return [
        (str(s), str(t), str(name), str(rs), str(rt))
        for s, t, name, rs, rt, *_rest in cur.fetchall()
    ]


_SQL_STRING_LIT_RE = re.compile(r"('(?:''|[^'])*')")
_LIT_TOKEN_RE = re.compile(r"\x00lit(\d+)\x00")

_PG_DIALECT_CACHE: list[Any] = []


def _pg_dialect() -> Any | None:
    if not _PG_DIALECT_CACHE:
        try:
            pg_mod = importlib.import_module("sqlalchemy.dialects.postgresql")
            _PG_DIALECT_CACHE.append(pg_mod.dialect(paramstyle="named"))
        except ImportError:
            _PG_DIALECT_CACHE.append(None)
    return _PG_DIALECT_CACHE[0]


def _normalize_sql_expr(raw: str, *, table_name: str = "") -> str:
    """Normalize SQL identifier quoting, whitespace, and table prefix; keep string literals."""
    table_prefix_re = re.compile(rf"\b{re.escape(table_name.lower())}\.") if table_name else None
    literals: list[str] = []

    def _stash_literal(match: re.Match[str]) -> str:
        token = f"\x00lit{len(literals)}\x00"
        literals.append(match.group(0))
        return token

    text = _SQL_STRING_LIT_RE.sub(_stash_literal, raw.strip()).lower()
    text = re.sub(r'"([a-z_][a-z0-9_]*)"', r"\1", text)
    if table_prefix_re is not None:
        text = table_prefix_re.sub("", text)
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
    norm = _normalize_sql_expr(definition, table_name=table_name)
    return (
        re.fullmatch(
            rf"(?:check\s+)?\(+\s*{re.escape(col_name.lower())}\s+is\s+not\s+null\s*\)+", norm
        )
        is not None
    )


def _compile_sa_expr(expr: Any, *, literal_binds: bool = False) -> str:
    if hasattr(expr, "compile"):
        dialect = _pg_dialect()
        kwargs: dict[str, Any] = {}
        if dialect is not None:
            kwargs["dialect"] = dialect
        if literal_binds:
            kwargs["compile_kwargs"] = {"literal_binds": True, "include_table": False}
        try:
            return str(expr.compile(**kwargs))
        except (AttributeError, NotImplementedError, TypeError):
            pass
    return str(expr)


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


_PG_TEMP_IDX_SQL = (
    "SELECT ARRAY("
    "SELECT COALESCE(a.attname, pg_catalog.pg_get_indexdef(i.indexrelid, u.ord::int, false)) "
    "FROM pg_catalog.unnest(i.indkey::smallint[]) WITH ORDINALITY AS u(attnum, ord) "
    "LEFT JOIN pg_catalog.pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = u.attnum "
    "WHERE u.ord <= i.indnkeyatts ORDER BY u.ord), "
    "COALESCE(pg_catalog.pg_get_expr(i.indpred, i.indrelid), ''), "
    "(pg_catalog.pg_get_indexdef(i.indexrelid) ILIKE '%nulls not distinct%') "
    "FROM pg_catalog.pg_index i "
    "JOIN pg_catalog.pg_class ic ON ic.oid = i.indexrelid "
    "WHERE i.indrelid = pg_catalog.to_regclass('pg_temp.\"_sdk_check_cmp\"') "
    "AND ic.relname = '_sdk_idx'"
)


def _compile_pg_temp_unique_indexes(orig_table: Any, indices: Sequence[Any]) -> list[str]:
    """Compile declared unique indexes targeting ``pg_temp._sdk_check_cmp``."""
    try:
        sa = importlib.import_module("sqlalchemy")
    except ImportError:
        return []
    dialect = _pg_dialect()
    if dialect is None:
        return []
    target_names = {idx.name for idx in indices if getattr(idx, "name", None)}
    need_unnamed = any(not getattr(idx, "name", None) for idx in indices)
    tmp_t = orig_table.to_metadata(sa.MetaData(), schema="pg_temp", name="_sdk_check_cmp")
    ddls: list[str] = []
    for idx in sorted(tmp_t.indexes, key=lambda item: str(getattr(item, "name", "") or "")):
        if not getattr(idx, "unique", False):
            continue
        idx_name = getattr(idx, "name", None)
        if idx_name not in target_names and not (need_unnamed and not idx_name):
            continue
        idx.name = "_sdk_idx"
        try:
            ddl = str(
                sa.schema.CreateIndex(idx).compile(
                    dialect=dialect, compile_kwargs={"literal_binds": True}
                )
            )
        except (AttributeError, NotImplementedError, TypeError):
            continue
        ddls.append(ddl)
    return ddls


def _canonicalize_checks_with_pg(
    database_url: str,
    connect_timeout: float,
    pending_by_table: Mapping[tuple[str, str], Sequence[str]],
    additive_checks_by_table: Mapping[
        tuple[str, str], tuple[Mapping[str, str], Sequence[tuple[str, str]]]
    ] = (),  # type: ignore[assignment]
    pending_indexes_by_table: Mapping[tuple[str, str], tuple[Any, Sequence[Any]]] = (),  # type: ignore[assignment]
) -> tuple[
    dict[tuple[str, str], set[str]],
    dict[tuple[str, str], set[str]],
    dict[tuple[str, str], set[tuple[frozenset[str], str]]],
    dict[tuple[str, str], set[tuple[frozenset[str], str]]],
]:
    """Verify unmatched CHECKs and unique indexes inside rolled-back savepoints on ``pg_temp``.

    Returns ``(deparsed_checks, compat_checks, deparsed_unique, deparsed_nnd_unique)``.
    Never commits; read-only/restricted DB errors fall back leaving unmatched items blocking.
    """
    if not pending_by_table and not additive_checks_by_table and not pending_indexes_by_table:
        return {}, {}, {}, {}
    psycopg = require_optional("psycopg", extra="postgres")
    dsn = normalize_postgres_dsn(database_url)
    timeout_arg = ceil_min_one(connect_timeout)
    target_dsn, opts = merge_postgres_options(dsn, f"-c statement_timeout={timeout_arg * 1000}")
    pg_errors = getattr(psycopg, "errors", None)
    abort_exc = tuple(
        c
        for c in (
            getattr(pg_errors, "ReadOnlySqlTransaction", None),
            getattr(pg_errors, "InsufficientPrivilege", None),
            getattr(pg_errors, "FeatureNotSupported", None),
        )
        if c is not None
    )
    err_cls = getattr(psycopg, "Error", Exception)
    try:
        conn = psycopg.connect(target_dsn, connect_timeout=timeout_arg, options=opts)
    except Exception:  # noqa: BLE001
        return {}, {}, {}, {}
    out: dict[tuple[str, str], set[str]] = {}
    compat: dict[tuple[str, str], set[str]] = {}
    idx_out: dict[tuple[str, str], set[tuple[frozenset[str], str]]] = {}
    nnd_out: dict[tuple[str, str], set[tuple[frozenset[str], str]]] = {}
    aborted = False

    def _in_sp(cur: Any, stmts: Sequence[str], *, fetch: bool = False) -> Any:
        nonlocal aborted
        try:
            cur.execute("SAVEPOINT _sdk_check_sp")
            for stmt in stmts:
                cur.execute(stmt)
            return cur.fetchone() if fetch else True
        except abort_exc:
            aborted = True
            return None
        except err_cls:
            return None
        finally:
            with contextlib.suppress(Exception):
                cur.execute("ROLLBACK TO SAVEPOINT _sdk_check_sp")
                cur.execute("RELEASE SAVEPOINT _sdk_check_sp")

    try:
        with conn.cursor() as cur:
            for (schema_name, table_name), raw_checks in sorted(pending_by_table.items()):
                qual = f"{_quote_ident(schema_name)}.{_quote_ident(table_name)}"
                deparsed: set[str] = set()
                for raw in raw_checks:
                    row = _in_sp(
                        cur,
                        (
                            f'CREATE TEMP TABLE pg_temp."_sdk_check_cmp" (LIKE {qual}) '
                            "ON COMMIT DROP",
                            'ALTER TABLE pg_temp."_sdk_check_cmp" '
                            f'ADD CONSTRAINT "_sdk_c" CHECK ({raw})',
                            "SET LOCAL search_path TO pg_catalog",
                            "SELECT pg_catalog.pg_get_constraintdef(k.oid) "
                            "FROM pg_catalog.pg_constraint k WHERE k.conrelid = "
                            "pg_catalog.to_regclass('pg_temp.\"_sdk_check_cmp\"') "
                            "AND k.conname = '_sdk_c'",
                        ),
                        fetch=True,
                    )
                    if row and row[0]:
                        deparsed.add(_normalize_sql_expr(str(row[0]), table_name=table_name))
                    if aborted:
                        break
                if deparsed:
                    out[(schema_name, table_name)] = deparsed
                if aborted:
                    break
            for tk, (orig_table, idx_list) in sorted(dict(pending_indexes_by_table).items()):
                if aborted:
                    break
                schema_name, table_name = tk
                qual = f"{_quote_ident(schema_name)}.{_quote_ident(table_name)}"
                u_sigs: set[tuple[frozenset[str], str]] = set()
                n_sigs: set[tuple[frozenset[str], str]] = set()
                for ddl in _compile_pg_temp_unique_indexes(orig_table, idx_list):
                    row = _in_sp(
                        cur,
                        (
                            f'CREATE TEMP TABLE pg_temp."_sdk_check_cmp" (LIKE {qual}) '
                            "ON COMMIT DROP",
                            ddl,
                            "SET LOCAL search_path TO pg_catalog",
                            _PG_TEMP_IDX_SQL,
                        ),
                        fetch=True,
                    )
                    if row and row[0]:
                        expr_sig = frozenset(
                            _normalize_sql_expr(str(e), table_name=table_name) for e in row[0]
                        )
                        pred_sig = (
                            _normalize_sql_expr(str(row[1]), table_name=table_name)
                            if row[1]
                            else ""
                        )
                        (n_sigs if row[2] else u_sigs).add((expr_sig, pred_sig))
                    if aborted:
                        break
                if u_sigs:
                    idx_out[tk] = u_sigs
                if n_sigs:
                    nnd_out[tk] = n_sigs
            for tk, (col_types, check_defs) in sorted(dict(additive_checks_by_table).items()):
                if aborted or not col_types:
                    break
                ddl = ", ".join(f"{_quote_ident(c)} {t}" for c, t in sorted(col_types.items()))
                ok_names = {
                    con_name
                    for con_name, definition in check_defs
                    if not aborted
                    and _in_sp(
                        cur,
                        (
                            "SET LOCAL search_path TO pg_catalog",
                            f'CREATE TEMP TABLE pg_temp."_sdk_check_cmp" ({ddl}) ON COMMIT DROP',
                            'ALTER TABLE pg_temp."_sdk_check_cmp" ADD CONSTRAINT "_sdk_c" '
                            + (
                                definition
                                if definition.lstrip().upper().startswith("CHECK")
                                else f"CHECK ({definition})"
                            ),
                            'INSERT INTO pg_temp."_sdk_check_cmp" DEFAULT VALUES',
                        ),
                    )
                }
                if ok_names:
                    compat[tk] = ok_names
    except Exception:  # noqa: BLE001
        return out, compat, idx_out, nnd_out
    finally:
        with contextlib.suppress(Exception):
            conn.rollback()
        with contextlib.suppress(Exception):
            conn.close()
    return out, compat, idx_out, nnd_out


def _is_sqlalchemy_metadata(metadata: Any) -> bool:
    if metadata is None:
        return False
    try:
        sa = importlib.import_module("sqlalchemy")
    except ImportError:
        return False
    return isinstance(metadata, sa.MetaData)


def _array_dims_and_base(column_type: Any, sa: Any) -> tuple[int, Any]:
    dims = 0
    cur = column_type
    while isinstance(cur, sa.ARRAY):
        explicit = getattr(cur, "dimensions", None)
        dims += int(explicit) if explicit is not None else 1
        cur = cur.item_type
    return dims, cur


def _same_enum_type(
    db_type: Any,
    model_type: Any,
    *,
    table_schema: str,
) -> bool:
    try:
        sa = importlib.import_module("sqlalchemy")
    except ImportError:
        return False
    db_dims, db_base = _array_dims_and_base(db_type, sa)
    model_dims, model_base = _array_dims_and_base(model_type, sa)
    if db_dims != model_dims:
        return False
    db_enum = _unwrap_native_enum(db_base)
    model_enum = _unwrap_native_enum(model_base)
    if db_enum is None or model_enum is None:
        return False
    db_schema = str(getattr(db_enum, "schema", None) or table_schema).lower()
    model_schema = str(getattr(model_enum, "schema", None) or table_schema).lower()
    return db_schema == model_schema and str(db_enum.name).lower() == str(model_enum.name).lower()


def _pg_float_bits(t: Any, sa: Any) -> int:
    p = getattr(t, "precision", None)
    return (
        24
        if isinstance(t, sa.REAL) or (isinstance(t, sa.Float) and p is not None and int(p) <= 24)
        else 53
    )


def _is_safe_type_widening(db_type: Any, model_type: Any) -> bool:
    """Return True when ``db_type`` is a backwards-compatible widening of ``model_type``."""
    try:
        sa = importlib.import_module("sqlalchemy")
    except ImportError:
        return False
    # Exclude SQLAlchemy subclasses that share String/Numeric inheritance with incompatible types.
    excluded_string = (sa.Enum,)
    try:
        pg = importlib.import_module("sqlalchemy.dialects.postgresql")
        excluded_string = (sa.Enum, pg.ENUM, pg.CITEXT)
    except ImportError:
        pass
    db_dims, db_base = _array_dims_and_base(db_type, sa)
    model_dims, model_base = _array_dims_and_base(model_type, sa)
    if (db_dims > 0) != (model_dims > 0):
        return False
    db_type, model_type = db_base, model_base
    if isinstance(db_type, excluded_string) or isinstance(model_type, excluded_string):
        return False
    if isinstance(db_type, sa.Float) or isinstance(model_type, sa.Float):
        return (
            isinstance(db_type, sa.Float)
            and isinstance(model_type, sa.Float)
            and _pg_float_bits(db_type, sa) >= _pg_float_bits(model_type, sa)
        )
    if isinstance(db_type, sa.CHAR) or isinstance(model_type, sa.CHAR):
        if not (isinstance(db_type, sa.CHAR) and isinstance(model_type, sa.CHAR)):
            return False
        db_len = 1 if db_type.length is None else db_type.length
        model_len = 1 if model_type.length is None else model_type.length
        return db_len >= model_len
    if isinstance(db_type, sa.String) and isinstance(model_type, sa.String):
        if db_type.length is None:
            return True
        return model_type.length is not None and db_type.length >= model_type.length
    if isinstance(db_type, sa.Numeric) and isinstance(model_type, sa.Numeric):
        if db_type.precision is None:
            return True
        if model_type.precision is None:
            return False
        exp_s = 0 if model_type.scale is None else int(model_type.scale)
        act_s = 0 if db_type.scale is None else int(db_type.scale)
        return act_s >= exp_s and (int(db_type.precision) - act_s) >= (
            int(model_type.precision) - exp_s
        )
    for temporal_cls in (sa.DateTime, sa.Time):
        if isinstance(db_type, temporal_cls) and isinstance(model_type, temporal_cls):
            if bool(getattr(db_type, "timezone", False)) != bool(
                getattr(model_type, "timezone", False)
            ):
                return False
            act_p = getattr(db_type, "precision", None)
            exp_p = getattr(model_type, "precision", None)
            act_eff = 6 if act_p is None else int(act_p)
            exp_eff = 6 if exp_p is None else int(exp_p)
            return act_eff >= exp_eff
    return False


def _custom_compare_type(
    _context: Any,
    _inspected_column: Any,
    _metadata_column: Any,
    inspected_type: Any,
    metadata_type: Any,
) -> bool | None:
    """Catch length/precision/scale/array narrowing that Alembic's default comparator skips."""
    try:
        sa = importlib.import_module("sqlalchemy")
    except ImportError:
        return None
    db_dims, db_base = _array_dims_and_base(inspected_type, sa)
    model_dims, model_base = _array_dims_and_base(metadata_type, sa)
    if (db_dims > 0) != (model_dims > 0):
        return True
    if isinstance(db_base, (sa.Enum,)) or isinstance(model_base, (sa.Enum,)):
        return None
    if isinstance(db_base, sa.Float) or isinstance(model_base, sa.Float):
        if isinstance(db_base, sa.Float) and isinstance(model_base, sa.Float):
            return _pg_float_bits(db_base, sa) != _pg_float_bits(model_base, sa)
        return None
    if isinstance(db_base, sa.CHAR) and isinstance(model_base, sa.CHAR):
        db_len = 1 if db_base.length is None else db_base.length
        model_len = 1 if model_base.length is None else model_base.length
        if db_len != model_len:
            return True
    elif isinstance(db_base, sa.String) and isinstance(model_base, sa.String):
        if getattr(db_base, "length", None) != getattr(model_base, "length", None):
            return True
    elif isinstance(db_base, sa.Numeric) and isinstance(model_base, sa.Numeric):
        db_s = 0 if (db_base.precision is not None and db_base.scale is None) else db_base.scale
        md_s = (
            0
            if (model_base.precision is not None and model_base.scale is None)
            else model_base.scale
        )
        return (db_base.precision, db_s) != (model_base.precision, md_s)
    elif isinstance(db_base, (sa.DateTime, sa.Time)) and type(db_base) is type(model_base):
        act_p = getattr(db_base, "precision", None)
        exp_p = getattr(model_base, "precision", None)
        act_eff = 6 if act_p is None else int(act_p)
        exp_eff = 6 if exp_p is None else int(exp_p)
        if act_eff != exp_eff:
            return True
    return None


def _has_pg_server_default(col: Any) -> bool:
    sd = getattr(col, "server_default", None)
    return sd is not None and bool(getattr(sd, "has_argument", True))


def _has_pg_serial_default(table: Any, col: Any) -> bool:
    """Return True when SQLAlchemy compiles ``col`` to a PostgreSQL SERIAL/auto-increment column."""
    try:
        sa = importlib.import_module("sqlalchemy")
    except ImportError:
        return False
    if not isinstance(getattr(col, "type", None), sa.Integer):
        return False
    if getattr(col, "default", None) is not None:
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


def _where_clause_from_dialect_options(obj: Any) -> Any:
    dialect_opts = getattr(obj, "dialect_options", {}) or {}
    for dialect_name in ("postgresql", "sqlite"):
        opts = dialect_opts.get(dialect_name)
        if opts is not None and opts.get("where") is not None:
            return opts.get("where")
    return None


def _unique_key_signature(
    expressions: Sequence[Any],
    *,
    table_name: str,
    table_col_ids: Collection[int] = (),
    where_clause: Any = None,
) -> tuple[frozenset[str], str]:
    exprs: set[str] = set()
    for expr in expressions:
        if id(expr) in table_col_ids and getattr(expr, "name", None):
            exprs.add(str(expr.name).lower())
        else:
            exprs.add(
                _normalize_sql_expr(
                    _compile_sa_expr(expr, literal_binds=True), table_name=table_name
                )
            )
    pred = (
        _normalize_sql_expr(
            _compile_sa_expr(where_clause, literal_binds=True), table_name=table_name
        )
        if where_clause is not None
        else ""
    )
    return frozenset(exprs), pred


def _metadata_table_facts(
    metadata: Any, *, default_schema: str
) -> tuple[
    dict[tuple[str, str], set[tuple[frozenset[str], str]]],
    dict[tuple[str, str], set[tuple[frozenset[str], str]]],
    dict[tuple[str, str], set[str]],
    dict[tuple[str, str], tuple[set[str], list[str]]],
    dict[tuple[str, str], set[str]],
    dict[tuple[str, str], tuple[Any, tuple[Any, ...]]],
]:
    """Collect metadata facts that Alembic compare_metadata does not cover directly:
    unique keys (for name-independent matching), NULLS NOT DISTINCT unique keys,
    nullable columns, CHECK constraints, NOT NULL columns with server defaults/SERIAL,
    and expression/partial unique indexes requiring PostgreSQL deparsing.
    """
    unique_keys: dict[tuple[str, str], set[tuple[frozenset[str], str]]] = {}
    nnd_unique_keys: dict[tuple[str, str], set[tuple[frozenset[str], str]]] = {}
    nullable_cols: dict[tuple[str, str], set[str]] = {}
    checks_by_table: dict[tuple[str, str], tuple[set[str], list[str]]] = {}
    defaulted_cols: dict[tuple[str, str], set[str]] = {}
    expr_indexes_by_table: dict[tuple[str, str], tuple[Any, tuple[Any, ...]]] = {}

    for table_key, table in metadata.tables.items():
        schema_name = str(getattr(table, "schema", None) or default_schema)
        table_name = str(getattr(table, "name", None) or str(table_key).rsplit(".", 1)[-1])
        key = (schema_name, table_name)
        n_cols: set[str] = set()
        d_cols: set[str] = set()
        for col in table.columns:
            col_name = str(getattr(col, "name", None) or str(col))
            col_nullable = getattr(col, "nullable", None)
            if col_nullable is True:
                n_cols.add(col_name)
            elif (
                _has_pg_server_default(col)
                or getattr(col, "identity", None) is not None
                or getattr(col, "computed", None) is not None
                or _has_pg_serial_default(table, col)
            ):
                d_cols.add(col_name)
        nullable_cols[key] = n_cols
        defaulted_cols[key] = d_cols

        u_keys: set[tuple[frozenset[str], str]] = set()
        nnd_keys: set[tuple[frozenset[str], str]] = set()
        ck_norms: set[str] = set()
        ck_raws: list[str] = []
        expr_indices: list[Any] = []
        table_col_ids = {id(col) for col in table.columns}
        for constraint in getattr(table, "constraints", ()):
            cname = type(constraint).__name__
            if cname in {"UniqueConstraint", "PrimaryKeyConstraint"}:
                sig = _unique_key_signature(
                    getattr(constraint, "columns", ()),
                    table_name=table_name,
                    table_col_ids=table_col_ids,
                )
                if sig[0]:
                    u_keys.add(sig)
                    if cname == "UniqueConstraint":
                        pg_opts = getattr(constraint, "dialect_options", {}).get("postgresql", {})
                        if bool(pg_opts.get("nulls_not_distinct")):
                            nnd_keys.add(sig)
            elif cname == "CheckConstraint":
                sqltext = getattr(constraint, "sqltext", None)
                if sqltext is not None:
                    raw_text = _compile_sa_expr(sqltext, literal_binds=True)
                    norm = _normalize_sql_expr(raw_text, table_name=table_name)
                    if norm:
                        ck_norms.add(norm)
                        ck_raws.append(raw_text)
        for index in getattr(table, "indexes", ()):
            if not getattr(index, "unique", False):
                continue
            where_clause = _where_clause_from_dialect_options(index)
            exprs = tuple(getattr(index, "expressions", ()))
            sig = _unique_key_signature(
                exprs,
                table_name=table_name,
                table_col_ids=table_col_ids,
                where_clause=where_clause,
            )
            if sig[0]:
                u_keys.add(sig)
                pg_opts = getattr(index, "dialect_options", {}).get("postgresql", {})
                if bool(pg_opts.get("nulls_not_distinct")):
                    nnd_keys.add(sig)
                if where_clause is not None or any(id(e) not in table_col_ids for e in exprs):
                    expr_indices.append(index)
        unique_keys[key] = u_keys
        nnd_unique_keys[key] = nnd_keys
        checks_by_table[key] = (ck_norms, ck_raws)
        if expr_indices:
            expr_indexes_by_table[key] = (table, tuple(expr_indices))

    return (
        unique_keys,
        nnd_unique_keys,
        nullable_cols,
        checks_by_table,
        defaulted_cols,
        expr_indexes_by_table,
    )


def _is_nnd_opt(obj: Any) -> bool:
    return bool(
        (getattr(obj, "dialect_options", None) or {})
        .get("postgresql", {})
        .get("nulls_not_distinct")
    )


def _sig_matches(
    expr_sig: frozenset[str],
    pred_sig: str,
    allowed: Collection[tuple[frozenset[str], str]],
) -> bool:
    return (expr_sig, pred_sig) in allowed or bool(pred_sig and (expr_sig, "") in allowed)


def _all_unknown_null_on_omit(
    exprs: Sequence[str],
    tk: tuple[str, str],
    declared_cols: Collection[str],
    null_on_omit: Collection[tuple[str, str, str]],
) -> bool:
    return bool(exprs) and all(
        e and e not in declared_cols and (*tk, e) in null_on_omit for e in exprs
    )


def _diffs_from_compare_metadata(
    diffs: Sequence[Any],
    *,
    default_schema: str,
    declared_unique_keys: Mapping[tuple[str, str], Collection[tuple[frozenset[str], str]]],
    needs_value: Collection[tuple[str, str, str]],
    declared_cols_by_table: Mapping[tuple[str, str], Collection[str]] = (),  # type: ignore[assignment]
    null_on_omit: Collection[tuple[str, str, str]] = (),
    live_unique_names: Mapping[tuple[str, str], Collection[str]] = (),  # type: ignore[assignment]
) -> list[str]:
    """Translate ``alembic.autogenerate.compare_metadata`` output into blocking drift messages."""
    issues: list[str] = []

    def _handle_op(op: Any) -> None:
        if isinstance(op, list):
            for sub in op:
                _handle_op(sub)
            return
        if not isinstance(op, tuple) or not op:
            return
        kind = op[0]
        if kind == "modify_type":
            _kind, schema, table_name, col_name, _meta, db_type, model_type = op
            eff_schema = str(schema or default_schema)
            if _same_enum_type(db_type, model_type, table_schema=eff_schema):
                return
            if _is_safe_type_widening(db_type, model_type):
                return
            issues.append(
                f"column type {eff_schema}.{table_name}.{col_name}: {model_type} -> {db_type}"
            )
        elif kind == "modify_nullable":
            _kind, schema, table_name, col_name, _meta, db_nullable, model_nullable = op
            eff_schema = str(schema or default_schema)
            if (
                db_nullable is False
                and model_nullable is True
                and (eff_schema, str(table_name), str(col_name)) in needs_value
            ):
                issues.append(
                    f"column {eff_schema}.{table_name}.{col_name} changed from nullable "
                    "to NOT NULL without default"
                )
        elif kind == "remove_fk":
            fk = op[1]
            table = getattr(fk, "table", None)
            eff_schema = str(getattr(table, "schema", None) or default_schema)
            table_name = str(getattr(table, "name", "") or "")
            local_cols = [str(c.name) for c in getattr(fk, "columns", ())]
            ref_targets = [
                str(getattr(e, "target_fullname", "")) for e in getattr(fk, "elements", ())
            ]
            ref_schema, ref_table = eff_schema, ""
            ref_cols: list[str] = []
            for target in ref_targets:
                parts = target.split(".")
                if len(parts) == 3:
                    ref_schema, ref_table, ref_col = parts
                elif len(parts) == 2:
                    ref_table, ref_col = parts
                else:
                    ref_col = target
                ref_cols.append(ref_col)
            con_name = getattr(fk, "name", None) or "unnamed"
            issues.append(
                f"FOREIGN KEY constraint {con_name} on {eff_schema}.{table_name} "
                f"({', '.join(local_cols)}) -> {ref_schema}.{ref_table} ({', '.join(ref_cols)})"
            )
        elif kind in {"remove_constraint", "remove_index"}:
            obj = op[1]
            is_idx = kind == "remove_index"
            if (
                not getattr(obj, "unique", False)
                if is_idx
                else type(obj).__name__ != "UniqueConstraint"
            ):
                return
            table = getattr(obj, "table", None)
            tk = (
                str(getattr(table, "schema", None) or default_schema),
                str(getattr(table, "name", "") or ""),
            )
            obj_name = getattr(obj, "name", None)
            if obj_name and obj_name in dict(live_unique_names).get(tk, ()):
                return
            exprs = list(getattr(obj, "expressions" if is_idx else "columns", ()))
            names = [str(e.name) if getattr(e, "name", None) else "" for e in exprs]
            if not _is_nnd_opt(obj) and _all_unknown_null_on_omit(
                names, tk, dict(declared_cols_by_table).get(tk, ()), null_on_omit
            ):
                return
            where_c = _where_clause_from_dialect_options(obj) if is_idx else None
            sig = (
                _unique_key_signature(exprs, table_name=tk[1], where_clause=where_c)
                if is_idx
                else (frozenset(n.lower() for n in names), "")
            )
            if sig not in declared_unique_keys.get(tk, ()):
                labels = [
                    str(e.name) if getattr(e, "name", None) else _compile_sa_expr(e) for e in exprs
                ]
                where_d = f" WHERE {where_c}" if where_c is not None else ""
                tag = "unique index" if is_idx else "UNIQUE constraint"
                name = getattr(obj, "name", None) or "unnamed"
                issues.append(f"{tag} {name} on {tk[0]}.{tk[1]} ({', '.join(labels)}){where_d}")

    for diff in diffs:
        _handle_op(diff)
    return issues


def _run_compare_metadata(
    database_url: str,
    connect_timeout: float,
    metadata: Any,
    *,
    default_schema: str,
    declared_model_tables: set[tuple[str, str]],
) -> list[Any]:
    """Run ``alembic.autogenerate.compare_metadata`` over ``declared_model_tables`` read-only."""
    try:
        sa = importlib.import_module("sqlalchemy")
        alembic_autogen = importlib.import_module("alembic.autogenerate")
        alembic_mig = importlib.import_module("alembic.migration")
    except ImportError as exc:
        raise GateNotEvaluated(
            f"alembic and sqlalchemy are required for compatibility checks: {exc}"
        ) from None

    psycopg = require_optional("psycopg", extra="postgres")
    dsn = normalize_postgres_dsn(database_url)
    timeout_arg = ceil_min_one(connect_timeout)
    target_dsn, opts = merge_postgres_options(
        dsn,
        f"-c statement_timeout={timeout_arg * 1000}",
        "-c default_transaction_read_only=on",
    )

    def _creator() -> Any:
        return psycopg.connect(target_dsn, connect_timeout=timeout_arg, options=opts)

    scoped_schemas = {schema for schema, _name in declared_model_tables}

    def _include_name(name: str | None, type_: str, _parent_names: dict[str, Any]) -> bool:
        if type_ == "schema":
            return (name or default_schema) in scoped_schemas
        return True

    def _include_object(
        obj: Any, name: str | None, type_: str, _reflected: bool, _compare_to: Any
    ) -> bool:
        if type_ == "table":
            schema = str(getattr(obj, "schema", None) or default_schema)
            return (schema, str(name or "")) in declared_model_tables
        return True

    engine = sa.create_engine("postgresql+psycopg://", creator=_creator, poolclass=sa.pool.NullPool)
    try:
        with engine.connect() as conn:
            ctx = alembic_mig.MigrationContext.configure(
                conn,
                opts={
                    "include_schemas": True,
                    "include_name": _include_name,
                    "include_object": _include_object,
                    "compare_type": _custom_compare_type,
                    "compare_server_default": False,
                },
            )
            return list(alembic_autogen.compare_metadata(ctx, metadata))
    except Exception as exc:  # noqa: BLE001
        raise GateNotEvaluated(redact_value(exc, extra_secrets=(database_url, dsn))) from None
    finally:
        engine.dispose()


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
                and not _has_pg_server_default(col)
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
    target_supports_start_schema: bool = False,
) -> tuple[Literal["A", "C"], str]:
    """Return the rollback class and the reason that blocks the deploy ("" for none)."""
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


def check_schema(
    database_url: str = "",
    *,
    metadata: Any = None,
    expected_tables: Mapping[tuple[str, str], Mapping[str, str]] | None = None,
    expected_enums: Sequence[EnumSchemaSpec] = (),
    alembic_config_path: str | None = None,
    default_schema: str = "public",
    connect_timeout: float = _DEFAULT_TIMEOUT_SECONDS,
    ignore_tables: Collection[tuple[str, str]] = (),
    target_supports_start_schema: bool = False,
    assume_no_pending_migration: bool = False,
) -> SchemaDiffReport:
    """Compare the code (SQLAlchemy metadata and Alembic heads) with the database."""
    connect_timeout = validate_positive_float(connect_timeout, label="connect_timeout")
    if metadata is None and not expected_tables and not expected_enums and not alembic_config_path:
        raise GateNotEvaluated("nothing to compare: give --metadata or --alembic-config")
    if not database_url.strip():
        raise GateNotEvaluated("DATABASE_URL is required")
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

    def read(cur: Any) -> tuple[Any, ...]:
        if assume_no_pending_migration:
            cur.execute("SET search_path TO pg_catalog")
        e_map, e_ext = _fetch_db_enums(cur)
        t_map, req, omit_null, t_ext = _fetch_db_columns(cur)
        cks = _fetch_db_checks(cur) if assume_no_pending_migration else {}
        nnd = _fetch_db_nnd_unique(cur) if assume_no_pending_migration else {}
        fks = _fetch_db_blocking_fks(cur) if assume_no_pending_migration else []
        pend = (
            False
            if assume_no_pending_migration
            else _inspect_alembic_revisions(
                cur, alembic_config_path=alembic_config_path, default_schema=default_schema
            )[0]
        )
        return e_map, e_ext, t_map, req, omit_null, t_ext, cks, nnd, fks, pend

    (
        live_enums,
        extension_enums,
        live_tables,
        needs_value,
        null_on_omit,
        extension_tables,
        live_checks,
        live_nnd_unique,
        live_blocking_fks,
        pending,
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
        declared = {key: cols for key, cols in target_tables.items() if key not in ignored}
        new_tables = sorted(set(declared) - set(scoped_live_tables))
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

    if assume_no_pending_migration and target_tables and _is_sqlalchemy_metadata(metadata):
        declared = {key: cols for key, cols in target_tables.items() if key not in ignored}
        declared_model_tables = set(declared) & set(scoped_live_tables)
        declared_model_lower = {(s.lower(), t.lower()) for s, t in declared_model_tables}
        (
            unique_keys,
            nnd_unique_keys,
            nullable_cols,
            checks_by_table,
            defaulted_cols,
            expr_indexes_by_table,
        ) = _metadata_table_facts(metadata, default_schema=default_schema)

        live_unique_names = {
            tk: {entry[0] for entry in entries} for tk, entries in live_nnd_unique.items()
        }
        cmp_issues: list[str] = []
        if declared_model_tables:
            sa_diffs = _run_compare_metadata(
                database_url,
                connect_timeout,
                metadata,
                default_schema=default_schema,
                declared_model_tables=declared_model_tables,
            )
            cmp_issues = _diffs_from_compare_metadata(
                sa_diffs,
                default_schema=default_schema,
                declared_unique_keys=unique_keys,
                needs_value=needs_value,
                declared_cols_by_table=declared,
                null_on_omit=null_on_omit,
                live_unique_names=live_unique_names,
            )
            extra_breaks_code.extend(cmp_issues)

        pending_checks_by_table: dict[tuple[str, str], tuple[str, ...]] = {}
        pending_indexes_by_table: dict[tuple[str, str], tuple[Any, tuple[Any, ...]]] = {}
        unmatched_unique_by_table: dict[
            tuple[str, str], list[tuple[str, tuple[str, ...], str, bool, frozenset[str], str]]
        ] = {}
        additive_checks_by_table: dict[
            tuple[str, str], tuple[dict[str, str], list[tuple[str, str]]]
        ] = {}
        unmatched_checks_by_table: dict[
            tuple[str, str], list[tuple[str, str, str, tuple[str, ...]]]
        ] = {}
        for table_key in sorted(declared_model_tables):
            schema_name, table_name = table_key
            act_cols = scoped_live_tables[table_key]
            declared_cols = declared[table_key]
            for cname in sorted(defaulted_cols.get(table_key, ()) & set(act_cols)):
                if (schema_name, table_name, cname) in needs_value:
                    extra_breaks_code.append(
                        f"dropped server default on NOT NULL column "
                        f"{schema_name}.{table_name}.{cname}"
                    )
            unmatched_uniques: list[
                tuple[str, tuple[str, ...], str, bool, frozenset[str], str]
            ] = []
            for idx_name, key_exprs, predicate, is_nnd in live_nnd_unique.get(table_key, ()):
                expr_sig = frozenset(
                    _normalize_sql_expr(e, table_name=table_name) for e in key_exprs
                )
                pred_sig = (
                    _normalize_sql_expr(predicate, table_name=table_name) if predicate else ""
                )
                allowed = nnd_unique_keys if is_nnd else unique_keys
                if _sig_matches(expr_sig, pred_sig, allowed.get(table_key, ())):
                    continue
                if not is_nnd and _all_unknown_null_on_omit(
                    key_exprs, table_key, declared_cols, null_on_omit
                ):
                    continue
                unmatched_uniques.append(
                    (idx_name, key_exprs, predicate, is_nnd, expr_sig, pred_sig)
                )
            if unmatched_uniques:
                unmatched_unique_by_table[table_key] = unmatched_uniques
                if table_key in expr_indexes_by_table:
                    pending_indexes_by_table[table_key] = expr_indexes_by_table[table_key]
            ck_norms, ck_raws = checks_by_table.get(table_key, (set(), []))
            unmatched_checks: list[tuple[str, str, str, tuple[str, ...]]] = []
            matched_norms: set[str] = set()
            for con_name, definition, con_cols in live_checks.get(table_key, ()):
                if _is_pg_auto_not_null_check(
                    table_name,
                    con_name,
                    definition,
                    nullable_columns=nullable_cols.get(table_key, ()),
                ):
                    continue
                norm_def = _normalize_sql_expr(definition, table_name=table_name)
                if norm_def in ck_norms:
                    matched_norms.add(norm_def)
                else:
                    unmatched_checks.append((con_name, definition, norm_def, con_cols))
            if unmatched_checks:
                unmatched_checks_by_table[table_key] = unmatched_checks
                pending_raw = tuple(
                    raw
                    for raw in ck_raws
                    if _normalize_sql_expr(raw, table_name=table_name) not in matched_norms
                )
                if pending_raw:
                    pending_checks_by_table[table_key] = pending_raw
                extra_null_types = {
                    c: t
                    for c, t in act_cols.items()
                    if c not in declared_cols and (*table_key, c) in null_on_omit
                }
                scoped = [
                    (cn, df)
                    for cn, df, _nd, cc in unmatched_checks
                    if cc and set(cc) <= set(extra_null_types)
                ]
                if extra_null_types and scoped:
                    additive_checks_by_table[table_key] = (extra_null_types, scoped)

        (
            deparsed_by_table,
            compat_by_table,
            deparsed_idx_by_table,
            deparsed_nnd_by_table,
        ) = _canonicalize_checks_with_pg(
            database_url,
            connect_timeout,
            pending_checks_by_table,
            additive_checks_by_table,
            pending_indexes_by_table,
        )
        for table_key, unmatched_uniques in sorted(unmatched_unique_by_table.items()):
            schema_name, table_name = table_key
            u_extra = deparsed_idx_by_table.get(table_key, set())
            n_extra = deparsed_nnd_by_table.get(table_key, set())
            for idx_name, key_exprs, predicate, is_nnd, expr_sig, pred_sig in unmatched_uniques:
                allowed_extra = n_extra if is_nnd else u_extra
                if _sig_matches(expr_sig, pred_sig, allowed_extra):
                    continue
                where_desc = f" WHERE {predicate}" if predicate else ""
                label = "UNIQUE NULLS NOT DISTINCT" if is_nnd else "unique index"
                pfx = (
                    f"unique index {idx_name} on {schema_name}.{table_name} ",
                    f"UNIQUE constraint {idx_name} on {schema_name}.{table_name} ",
                )
                if is_nnd or not any(msg.startswith(pfx) for msg in cmp_issues):
                    extra_breaks_code.append(
                        f"{label} {idx_name} on {schema_name}.{table_name} "
                        f"({', '.join(key_exprs)}){where_desc}"
                    )
        for table_key, unmatched_checks in sorted(unmatched_checks_by_table.items()):
            deparsed = deparsed_by_table.get(table_key, set())
            compat = compat_by_table.get(table_key, set())
            for con_name, definition, norm_def, _cc in unmatched_checks:
                if norm_def not in deparsed and con_name not in compat:
                    extra_breaks_code.append(
                        f"CHECK constraint {con_name} on {table_key[0]}.{table_key[1]} "
                        f"({definition})"
                    )

        for schema_name, table_name, con_name, ref_schema, ref_table in live_blocking_fks:
            tk = (schema_name, table_name)
            if (
                tk not in ignored
                and tk not in declared_model_tables
                and (ref_schema.lower(), ref_table.lower()) in declared_model_lower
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
    return SchemaDiffReport(
        additive_columns=tuple(additive_cols),
        dropped_columns=tuple(dropped_cols),
        new_tables=tuple(new_tables),
        dropped_tables=tuple(dropped_tables),
        enum_discrepancies=enum_diffs,
        migrations_pending=pending,
        migrations_managed=managed,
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
        ):
            raise GateNotEvaluated(
                f"{args.manifest} has no schema_check; give --metadata or --alembic-config"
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

    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        import_modules, metadata_spec, alembic_config, ignore_tables = _resolve_schema_cli_inputs(
            args
        )
        if not args.database_url:
            print("DATABASE_URL is required", file=sys.stderr)
            return EXIT_NOT_EVALUATED
        metadata = _load_metadata_spec(import_modules, metadata_spec)
        report = check_schema(
            args.database_url,
            metadata=metadata,
            alembic_config_path=alembic_config,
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

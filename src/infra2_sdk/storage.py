"""Symmetrical PostgreSQL, Redis, and S3 standard-package adapters and probes."""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import functools
import inspect
import os
import re
import secrets
import shlex
import sys
import threading
import time
import weakref
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from typing import Any, Literal, NoReturn, Self
from urllib.parse import parse_qsl, urlsplit

from opentelemetry import trace
from pydantic import Field, PrivateAttr, field_validator, model_validator

from infra2_sdk._core import (
    ContractModel,
    ProbeResult,
    ceil_min_one,
    checked_port,
    merge_postgres_options,
    normalize_postgres_dsn,
    parse_bool_env,
    redact_value,
    require_optional,
    shared_env_group_names,
    validate_http_url,
    validate_positive_float,
)

_DEFAULT_CONNECT_TIMEOUT = 5.0
_DEFAULT_TCP_USER_TIMEOUT = 10.0
_DEFAULT_KEEPALIVES = True
_DEFAULT_KEEPALIVES_IDLE = 5
_DEFAULT_KEEPALIVES_INTERVAL = 2
_DEFAULT_KEEPALIVES_COUNT = 3
_DEFAULT_STATEMENT_TIMEOUT = 30.0
_DEFAULT_LOCK_TIMEOUT = 15.0
_DEFAULT_IDLE_IN_TX_TIMEOUT = 60.0
_DEFAULT_ASYNC_POOL_SIZE = 15
_PROBE_TABLE_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]{0,62}\Z")
_ACTIVE_POOLS_LOCK = threading.Lock()
_ACTIVE_POOLS: dict[tuple[Any, ...], Any] = {}
# Pooled SQLAlchemy async engines keyed by (key_prefix, loop_id) -> (loop_ref, engine, factory)
_ACTIVE_ASYNC_ENGINES: dict[
    tuple[Any, ...], tuple[weakref.ref[asyncio.AbstractEventLoop], Any, Any]
] = {}
# Event loops whose ``.close`` method has been wrapped once to dispose cached async engines.
_HOOKED_LOOPS: weakref.WeakSet[asyncio.AbstractEventLoop] = weakref.WeakSet()
# Per-thread NullPool async engines keyed by (thread_key_prefix, thread_ident)
# -> (thread_ref, engine, factory)
_ACTIVE_THREAD_ASYNC_ENGINES: dict[
    tuple[Any, ...], tuple[weakref.ref[threading.Thread], Any, Any]
] = {}


def _is_thread_dead(ref: weakref.ref[threading.Thread]) -> bool:
    thread = ref()
    return thread is None or not thread.is_alive()


def _is_loop_dead_or_closed(ref: weakref.ref[asyncio.AbstractEventLoop]) -> bool:
    loop = ref()
    return loop is None or loop.is_closed()


def _finish_psycopg_async_conn(dbapi_conn: Any) -> bool:
    """Synchronously close a ``psycopg.AsyncConnection`` via ``pgconn.finish()``."""
    raw = getattr(dbapi_conn, "_connection", None)
    pgconn = getattr(raw, "pgconn", None)
    finish = getattr(pgconn, "finish", None)
    if not callable(finish):
        return False
    if not getattr(raw, "closed", False):
        with contextlib.suppress(Exception):
            raw._closed = True
        with contextlib.suppress(Exception):
            finish()
    return True


def _force_close_pooled_async_engine(engine: Any) -> None:
    """Close checked-in async pool connections without requiring a running event loop."""
    sync_engine = getattr(engine, "sync_engine", None)
    dispose_sync = getattr(sync_engine, "dispose", None)
    if callable(dispose_sync):
        pool = getattr(sync_engine, "pool", None)
        queue = getattr(pool, "_pool", None)
        if queue is not None and callable(getattr(queue, "get", None)):
            with contextlib.suppress(Exception):
                while True:
                    try:
                        record = queue.get(False)
                    except Exception:  # noqa: BLE001 — queue.Empty
                        break
                    dbapi_conn = getattr(record, "dbapi_connection", None)
                    if dbapi_conn is not None and _finish_psycopg_async_conn(dbapi_conn):
                        with contextlib.suppress(Exception):
                            record.dbapi_connection = None
        with contextlib.suppress(Exception):
            dispose_sync(close=False)
        return
    _close_async_client(engine)


def _dispose_async_engine_on_closing_loop(
    engine: Any,
    owner: asyncio.AbstractEventLoop | None,
) -> None:
    """Dispose ``engine`` synchronously before ``owner`` finishes closing."""
    dispose_async = getattr(engine, "dispose", None)
    if (
        owner is not None
        and not owner.is_closed()
        and not owner.is_running()
        and callable(dispose_async)
    ):
        try:
            coro = dispose_async()
            if inspect.isawaitable(coro):
                owner.run_until_complete(coro)
            return
        except Exception:  # noqa: BLE001
            pass
    _force_close_pooled_async_engine(engine)


def _install_loop_close_hook(loop: asyncio.AbstractEventLoop) -> None:
    """Wrap ``loop.close`` once so cached async engines dispose before the loop closes.

    Must be called while holding ``_ACTIVE_POOLS_LOCK``.
    """
    if loop in _HOOKED_LOOPS:
        return
    try:
        orig_close = loop.close
    except AttributeError:
        return
    loop_ref = weakref.ref(loop)
    orig_func = getattr(orig_close, "__func__", None)
    bound_to_loop = getattr(orig_close, "__self__", None) is loop and orig_func is not None
    saved_orig = None if bound_to_loop else orig_close
    closing = False

    def _close_with_engine_dispose() -> None:
        nonlocal closing
        if closing:
            return
        closing = True
        owner = loop_ref()
        engines_to_dispose: list[Any] = []
        if owner is not None:
            with _ACTIVE_POOLS_LOCK:
                _HOOKED_LOOPS.discard(owner)
                matching = [
                    k for k, (ref, _eng, _fac) in _ACTIVE_ASYNC_ENGINES.items() if ref() is owner
                ]
                for k in matching:
                    _ref, eng, _fac = _ACTIVE_ASYNC_ENGINES.pop(k)
                    engines_to_dispose.append(eng)
        try:
            for eng in engines_to_dispose:
                _dispose_async_engine_on_closing_loop(eng, owner)
        finally:
            closing = False
            if bound_to_loop and orig_func is not None:
                if owner is not None:
                    orig_func(owner)
            elif saved_orig is not None:
                saved_orig()

    try:
        loop.close = _close_with_engine_dispose  # type: ignore[method-assign]
    except (AttributeError, TypeError):
        return
    _HOOKED_LOOPS.add(loop)


def _dispose_async_engine_sync(
    engine: Any,
    loop_ref: weakref.ref[asyncio.AbstractEventLoop] | None = None,
) -> None:
    """Dispose an ``AsyncEngine`` without triggering ``MissingGreenlet`` errors."""
    dispose_async = getattr(engine, "dispose", None)
    owner = loop_ref() if loop_ref is not None else None
    if (
        owner is not None
        and not owner.is_closed()
        and owner.is_running()
        and callable(dispose_async)
    ):
        try:
            running_loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is owner:
            with contextlib.suppress(Exception):
                coro = dispose_async()
                if inspect.isawaitable(coro):
                    task = owner.create_task(coro)
                    _PENDING_ASYNC_CLOSES.add(task)
                    task.add_done_callback(_PENDING_ASYNC_CLOSES.discard)
            return
        try:
            fut = asyncio.run_coroutine_threadsafe(dispose_async(), owner)
            fut.result(timeout=5.0)
            return
        except Exception:  # noqa: BLE001
            pass
    _force_close_pooled_async_engine(engine)


class _AsyncSessionFactory:
    """Lazy session factory resolving the active loop's or thread's engine on call."""

    def __init__(self, postgres: Postgres, *, unpooled: bool) -> None:
        self._postgres = postgres
        self._unpooled = unpooled

    def __call__(self, **kwargs: Any) -> Any:
        aio = require_optional("sqlalchemy.ext.asyncio", extra="postgres")
        engine = (
            self._postgres.thread_async_engine()
            if self._unpooled
            else self._postgres.async_engine()
        )
        return aio.async_sessionmaker(engine, expire_on_commit=False)(**kwargs)


def _close_all_postgres_pools() -> None:
    """Close all cached ``Postgres`` connection pools and dispose async engines cleanly."""
    with _ACTIVE_POOLS_LOCK:
        pools = list(_ACTIVE_POOLS.values())
        _ACTIVE_POOLS.clear()
        async_entries = list(_ACTIVE_ASYNC_ENGINES.values())
        _ACTIVE_ASYNC_ENGINES.clear()
        thread_entries = list(_ACTIVE_THREAD_ASYNC_ENGINES.values())
        _ACTIVE_THREAD_ASYNC_ENGINES.clear()
    for pool in pools:
        close_fn = getattr(pool, "close", None)
        if callable(close_fn):
            with contextlib.suppress(Exception):
                close_fn()
    for loop_ref, engine, _factory in async_entries:
        _dispose_async_engine_sync(engine, loop_ref)
    for _thread_ref, engine, _factory in thread_entries:
        _dispose_async_engine_sync(engine)


atexit.register(_close_all_postgres_pools)


def _is_unpatched_psycopg_connect(psycopg_mod: Any) -> bool:
    """Return True unless ``psycopg.connect`` has been replaced by a test stub."""
    fn = getattr(psycopg_mod, "connect", None)
    conn_cls = getattr(psycopg_mod, "Connection", None)
    real = getattr(conn_cls, "connect", None) if conn_cls is not None else None
    if fn is None or real is None:
        return False
    if (
        getattr(fn, "__func__", None) is getattr(real, "__func__", None)
        and getattr(fn, "__self__", None) is conn_cls
    ):
        return getattr(conn_cls, "__module__", "").startswith("psycopg")
    return getattr(fn, "_real_connect", None) == real


def _storage_env_key(name: str) -> str:
    allowed = shared_env_group_names("storage")
    if name not in allowed:  # pragma: no cover
        raise ValueError(f"{name!r} is not declared in shared_env.yaml storage group")
    return name


def _run_probe(
    name: str,
    span_name: str,
    span_attrs: Mapping[str, Any],
    extra_secrets: tuple[str, ...],
    fn: Callable[[], str],
) -> ProbeResult:
    started = time.perf_counter()
    tracer = trace.get_tracer("infra2_sdk.storage")
    with tracer.start_as_current_span(span_name) as span:
        for attr_key, attr_val in span_attrs.items():
            span.set_attribute(attr_key, attr_val)
        try:
            detail = fn()
            return ProbeResult(
                name=name,
                ok=True,
                detail=detail,
                duration_ms=(time.perf_counter() - started) * 1000,
            )
        except Exception as exc:  # noqa: BLE001
            detail = redact_value(exc, extra_secrets=extra_secrets)
            # A span is a label that people search: it keeps the config values of the text.
            span_detail = redact_value(exc, extra_secrets=extra_secrets, config_tier=False)
            span.set_attribute("error.detail", span_detail)
            span.set_status(trace.StatusCode.ERROR, span_detail)
            return ProbeResult(
                name=name,
                ok=False,
                detail=detail,
                duration_ms=(time.perf_counter() - started) * 1000,
            )


def _parse_postgres_conninfo(dsn: str) -> dict[str, str]:
    """Return parsed libpq connection parameters from ``dsn``."""
    psycopg_mod = sys.modules.get("psycopg")
    conninfo_mod = getattr(psycopg_mod, "conninfo", None) if psycopg_mod is not None else None
    to_dict = getattr(conninfo_mod, "conninfo_to_dict", None) if conninfo_mod is not None else None
    if callable(to_dict):
        try:
            raw = to_dict(dsn)
        except Exception:  # noqa: BLE001 — fall back to URL query parsing
            pass
        else:
            if isinstance(raw, Mapping):
                return {str(k): str(v) for k, v in raw.items()}
    return dict(parse_qsl(urlsplit(dsn).query, keep_blank_values=True))


def _parse_postgres_option_keys(dsn: str) -> frozenset[str]:
    """Return normalized GUC names already set in a PostgreSQL URL's ``options`` query."""
    pairs = parse_qsl(urlsplit(dsn).query, keep_blank_values=True)
    keys: set[str] = set()
    for param, raw_val in pairs:
        if param != "options" or not raw_val.strip():
            continue
        try:
            tokens = shlex.split(raw_val)
        except ValueError:
            tokens = raw_val.split()
        idx = 0
        while idx < len(tokens):
            tok = tokens[idx]
            spec = ""
            if tok == "-c" and idx + 1 < len(tokens):
                spec = tokens[idx + 1]
                idx += 2
            elif (tok.startswith("-c") and len(tok) > 2) or (tok.startswith("--") and "=" in tok):
                spec = tok[2:]
                idx += 1
            else:
                idx += 1
                continue
            name, sep, _val = spec.partition("=")
            if sep and name.strip():
                keys.add(name.strip().lower().replace("-", "_"))
    return frozenset(keys)


def _validate_redis_url(value: str) -> str:
    text = value.strip()
    if not text:
        raise ValueError("Redis URL must not be empty")
    parsed = urlsplit(text)
    scheme = parsed.scheme.lower()
    if scheme not in {"redis", "rediss"}:
        raise ValueError(f"unsupported Redis URL scheme {parsed.scheme!r}")
    if not parsed.hostname:
        raise ValueError("Redis URL must include a hostname")
    checked_port(parsed, "Redis URL")
    db_raw = parsed.path.lstrip("/")
    if db_raw and not db_raw.isdigit():
        raise ValueError(f"invalid Redis database index {db_raw!r}")
    return text


class Postgres(ContractModel):
    """Standard ``psycopg`` adapter initialized from ``DATABASE_URL``."""

    url: str = Field(repr=False)
    connect_timeout: float = _DEFAULT_CONNECT_TIMEOUT
    statement_timeout: float | None = None
    lock_timeout: float | None = None
    idle_in_transaction_session_timeout: float | None = None
    tcp_user_timeout: float | None = None
    keepalives: bool | None = None
    keepalives_idle: int | None = None
    keepalives_interval: int | None = None
    keepalives_count: int | None = None
    pool_min_size: int = 0
    pool_max_size: int = 8
    pool_size: int | None = None
    pool_timeout: float | None = None

    @field_validator("url")
    @classmethod
    def _validate_pg_url(cls, value: str) -> str:
        normalize_postgres_dsn(value)
        return value.strip()

    @field_validator("connect_timeout")
    @classmethod
    def _validate_connect_timeout(cls, value: float) -> float:
        return validate_positive_float(value, label="connect_timeout")

    @field_validator("statement_timeout")
    @classmethod
    def _validate_stmt_timeout(cls, value: float | None) -> float | None:
        if value is None:
            return None
        return validate_positive_float(value, label="statement_timeout")

    @field_validator("lock_timeout")
    @classmethod
    def _validate_lock_timeout(cls, value: float | None) -> float | None:
        if value is None:
            return None
        return validate_positive_float(value, label="lock_timeout")

    @field_validator("idle_in_transaction_session_timeout")
    @classmethod
    def _validate_idle_in_tx_timeout(cls, value: float | None) -> float | None:
        if value is None:
            return None
        return validate_positive_float(value, label="idle_in_transaction_session_timeout")

    @field_validator("tcp_user_timeout", mode="before")
    @classmethod
    def _validate_tcp_user_timeout_not_bool(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("tcp_user_timeout must be finite")
        return value

    @field_validator("tcp_user_timeout", mode="after")
    @classmethod
    def _validate_tcp_user_timeout(cls, value: float | None) -> float | None:
        if value is None:
            return None
        return validate_positive_float(value, label="tcp_user_timeout", allow_zero=True)

    @field_validator("keepalives", mode="before")
    @classmethod
    def _validate_keepalives(cls, value: Any) -> bool | None:
        if value is None or isinstance(value, bool):
            return value
        raise ValueError("keepalives must be a boolean")

    @field_validator("keepalives_idle", "keepalives_interval", "keepalives_count", mode="before")
    @classmethod
    def _validate_keepalive_int(cls, value: Any, info: Any) -> int | None:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(f"{info.field_name} must be an integer >= 1")
        return value

    @field_validator("pool_size", mode="before")
    @classmethod
    def _validate_pool_size(cls, value: Any) -> int | None:
        if value is None:
            return None
        if isinstance(value, bool):
            raise ValueError("pool_size must be an integer >= 1")
        return int(value)

    @field_validator("pool_size", mode="after")
    @classmethod
    def _validate_pool_size_min(cls, value: int | None) -> int | None:
        if value is not None and value < 1:
            raise ValueError("pool_size must be an integer >= 1")
        return value

    @field_validator("pool_min_size", mode="before")
    @classmethod
    def _validate_pool_min_size(cls, value: Any) -> int:
        if isinstance(value, bool):
            raise ValueError("pool_min_size must be a non-negative integer")
        return int(value)

    @field_validator("pool_min_size", mode="after")
    @classmethod
    def _validate_pool_min_size_non_negative(cls, value: int) -> int:
        if value < 0:
            raise ValueError("pool_min_size must be a non-negative integer")
        return value

    @field_validator("pool_max_size", mode="before")
    @classmethod
    def _validate_pool_max_size(cls, value: Any) -> int:
        if isinstance(value, bool):
            raise ValueError("pool_max_size must be an integer >= 1")
        return int(value)

    @field_validator("pool_max_size", mode="after")
    @classmethod
    def _validate_pool_max_size_min(cls, value: int) -> int:
        if value < 1:
            raise ValueError("pool_max_size must be an integer >= 1")
        return value

    @field_validator("pool_timeout", mode="before")
    @classmethod
    def _validate_pool_timeout_not_bool(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("pool_timeout must be positive")
        return value

    @field_validator("pool_timeout", mode="after")
    @classmethod
    def _validate_pool_timeout(cls, value: float | None) -> float | None:
        if value is None:
            return None
        return validate_positive_float(value, label="pool_timeout")

    @model_validator(mode="after")
    def _validate_pool_bounds(self) -> Postgres:
        if self.pool_max_size < self.pool_min_size:
            raise ValueError("pool_max_size must be >= pool_min_size")
        return self

    @property
    def dsn(self) -> str:
        """Return normalized libpq ``postgresql://`` DSN for direct ``psycopg`` calls."""
        return normalize_postgres_dsn(self.url)

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
        *,
        env_var: str = "",
        connect_timeout: float = _DEFAULT_CONNECT_TIMEOUT,
        statement_timeout: float | None = None,
        lock_timeout: float | None = None,
        idle_in_transaction_session_timeout: float | None = None,
        tcp_user_timeout: float | None = None,
        keepalives: bool | None = None,
        keepalives_idle: int | None = None,
        keepalives_interval: int | None = None,
        keepalives_count: int | None = None,
        pool_min_size: int = 0,
        pool_max_size: int = 8,
        pool_size: int | None = None,
        pool_timeout: float | None = None,
    ) -> Self:
        env = os.environ if environ is None else environ
        key = env_var or _storage_env_key("DATABASE_URL")
        raw = env.get(key, "").strip()
        if not raw:
            raise ValueError(f"{key} is required")
        return cls(
            url=raw,
            connect_timeout=connect_timeout,
            statement_timeout=statement_timeout,
            lock_timeout=lock_timeout,
            idle_in_transaction_session_timeout=idle_in_transaction_session_timeout,
            tcp_user_timeout=tcp_user_timeout,
            keepalives=keepalives,
            keepalives_idle=keepalives_idle,
            keepalives_interval=keepalives_interval,
            keepalives_count=keepalives_count,
            pool_min_size=pool_min_size,
            pool_max_size=pool_max_size,
            pool_size=pool_size,
            pool_timeout=pool_timeout,
        )

    def _client_network_args(self, dsn: str) -> dict[str, int]:
        """Return libpq client-side dead-peer timeout kwargs respecting DSN overrides."""
        dsn_params = {
            k: v.strip()
            for k, v in _parse_postgres_conninfo(dsn).items()
            if isinstance(v, str) and v.strip()
        }
        args: dict[str, int] = {}
        if self.tcp_user_timeout is not None:
            args["tcp_user_timeout"] = (
                0 if self.tcp_user_timeout == 0 else ceil_min_one(self.tcp_user_timeout * 1000)
            )
        elif "tcp_user_timeout" not in dsn_params:
            args["tcp_user_timeout"] = ceil_min_one(_DEFAULT_TCP_USER_TIMEOUT * 1000)

        if self.keepalives is not None:
            args["keepalives"] = 1 if self.keepalives else 0
            keepalives_disabled = not self.keepalives
        elif "keepalives" not in dsn_params:
            args["keepalives"] = 1 if _DEFAULT_KEEPALIVES else 0
            keepalives_disabled = not _DEFAULT_KEEPALIVES
        else:
            keepalives_disabled = dsn_params["keepalives"] == "0"

        for key, value, default in (
            ("keepalives_idle", self.keepalives_idle, _DEFAULT_KEEPALIVES_IDLE),
            ("keepalives_interval", self.keepalives_interval, _DEFAULT_KEEPALIVES_INTERVAL),
            ("keepalives_count", self.keepalives_count, _DEFAULT_KEEPALIVES_COUNT),
        ):
            if value is not None:
                args[key] = value
            elif not keepalives_disabled and key not in dsn_params:
                args[key] = default
        return args

    def _client_network_key(self) -> tuple[tuple[str, int], ...]:
        return tuple(sorted(self._client_network_args(self.dsn).items()))

    def _pool_key_prefix(self) -> tuple[Any, ...]:
        timeout_arg = ceil_min_one(self.connect_timeout)
        eff_pool_timeout = float(timeout_arg) if self.pool_timeout is None else self.pool_timeout
        return (
            self.dsn,
            timeout_arg,
            self.statement_timeout,
            self.lock_timeout,
            self.idle_in_transaction_session_timeout,
            self.pool_min_size,
            self.pool_max_size,
            eff_pool_timeout,
            self._client_network_key(),
        )

    def _effective_async_limits(
        self,
    ) -> tuple[int, int, int, int, int, float, tuple[tuple[str, int], ...]]:
        timeout_arg = ceil_min_one(self.connect_timeout)
        eff_stmt = (
            _DEFAULT_STATEMENT_TIMEOUT if self.statement_timeout is None else self.statement_timeout
        )
        eff_lock = _DEFAULT_LOCK_TIMEOUT if self.lock_timeout is None else self.lock_timeout
        eff_idle = (
            _DEFAULT_IDLE_IN_TX_TIMEOUT
            if self.idle_in_transaction_session_timeout is None
            else self.idle_in_transaction_session_timeout
        )
        eff_pool_size = _DEFAULT_ASYNC_POOL_SIZE if self.pool_size is None else self.pool_size
        eff_pool_timeout = float(timeout_arg) if self.pool_timeout is None else self.pool_timeout
        return (
            timeout_arg,
            ceil_min_one(eff_stmt * 1000),
            ceil_min_one(eff_lock * 1000),
            ceil_min_one(eff_idle * 1000),
            eff_pool_size,
            eff_pool_timeout,
            self._client_network_key(),
        )

    def _async_key_prefix(self) -> tuple[Any, ...]:
        return (self.dsn, *self._effective_async_limits())

    def _thread_async_key_prefix(self) -> tuple[Any, ...]:
        timeout_arg, stmt_ms, lock_ms, idle_ms, _eff_pool_size, _eff_pool_timeout, net_key = (
            self._effective_async_limits()
        )
        return (self.dsn, timeout_arg, stmt_ms, lock_ms, idle_ms, net_key)

    def _async_engine_target(self) -> tuple[Any, dict[str, Any], tuple[Any, ...]]:
        sql = require_optional("sqlalchemy", extra="postgres")
        sql_errors = require_optional("sqlalchemy.exc", extra="postgres")
        require_optional("psycopg", extra="postgres")
        timeout_arg, stmt_ms, lock_ms, idle_ms, eff_pool_size, eff_pool_timeout, net_key = (
            self._effective_async_limits()
        )
        url_opt_keys = _parse_postgres_option_keys(self.dsn)
        extra_opts: list[str] = []
        if self.statement_timeout is not None or "statement_timeout" not in url_opt_keys:
            extra_opts.append(f"-c statement_timeout={stmt_ms}")
        if self.lock_timeout is not None or "lock_timeout" not in url_opt_keys:
            extra_opts.append(f"-c lock_timeout={lock_ms}")
        if (
            self.idle_in_transaction_session_timeout is not None
            or "idle_in_transaction_session_timeout" not in url_opt_keys
        ):
            extra_opts.append(f"-c idle_in_transaction_session_timeout={idle_ms}")
        dsn, merged_opts = merge_postgres_options(self.dsn, *extra_opts)
        connect_args: dict[str, Any] = {
            "connect_timeout": timeout_arg,
            "options": merged_opts,
            **self._client_network_args(self.dsn),
        }
        try:
            sa_url = sql.make_url(dsn).set(drivername="postgresql+psycopg")
        except (ValueError, sql_errors.ArgumentError) as exc:
            detail = redact_value(exc, extra_secrets=(self.url, self.dsn))
            raise ValueError(f"invalid PostgreSQL URL: {detail}") from None
        key_prefix = (
            self.dsn,
            timeout_arg,
            stmt_ms,
            lock_ms,
            idle_ms,
            eff_pool_size,
            eff_pool_timeout,
            net_key,
        )
        return sa_url, connect_args, key_prefix

    def async_engine(self) -> Any:
        """Return a loop-scoped pooled SQLAlchemy ``AsyncEngine`` (``postgresql+psycopg://``).

        Defaults to ``statement_timeout=30s``, ``lock_timeout=15s``,
        ``idle_in_transaction_session_timeout=60s``, and ``pool_size=15``.
        Requires a running event loop; use ``async_session_factory()`` or ``async_session()``
        when setting up outside an active loop.
        """
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            raise RuntimeError(
                "Postgres.async_engine() requires a running event loop; "
                "use async_session_factory() or async_session() from async code"
            ) from None
        if running_loop.is_closed():
            raise RuntimeError(
                "Postgres.async_engine() requires a running event loop; "
                "use async_session_factory() or async_session() from async code"
            )
        aio = require_optional("sqlalchemy.ext.asyncio", extra="postgres")
        sa_url, connect_args, key_prefix = self._async_engine_target()
        _, _, _, _, eff_pool_size, eff_pool_timeout, _ = self._effective_async_limits()
        factory = aio.create_async_engine
        cache_key = (*key_prefix, id(running_loop))
        stale_engines: list[tuple[weakref.ref[asyncio.AbstractEventLoop] | None, Any]] = []
        with _ACTIVE_POOLS_LOCK:
            dead_keys = [
                k
                for k, (ref, _eng, _fac) in _ACTIVE_ASYNC_ENGINES.items()
                if k != cache_key and _is_loop_dead_or_closed(ref)
            ]
            for dk in dead_keys:
                dead_ref, dead_eng, _ = _ACTIVE_ASYNC_ENGINES.pop(dk)
                stale_engines.append((dead_ref, dead_eng))
            entry = _ACTIVE_ASYNC_ENGINES.get(cache_key)
            if entry is not None:
                ref, cached_engine, cached_factory = entry
                if ref() is running_loop and cached_factory == factory:
                    return cached_engine
                _ACTIVE_ASYNC_ENGINES.pop(cache_key, None)
                stale_engines.append((ref, cached_engine))
            new_ref = weakref.ref(running_loop)
            created = factory(
                sa_url,
                pool_size=eff_pool_size,
                max_overflow=0,
                pool_timeout=eff_pool_timeout,
                pool_pre_ping=True,
                connect_args=connect_args,
                isolation_level="READ COMMITTED",
                hide_parameters=True,
            )
            _ACTIVE_ASYNC_ENGINES[cache_key] = (new_ref, created, factory)
            _install_loop_close_hook(running_loop)
        for stale_ref, stale in stale_engines:
            _dispose_async_engine_sync(stale, stale_ref)
        return created

    def thread_async_engine(self) -> Any:
        """Return a per-thread unpooled (``NullPool``) SQLAlchemy ``AsyncEngine``.

        Use this for worker threads running their own event loop so no engine or asyncio lock
        is ever shared across two concurrent event loops. Dead-thread entries are swept and
        disposed on access.
        """
        aio = require_optional("sqlalchemy.ext.asyncio", extra="postgres")
        sa_pool = require_optional("sqlalchemy.pool", extra="postgres")
        sa_url, connect_args, _key_prefix = self._async_engine_target()
        thread_key_prefix = self._thread_async_key_prefix()
        factory = aio.create_async_engine
        current_thread = threading.current_thread()
        cache_key = (*thread_key_prefix, current_thread.ident)
        stale_engines: list[Any] = []
        with _ACTIVE_POOLS_LOCK:
            dead_keys = [
                k
                for k, (t_ref, _eng, _fac) in _ACTIVE_THREAD_ASYNC_ENGINES.items()
                if k != cache_key and _is_thread_dead(t_ref)
            ]
            for dk in dead_keys:
                _, dead_eng, _ = _ACTIVE_THREAD_ASYNC_ENGINES.pop(dk)
                stale_engines.append(dead_eng)
            entry = _ACTIVE_THREAD_ASYNC_ENGINES.get(cache_key)
            if entry is not None:
                t_ref, cached_engine, cached_factory = entry
                if t_ref() is current_thread and cached_factory == factory:
                    for stale in stale_engines:
                        _dispose_async_engine_sync(stale)
                    return cached_engine
                _ACTIVE_THREAD_ASYNC_ENGINES.pop(cache_key, None)
                stale_engines.append(cached_engine)
            created = factory(
                sa_url,
                poolclass=sa_pool.NullPool,
                connect_args=connect_args,
                isolation_level="READ COMMITTED",
                hide_parameters=True,
            )
            _ACTIVE_THREAD_ASYNC_ENGINES[cache_key] = (
                weakref.ref(current_thread),
                created,
                factory,
            )
        for stale in stale_engines:
            _dispose_async_engine_sync(stale)
        return created

    def async_session_factory(self, *, unpooled: bool = False) -> Any:
        """Return a lazy session factory bound to the active loop's or thread's engine."""
        require_optional("sqlalchemy.ext.asyncio", extra="postgres")
        return _AsyncSessionFactory(self, unpooled=unpooled)

    @asynccontextmanager
    async def async_session(self, *, unpooled: bool = False) -> AsyncIterator[Any]:
        """Yield a SQLAlchemy ``AsyncSession`` from the pooled or per-thread engine."""
        factory = self.async_session_factory(unpooled=unpooled)
        async with factory() as session:
            yield session

    def pool(self, *, row_factory: Any = None) -> Any:
        """Return a thread-safe cached ``psycopg_pool.ConnectionPool`` for this configuration."""
        require_optional("psycopg", extra="postgres")
        psycopg_pool = require_optional("psycopg_pool", extra="postgres")
        key = (*self._pool_key_prefix(), row_factory)
        with _ACTIVE_POOLS_LOCK:
            cached = _ACTIVE_POOLS.get(key)
            if cached is not None and not getattr(cached, "closed", False):
                return cached
            _ACTIVE_POOLS.pop(key, None)
            overrides = {"row_factory": row_factory} if row_factory is not None else {}
            dsn, connect_kw = self._connect_target(overrides)
            timeout_arg = ceil_min_one(self.connect_timeout)
            eff_pool_timeout = (
                float(timeout_arg) if self.pool_timeout is None else self.pool_timeout
            )
            pool_cls = psycopg_pool.ConnectionPool
            created = pool_cls(
                dsn,
                min_size=self.pool_min_size,
                max_size=self.pool_max_size,
                timeout=eff_pool_timeout,
                kwargs=connect_kw,
                check=getattr(pool_cls, "check_connection", None),
                open=True,
            )
            _ACTIVE_POOLS[key] = created
            return created

    def close(self) -> None:
        """Close cached pools and dispose cached async engines matching this configuration."""
        prefix = self._pool_key_prefix()
        async_prefix = self._async_key_prefix()
        thread_prefix = self._thread_async_key_prefix()
        to_close: list[Any] = []
        to_dispose: list[tuple[weakref.ref[asyncio.AbstractEventLoop] | None, Any]] = []
        with _ACTIVE_POOLS_LOCK:
            matching = [key for key in _ACTIVE_POOLS if key[: len(prefix)] == prefix]
            for key in matching:
                to_close.append(_ACTIVE_POOLS.pop(key))
            matching_async = [
                key for key in _ACTIVE_ASYNC_ENGINES if key[: len(async_prefix)] == async_prefix
            ]
            for key in matching_async:
                loop_ref, engine, _ = _ACTIVE_ASYNC_ENGINES.pop(key)
                to_dispose.append((loop_ref, engine))
            matching_thread = [
                key
                for key in _ACTIVE_THREAD_ASYNC_ENGINES
                if key[: len(thread_prefix)] == thread_prefix
            ]
            for key in matching_thread:
                _thread_ref, engine, _ = _ACTIVE_THREAD_ASYNC_ENGINES.pop(key)
                to_dispose.append((None, engine))
        for pool in to_close:
            close_fn = getattr(pool, "close", None)
            if callable(close_fn):
                with contextlib.suppress(Exception):
                    close_fn()
        for loop_ref, engine in to_dispose:
            _dispose_async_engine_sync(engine, loop_ref)

    @classmethod
    def close_pools(cls) -> None:
        """Close all cached ``Postgres`` connection pools and async engines across the process."""
        _close_all_postgres_pools()

    @classmethod
    async def aclose_engines(cls) -> None:
        """Asynchronously dispose all cached SQLAlchemy async engines across the process."""
        try:
            running_loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        with _ACTIVE_POOLS_LOCK:
            pooled_entries = list(_ACTIVE_ASYNC_ENGINES.values())
            _ACTIVE_ASYNC_ENGINES.clear()
            thread_entries = list(_ACTIVE_THREAD_ASYNC_ENGINES.values())
            _ACTIVE_THREAD_ASYNC_ENGINES.clear()
        for loop_ref, engine, _factory in pooled_entries:
            owner = loop_ref()
            if owner is running_loop and running_loop is not None:
                dispose = getattr(engine, "dispose", None)
                if callable(dispose):
                    with contextlib.suppress(Exception):
                        await dispose()
            else:
                _dispose_async_engine_sync(engine, loop_ref)
        for _thread_ref, engine, _factory in thread_entries:
            dispose = getattr(engine, "dispose", None)
            if callable(dispose):
                with contextlib.suppress(Exception):
                    await dispose()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> bool:
        del exc
        self.close()
        return False

    def _connect_target(self, overrides: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
        connect_kw = dict(overrides)
        timeout_arg = ceil_min_one(self.connect_timeout)
        connect_kw.setdefault("connect_timeout", timeout_arg)
        dsn = self.dsn
        for key, value in self._client_network_args(dsn).items():
            connect_kw.setdefault(key, value)
        if "options" not in connect_kw:
            extra_opts: list[str] = []
            if self.statement_timeout is not None:
                stmt_ms = ceil_min_one(self.statement_timeout * 1000)
                extra_opts.append(f"-c statement_timeout={stmt_ms}")
            if self.lock_timeout is not None:
                lock_ms = ceil_min_one(self.lock_timeout * 1000)
                extra_opts.append(f"-c lock_timeout={lock_ms}")
            if self.idle_in_transaction_session_timeout is not None:
                idle_ms = ceil_min_one(self.idle_in_transaction_session_timeout * 1000)
                extra_opts.append(f"-c idle_in_transaction_session_timeout={idle_ms}")
            if extra_opts:
                dsn, merged_opts = merge_postgres_options(dsn, *extra_opts)
                connect_kw["options"] = merged_opts
        return dsn, connect_kw

    def connect(self, **kwargs: Any) -> Any:
        """Open a ``psycopg`` connection with normalized DSN and timeout defaults."""
        psycopg = require_optional("psycopg", extra="postgres")
        dsn, connect_kw = self._connect_target(kwargs)
        tracer = trace.get_tracer("infra2_sdk.storage")
        with tracer.start_as_current_span("postgres.connect"):
            return psycopg.connect(dsn, **connect_kw)

    @contextmanager
    def connection(
        self,
        *,
        row_factory: Any = None,
        timeout: float | None = None,
        direct: bool = False,
    ) -> Iterator[Any]:
        """Yield a pooled transactional connection, or direct connect on bypass."""
        psycopg = require_optional("psycopg", extra="postgres")
        if direct or not _is_unpatched_psycopg_connect(psycopg):
            kw: dict[str, Any] = {"row_factory": row_factory} if row_factory is not None else {}
            with self.connect(**kw) as conn:
                yield conn
            return
        pool = self.pool(row_factory=row_factory)
        conn_ctx = pool.connection(timeout=timeout) if timeout is not None else pool.connection()
        with conn_ctx as conn, conn.transaction():
            yield conn

    def probe(
        self,
        *,
        write: bool = False,
        name: str = "postgres",
        probe_table: str = "infra2_sdk_probe",
        pooled: bool = False,
    ) -> ProbeResult:
        """Verify PostgreSQL connectivity (`SELECT 1`) and optional temp-table round-trip."""
        if not _PROBE_TABLE_RE.fullmatch(probe_table):
            raise ValueError("probe_table must be a valid SQL identifier")
        psycopg = require_optional("psycopg", extra="postgres")
        timeout_arg = ceil_min_one(self.connect_timeout)
        eff_stmt = (
            self.statement_timeout if self.statement_timeout is not None else float(timeout_arg)
        )
        stmt_ms = ceil_min_one(eff_stmt * 1000)

        def _check() -> str:
            if pooled:
                conn_ctx = self.connection(timeout=self.pool_timeout)
            else:
                target_dsn, target_opts = merge_postgres_options(
                    self.dsn, f"-c statement_timeout={stmt_ms}"
                )
                conn_ctx = psycopg.connect(
                    target_dsn,
                    connect_timeout=timeout_arg,
                    options=target_opts,
                    **self._client_network_args(self.dsn),
                )
            with conn_ctx as conn, conn.cursor() as cur:
                if pooled:
                    cur.execute(f"SET LOCAL statement_timeout = '{stmt_ms}ms'")
                cur.execute("SELECT 1")
                row = cur.fetchone()
                if not row or row[0] != 1:
                    raise RuntimeError("SELECT 1 returned unexpected result")
                if write:
                    quoted = f'"{probe_table}"'
                    cur.execute("SET LOCAL transaction_read_only = off")
                    cur.execute(
                        f"CREATE TEMP TABLE IF NOT EXISTS {quoted} "
                        "(id TEXT PRIMARY KEY, title TEXT NOT NULL) ON COMMIT DROP"
                    )
                    cur.execute(
                        f"INSERT INTO {quoted} (id, title) VALUES ('probe-1', 'ok') "
                        "ON CONFLICT (id) DO UPDATE SET title = EXCLUDED.title"
                    )
                    cur.execute(f"SELECT title FROM {quoted} WHERE id = 'probe-1'")
                    w_row = cur.fetchone()
                    cur.execute(f"DELETE FROM {quoted} WHERE id = 'probe-1'")
                    if not w_row or w_row[0] != "ok":
                        raise RuntimeError(f"temp-table round-trip returned {w_row!r}")
            return "ok (write verified)" if write else "ok"

        return _run_probe(
            name,
            "postgres.probe",
            {"db.system.name": "postgresql"},
            (self.url, self.dsn),
            _check,
        )


_PENDING_ASYNC_CLOSES: set[asyncio.Task[Any]] = set()


def _close_sync_client(client: Any) -> None:
    close_fn = getattr(client, "close", None)
    if callable(close_fn):
        with contextlib.suppress(Exception):
            close_fn()


def _close_async_client(client: Any) -> None:
    async_close = getattr(client, "aclose", None) or getattr(client, "close", None)
    if not callable(async_close):
        return
    with contextlib.suppress(Exception):
        res = async_close()
        if not inspect.isawaitable(res):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None and not loop.is_closed():
            task = loop.create_task(res)
            _PENDING_ASYNC_CLOSES.add(task)
            task.add_done_callback(_PENDING_ASYNC_CLOSES.discard)
            return
        try:
            asyncio.run(res)
        except Exception:  # noqa: BLE001
            close_coro = getattr(res, "close", None)
            if callable(close_coro):
                with contextlib.suppress(Exception):
                    close_coro()


class _RedisClientBox:
    """Lifecycle-isolated container so ``weakref.finalize`` never retains ``Redis`` itself."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.sync_client: Any | None = None
        self.sync_factory: Any | None = None
        self.probe_client: Any | None = None
        self.probe_factory: Any | None = None
        # key: loop id (or None outside a running loop) -> (loop_ref, client, factory)
        self.async_clients: dict[int | None, tuple[weakref.ref[Any] | None, Any, Any]] = {}

    def close(self) -> None:
        with self.lock:
            sync_clients = [c for c in (self.sync_client, self.probe_client) if c is not None]
            self.sync_client = None
            self.sync_factory = None
            self.probe_client = None
            self.probe_factory = None
            async_entries = list(self.async_clients.values())
            self.async_clients.clear()
        for client in sync_clients:
            _close_sync_client(client)
        for _loop_ref, async_client, _factory in async_entries:
            _close_async_client(async_client)


class Redis(ContractModel):
    """Standard ``redis`` (``redis-py``) adapter initialized from ``REDIS_URL``."""

    url: str = Field(repr=False)
    connect_timeout: float = _DEFAULT_CONNECT_TIMEOUT
    socket_timeout: float = _DEFAULT_CONNECT_TIMEOUT
    tls_verify: bool = True

    _box: _RedisClientBox = PrivateAttr(default_factory=_RedisClientBox)

    def model_post_init(self, context: Any) -> None:
        del context
        weakref.finalize(self, _RedisClientBox.close, self._box)

    @field_validator("url")
    @classmethod
    def _validate_url(cls, value: str) -> str:
        return _validate_redis_url(value)

    @field_validator("connect_timeout", "socket_timeout")
    @classmethod
    def _validate_timeouts(cls, value: float) -> float:
        return validate_positive_float(value, label="timeout")

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
        *,
        env_var: str = "",
        connect_timeout: float = _DEFAULT_CONNECT_TIMEOUT,
        socket_timeout: float = _DEFAULT_CONNECT_TIMEOUT,
        tls_verify: bool = True,
    ) -> Self:
        env = os.environ if environ is None else environ
        key = env_var or _storage_env_key("REDIS_URL")
        raw = env.get(key, "").strip()
        if not raw:
            raise ValueError(f"{key} is required")
        return cls(
            url=raw,
            connect_timeout=connect_timeout,
            socket_timeout=socket_timeout,
            tls_verify=tls_verify,
        )

    def _client_kwargs(self, overrides: Mapping[str, Any]) -> dict[str, Any]:
        kw = dict(overrides)
        kw.setdefault("socket_connect_timeout", self.connect_timeout)
        kw.setdefault("socket_timeout", self.socket_timeout)
        if self.url.lower().startswith("rediss://") and not self.tls_verify:
            kw.setdefault("ssl_cert_reqs", "none")
        return kw

    def client(self, **kwargs: Any) -> Any:
        """Return a cached synchronous ``redis.Redis`` client, or build uncached on overrides."""
        redis_mod = require_optional("redis", extra="redis")
        if kwargs:
            return redis_mod.Redis.from_url(self.url, **self._client_kwargs(kwargs))
        factory = redis_mod.Redis.from_url
        stale_client: Any | None = None
        with self._box.lock:
            if self._box.sync_client is None or self._box.sync_factory != factory:
                stale_client = self._box.sync_client
                self._box.sync_client = factory(self.url, **self._client_kwargs({}))
                self._box.sync_factory = factory
            cached = self._box.sync_client
        if stale_client is not None:
            _close_sync_client(stale_client)
        return cached

    def async_client(self, **kwargs: Any) -> Any:
        """Return a loop-scoped cached ``redis.asyncio.Redis`` client, or uncached on overrides."""
        redis_async = require_optional("redis.asyncio", extra="redis")
        if kwargs:
            return redis_async.Redis.from_url(self.url, **self._client_kwargs(kwargs))
        factory = redis_async.Redis.from_url
        try:
            running_loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is not None and running_loop.is_closed():
            running_loop = None
        loop_key = id(running_loop) if running_loop is not None else None
        stale_clients: list[Any] = []
        with self._box.lock:
            dead_keys = [
                k
                for k, (ref, _cli, _fac) in self._box.async_clients.items()
                if k != loop_key and ref is not None and ref() is None
            ]
            for dk in dead_keys:
                _, dead_cli, _ = self._box.async_clients.pop(dk)
                stale_clients.append(dead_cli)
            entry = self._box.async_clients.get(loop_key)
            if entry is not None:
                ref, client, cached_factory = entry
                same_loop = (ref is None and running_loop is None) or (
                    ref is not None and ref() is running_loop
                )
                if same_loop and cached_factory == factory:
                    return client
                stale_clients.append(client)
            new_ref = weakref.ref(running_loop) if running_loop is not None else None
            new_client = factory(self.url, **self._client_kwargs({}))
            self._box.async_clients[loop_key] = (new_ref, new_client, factory)
        for stale in stale_clients:
            _close_async_client(stale)
        return new_client

    def close(self) -> None:
        """Close cached synchronous and asynchronous Redis clients cleanly."""
        self._box.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> bool:
        self.close()
        return False

    def probe(
        self,
        *,
        write: bool = False,
        key_prefix: str = "sdk:probe:",
        name: str = "redis",
        pooled: bool = True,
    ) -> ProbeResult:
        """Verify Redis connectivity with PING and optional SETEX/GET/DEL round-trip."""
        redis_mod = require_optional("redis", extra="redis")

        def _get_probe_client() -> Any:
            factory = redis_mod.Redis.from_url
            if not pooled:
                return factory(self.url, **self._client_kwargs({"decode_responses": True}))
            stale_probe: Any | None = None
            with self._box.lock:
                if self._box.probe_client is None or self._box.probe_factory != factory:
                    stale_probe = self._box.probe_client
                    self._box.probe_client = factory(
                        self.url,
                        **self._client_kwargs({"decode_responses": True}),
                    )
                    self._box.probe_factory = factory
                cached_probe = self._box.probe_client
            if stale_probe is not None:
                _close_sync_client(stale_probe)
            return cached_probe

        def _drop_probe_client(client: Any) -> None:
            with self._box.lock:
                if self._box.probe_client is client:
                    self._box.probe_client = None
                    self._box.probe_factory = None
            _close_sync_client(client)

        def _check() -> str:
            client = _get_probe_client()
            try:
                if not client.ping():
                    raise RuntimeError("Redis PING did not return PONG")
                if write:
                    key = f"{key_prefix}{secrets.token_hex(8)}"
                    token = secrets.token_hex(12)
                    client.setex(key, 30, token)
                    try:
                        fetched = client.get(key)
                        if fetched != token:
                            raise RuntimeError(
                                f"Redis GET returned {fetched!r}, expected {token!r}"
                            )
                    finally:
                        with contextlib.suppress(Exception):
                            client.delete(key)
                return "ok (write verified)" if write else "ok"
            except Exception:
                if pooled:
                    _drop_probe_client(client)
                raise
            finally:
                if not pooled:
                    _close_sync_client(client)

        return _run_probe(name, "redis.probe", {"db.system.name": "redis"}, (self.url,), _check)


class S3NotFoundError(LookupError):
    """Raised when an S3 object key does not exist on a read."""


class S3UnavailableError(RuntimeError):
    """Raised when S3 is unreachable or fails an object operation."""


def _s3_error_code(exc: BaseException) -> str:
    resp = getattr(exc, "response", None)
    if not isinstance(resp, Mapping):
        return ""
    error = resp.get("Error")
    if not isinstance(error, Mapping):
        return ""
    return str(error.get("Code", ""))


def _s3_http_status(exc: BaseException) -> Any:
    resp = getattr(exc, "response", None)
    if not isinstance(resp, Mapping):
        return None
    meta = resp.get("ResponseMetadata")
    return meta.get("HTTPStatusCode") if isinstance(meta, Mapping) else None


def _is_s3_bucket_missing(exc: BaseException) -> bool:
    code = _s3_error_code(exc)
    status = _s3_http_status(exc)
    return status == 404 or code in {"404", "NoSuchBucket", "NotFound"}


def _is_s3_key_not_found(exc: BaseException) -> bool:
    code = _s3_error_code(exc)
    status = _s3_http_status(exc)
    return code == "NoSuchKey" or (status == 404 and code == "NotFound")


# PostgreSQL SQLSTATE codes that indicate the server cannot accept or keep a connection:
# 08xxx connection exceptions, 57P01 admin shutdown, 57P02 crash shutdown,
# 57P03 cannot connect now, 53300 too many connections.
# Excludes 57014 (query_canceled / statement timeout), 40P01 (deadlock),
# 42xxx (schema/syntax errors like undefined_column), and 23xxx (integrity violations).
_PG_UNAVAILABLE_SQLSTATES = frozenset({"57P01", "57P02", "57P03", "53300"})
_S3_SERVER_ERROR_CODES = frozenset({"InternalError", "ServiceUnavailable", "SlowDown"})


@functools.cache
def _s3_operation_names() -> frozenset[str]:
    import botocore.session

    return frozenset(botocore.session.get_session().get_service_model("s3").operation_names)


def _is_psycopg_unavailable(exc: BaseException) -> bool:
    pool_mod = sys.modules.get("psycopg_pool")
    if pool_mod is not None:
        pool_timeout = getattr(pool_mod, "PoolTimeout", None)
        if pool_timeout is not None and isinstance(exc, pool_timeout):
            return True
    pg_mod = sys.modules.get("psycopg")
    if pg_mod is None:
        return False
    pg_error = getattr(pg_mod, "Error", None)
    if pg_error is None or not isinstance(exc, pg_error):
        return False
    pg_errors = getattr(pg_mod, "errors", None)
    conn_timeout = getattr(pg_errors, "ConnectionTimeout", None) if pg_errors is not None else None
    if conn_timeout is not None and isinstance(exc, conn_timeout):
        return True
    sqlstate = getattr(exc, "sqlstate", None)
    if isinstance(sqlstate, str):
        return sqlstate.startswith("08") or sqlstate in _PG_UNAVAILABLE_SQLSTATES
    pg_op_error = getattr(pg_mod, "OperationalError", None)
    # libpq raises exact psycopg.OperationalError with sqlstate=None for connect/disconnect
    # failures; subclasses with sqlstate=None (CancellationTimeout, PipelineAborted) are excluded.
    return pg_op_error is not None and type(exc) is pg_op_error and sqlstate is None


def unavailable_store(exc: BaseException) -> Literal["postgres", "redis", "s3"] | None:
    """Return the store name when ``exc`` means a store is unreachable, lost, or timed out.

    Covers PostgreSQL (``psycopg``, ``psycopg_pool``, and SQLAlchemy ``DBAPIError.orig`` /
    ``TimeoutError`` / ``DisconnectionError``), Redis (``ConnectionError`` excluding auth
    failures, and ``TimeoutError``), and S3 (``S3UnavailableError``, botocore connection/timeout
    errors excluding ``SSLError``, and 5xx ``ClientError``). Schema errors, constraint violations,
    statement timeouts, deadlocks, missing S3 keys, and auth errors return ``None``.
    """
    if isinstance(exc, S3UnavailableError):
        return "s3"
    if isinstance(exc, S3NotFoundError):
        return None
    sa_exc = sys.modules.get("sqlalchemy.exc")
    if sa_exc is not None:
        if isinstance(exc, (sa_exc.TimeoutError, sa_exc.DisconnectionError)):
            return "postgres"
        if isinstance(exc, sa_exc.DBAPIError):
            if getattr(exc, "connection_invalidated", False):
                return "postgres"
            orig = getattr(exc, "orig", None)
            if orig is None:
                return None
            if isinstance(orig, (ConnectionError, TimeoutError)):
                return "postgres"
            return "postgres" if _is_psycopg_unavailable(orig) else None
    if _is_psycopg_unavailable(exc):
        return "postgres"
    redis_exc = sys.modules.get("redis.exceptions")
    if redis_exc is not None:
        auth_errors = tuple(
            cls
            for name in ("AuthenticationError", "AuthorizationError")
            if (cls := getattr(redis_exc, name, None)) is not None
        )
        if auth_errors and isinstance(exc, auth_errors):
            return None
        if isinstance(exc, (redis_exc.ConnectionError, redis_exc.TimeoutError)):
            return "redis"
    botocore_exc = sys.modules.get("botocore.exceptions")
    if botocore_exc is not None:
        if isinstance(exc, botocore_exc.ClientError):
            op_name = getattr(exc, "operation_name", None)
            if not op_name or op_name not in _s3_operation_names():
                return None
            status = _s3_http_status(exc)
            if isinstance(status, int):
                return "s3" if 500 <= status <= 599 else None
            return "s3" if _s3_error_code(exc) in _S3_SERVER_ERROR_CODES else None
        if isinstance(exc, botocore_exc.SSLError):
            return None
        s3_net_errors = (
            botocore_exc.ConnectionError,
            botocore_exc.ConnectionClosedError,
            botocore_exc.ReadTimeoutError,
            botocore_exc.IncompleteReadError,
        )
        if isinstance(exc, s3_net_errors):
            return "s3"
    return None


class _S3ClientBox:
    """Lifecycle-isolated container so ``weakref.finalize`` never retains ``S3`` itself."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.internal_client: Any | None = None
        self.internal_factory: Any | None = None
        self.public_client: Any | None = None
        self.public_factory: Any | None = None

    def close(self) -> None:
        with self.lock:
            clients = [c for c in (self.internal_client, self.public_client) if c is not None]
            self.internal_client = None
            self.internal_factory = None
            self.public_client = None
            self.public_factory = None
        for client in clients:
            _close_sync_client(client)


class S3(ContractModel):
    """Standard ``boto3`` S3 adapter with lazy client caching and public presigning."""

    bucket: str
    access_key_id: str = Field(repr=False)
    secret_access_key: str = Field(repr=False)
    endpoint_url: str | None = None
    region: str = "us-east-1"
    use_path_style: bool = True
    public_endpoint_url: str | None = None
    connect_timeout: float = _DEFAULT_CONNECT_TIMEOUT
    read_timeout: float = 10.0

    _box: _S3ClientBox = PrivateAttr(default_factory=_S3ClientBox)

    def model_post_init(self, context: Any) -> None:
        del context
        weakref.finalize(self, _S3ClientBox.close, self._box)

    @field_validator("endpoint_url", mode="before")
    @classmethod
    def _validate_endpoint(cls, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise TypeError("S3 endpoint_url must be a string")
        text = value.strip()
        if not text:
            return None
        validate_http_url(text, label="S3 endpoint_url")
        return text

    @field_validator("public_endpoint_url", mode="before")
    @classmethod
    def _validate_public_endpoint(cls, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise TypeError("S3 public_endpoint_url must be a string")
        text = value.strip()
        if not text:
            return None
        validate_http_url(text, label="S3 public_endpoint_url")
        return text

    @field_validator("bucket", "access_key_id", "secret_access_key", "region")
    @classmethod
    def _require_non_empty(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("S3 setting value must not be empty")
        return text

    @field_validator("connect_timeout", "read_timeout")
    @classmethod
    def _validate_timeouts(cls, value: float) -> float:
        return validate_positive_float(value, label="timeout")

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
        *,
        bucket_env: str = "",
        connect_timeout: float = _DEFAULT_CONNECT_TIMEOUT,
        read_timeout: float = 10.0,
    ) -> Self:
        """Build ``S3`` from canonical ``shared_env.yaml`` S3 variables."""
        env = os.environ if environ is None else environ
        style_key = _storage_env_key("S3_USE_PATH_STYLE")
        use_path_style = parse_bool_env(env.get(style_key), default=True, label=style_key)
        endpoint_key = _storage_env_key("S3_ENDPOINT")
        target_bucket_key = bucket_env or _storage_env_key("S3_BUCKET")
        access_key_name = _storage_env_key("S3_ACCESS_KEY")
        secret_key_name = _storage_env_key("S3_SECRET_KEY")
        required_pairs = (
            (endpoint_key, env.get(endpoint_key, "").strip()),
            (target_bucket_key, env.get(target_bucket_key, "").strip()),
            (access_key_name, env.get(access_key_name, "").strip()),
            (secret_key_name, env.get(secret_key_name, "").strip()),
        )
        missing = [key for key, value in required_pairs if not value]
        if missing:
            raise ValueError(f"S3 missing required environment variable(s): {', '.join(missing)}")
        return cls(
            endpoint_url=required_pairs[0][1],
            bucket=required_pairs[1][1],
            access_key_id=required_pairs[2][1],
            secret_access_key=required_pairs[3][1],
            region=env.get(_storage_env_key("S3_REGION"), "").strip() or "us-east-1",
            use_path_style=use_path_style,
            public_endpoint_url=env.get(_storage_env_key("S3_PUBLIC_ENDPOINT"), "").strip() or None,
            connect_timeout=connect_timeout,
            read_timeout=read_timeout,
        )

    def _build_client(self, endpoint: str | None, **kwargs: Any) -> Any:
        boto3 = require_optional("boto3", extra="s3")
        botocore_config = require_optional("botocore.config", extra="s3")
        cfg = botocore_config.Config(
            region_name=self.region,
            signature_version="s3v4",
            connect_timeout=self.connect_timeout,
            read_timeout=self.read_timeout,
            s3={"addressing_style": "path" if self.use_path_style else "virtual"},
        )
        client_kw: dict[str, Any] = {
            "aws_access_key_id": self.access_key_id,
            "aws_secret_access_key": self.secret_access_key,
            "region_name": self.region,
            "config": cfg,
        }
        if endpoint is not None:
            client_kw["endpoint_url"] = endpoint
        client_kw.update(kwargs)
        return boto3.client("s3", **client_kw)

    def client(self, *, public: bool = False, **kwargs: Any) -> Any:
        """Return cached internal/public ``boto3`` S3 client, or build uncached on overrides."""
        boto3 = require_optional("boto3", extra="s3")
        use_internal = (
            not public
            or not self.public_endpoint_url
            or self.public_endpoint_url == self.endpoint_url
        )
        target_endpoint = self.endpoint_url if use_internal else str(self.public_endpoint_url)
        if kwargs:
            return self._build_client(target_endpoint, **kwargs)
        factory = boto3.client
        c_attr = "internal_client" if use_internal else "public_client"
        f_attr = "internal_factory" if use_internal else "public_factory"
        stale_client: Any | None = None
        with self._box.lock:
            cached = getattr(self._box, c_attr)
            cached_factory = getattr(self._box, f_attr)
            if cached is not None and cached_factory == factory:
                return cached
            stale_client = cached
            fresh = self._build_client(target_endpoint)
            setattr(self._box, c_attr, fresh)
            setattr(self._box, f_attr, factory)
        if stale_client is not None:
            _close_sync_client(stale_client)
        return fresh

    def close(self) -> None:
        self._box.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> bool:
        self.close()
        return False

    def _resolve_bucket(self, bucket: str | None) -> str:
        target = (self.bucket if bucket is None else bucket).strip()
        if not target:
            raise ValueError("bucket must not be empty")
        return target

    @staticmethod
    def _require_key(key: str) -> str:
        if not key or not key.strip():
            raise ValueError("key must not be empty or blank")
        return key

    def _s3_error_types(self) -> tuple[type[BaseException], ...]:
        botocore_exc = require_optional("botocore.exceptions", extra="s3")
        return (
            botocore_exc.BotoCoreError,
            botocore_exc.ClientError,
            TimeoutError,
            ConnectionError,
        )

    def _translate_s3_error(
        self, exc: BaseException, *, key: str, allow_not_found: bool
    ) -> NoReturn:
        secrets_to_hide = (self.access_key_id, self.secret_access_key)
        if allow_not_found and _is_s3_key_not_found(exc):
            code = redact_value(_s3_error_code(exc) or "NotFound", extra_secrets=secrets_to_hide)
            safe_bucket = redact_value(self.bucket, extra_secrets=secrets_to_hide)
            safe_key = redact_value(key, extra_secrets=secrets_to_hide)
            raise S3NotFoundError(
                f"S3 object not found (bucket={safe_bucket}, key={safe_key}, code={code})"
            ) from None
        detail = redact_value(exc, extra_secrets=secrets_to_hide)
        raise S3UnavailableError(f"S3 unavailable: {detail}") from None

    def put_bytes(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> None:
        """Store ``data`` under ``key`` in the configured bucket."""
        cleaned_key = self._require_key(key)
        client = self.client()
        error_types = self._s3_error_types()
        tracer = trace.get_tracer("infra2_sdk.storage")
        with tracer.start_as_current_span("s3.put_bytes"):
            try:
                client.put_object(
                    Bucket=self.bucket,
                    Key=cleaned_key,
                    Body=data,
                    ContentType=content_type,
                )
            except error_types as exc:
                self._translate_s3_error(exc, key=cleaned_key, allow_not_found=False)

    def get_bytes(self, key: str) -> bytes:
        """Read and return object bytes stored under ``key`` in the configured bucket."""
        cleaned_key = self._require_key(key)
        client = self.client()
        error_types = self._s3_error_types()
        tracer = trace.get_tracer("infra2_sdk.storage")
        with tracer.start_as_current_span("s3.get_bytes"):
            try:
                resp = client.get_object(Bucket=self.bucket, Key=cleaned_key)
                body = resp["Body"]
                try:
                    return bytes(body.read())
                finally:
                    close_fn = getattr(body, "close", None)
                    if callable(close_fn):
                        with contextlib.suppress(Exception):
                            close_fn()
            except error_types as exc:
                self._translate_s3_error(exc, key=cleaned_key, allow_not_found=True)

    async def aput_bytes(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> None:
        """Store ``data`` under ``key`` asynchronously via a worker thread."""
        await asyncio.to_thread(self.put_bytes, key, data, content_type=content_type)

    async def aget_bytes(self, key: str) -> bytes:
        """Read object bytes stored under ``key`` asynchronously via a worker thread."""
        return await asyncio.to_thread(self.get_bytes, key)

    def ensure_bucket(self, bucket: str | None = None) -> None:
        """Create the configured (or given) bucket idempotently."""
        target = self._resolve_bucket(bucket)
        client = self.client()
        tracer = trace.get_tracer("infra2_sdk.storage")
        with tracer.start_as_current_span("s3.ensure_bucket"):
            try:
                client.head_bucket(Bucket=target)
                return
            except Exception as exc:
                if not _is_s3_bucket_missing(exc):
                    raise
            kwargs: dict[str, Any] = {"Bucket": target}
            if self.region and self.region != "us-east-1":
                kwargs["CreateBucketConfiguration"] = {"LocationConstraint": self.region}
            try:
                client.create_bucket(**kwargs)
            except Exception as exc:
                resp = getattr(exc, "response", None)
                code = (
                    str(resp.get("Error", {}).get("Code", "")) if isinstance(resp, Mapping) else ""
                )
                if code not in {"BucketAlreadyOwnedByYou", "BucketAlreadyExists"}:
                    raise

    def presign_get(
        self,
        key: str,
        *,
        bucket: str | None = None,
        expires_in: int = 3600,
        public: bool = True,
        response_content_disposition: str | None = None,
        response_content_type: str | None = None,
    ) -> str:
        """Generate a presigned GET URL using the cached public endpoint client when configured."""
        cleaned_key = self._require_key(key)
        if (
            isinstance(expires_in, bool)
            or not isinstance(expires_in, int)
            or not (1 <= expires_in <= 604800)
        ):
            raise ValueError("expires_in must be an integer between 1 and 604800")
        target_bucket = self._resolve_bucket(bucket)

        params: dict[str, Any] = {"Bucket": target_bucket, "Key": cleaned_key}
        if response_content_disposition is not None:
            params["ResponseContentDisposition"] = response_content_disposition
        if response_content_type is not None:
            params["ResponseContentType"] = response_content_type

        tracer = trace.get_tracer("infra2_sdk.storage")
        with tracer.start_as_current_span("s3.presign_get"):
            return str(
                self.client(public=public).generate_presigned_url(
                    "get_object",
                    Params=params,
                    ExpiresIn=expires_in,
                )
            )

    def probe(
        self,
        *,
        write: bool = False,
        key_prefix: str = "sdk/probe/",
        name: str = "s3",
    ) -> ProbeResult:
        """Verify S3 bucket reachability and optional put/get/delete round-trip."""
        require_optional("boto3", extra="s3")
        client = self.client()

        def _check() -> str:
            client.head_bucket(Bucket=self.bucket)
            if write:
                key = self._require_key(f"{key_prefix}{secrets.token_hex(8)}.txt")
                payload = secrets.token_hex(8).encode("utf-8")
                client.put_object(
                    Bucket=self.bucket,
                    Key=key,
                    Body=payload,
                    ContentType="text/plain",
                )
                try:
                    resp = client.get_object(Bucket=self.bucket, Key=key)
                    body = resp["Body"]
                    try:
                        got = bytes(body.read())
                    finally:
                        close_fn = getattr(body, "close", None)
                        if callable(close_fn):
                            with contextlib.suppress(Exception):
                                close_fn()
                finally:
                    with contextlib.suppress(Exception):
                        client.delete_object(Bucket=self.bucket, Key=key)
                if got != payload:
                    raise RuntimeError("S3 round-trip content mismatch")
            return "ok (write verified)" if write else "ok"

        return _run_probe(
            name,
            "s3.probe",
            {"rpc.system": "aws-api"},
            (self.access_key_id, self.secret_access_key),
            _check,
        )


def __dir__() -> list[str]:
    return sorted(__all__)


__all__ = (
    "Postgres",
    "Redis",
    "S3",
    "S3NotFoundError",
    "S3UnavailableError",
    "unavailable_store",
)

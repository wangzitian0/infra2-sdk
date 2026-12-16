#!/usr/bin/env python3
"""Canary Todo Service proving all eight `infra2_sdk` modules end-to-end."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import hashlib
import html
import json
import logging
import math
import os
import secrets
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from opentelemetry import metrics as otel_metrics
from opentelemetry import trace as otel_trace
from pydantic import BaseModel, Field, StrictBool, StrictStr

from infra2_sdk import __version__ as _SDK_VERSION
from infra2_sdk.analytics import flush_analytics, track_event
from infra2_sdk.config import (
    EnvironmentManifest,
    EnvironmentTier,
    assert_env,
    resolve_tier,
)
from infra2_sdk.http import RateLimitWindow, create_async_http_client
from infra2_sdk.llm import DecodingSpec, LlmSettings, create_llm_agent, stream_text
from infra2_sdk.service import ProbeResult, init_service, serve, sse_response
from infra2_sdk.storage import S3, Postgres, Redis
from infra2_sdk.telemetry import (
    bind_log_context,
    current_request_id,
    redact,
)

try:
    from canary_schema import CANARY_CAPABILITY_ENUM_NAME
    from canary_settings import CanarySettings
    from ui import HTML_TEMPLATE, render_browser_otel_script, render_openpanel_script
except ImportError:
    _todo_dir = str(Path(__file__).resolve().parent)
    if _todo_dir not in sys.path:
        sys.path.insert(0, _todo_dir)
    from canary_schema import CANARY_CAPABILITY_ENUM_NAME
    from canary_settings import CanarySettings
    from ui import HTML_TEMPLATE, render_browser_otel_script, render_openpanel_script

_BOOT_CFG = CanarySettings.from_environ(os.environ)
LOGGER = logging.getLogger(_BOOT_CFG.canary_service_name)
SERVICE_TRACER_NAME = _BOOT_CFG.canary_service_name

CHECK_DEADLINE_SECONDS = 8.0
READINESS_TIMEOUT_SECONDS = CHECK_DEADLINE_SECONDS + 2.0
NEGATIVE_STATUS_CACHE_TTL_SECONDS = 3.0
PASS, FAIL, UNCONFIGURED = "pass", "fail", "unconfigured"
GATING_CHECKS = ("postgres", "redis", "s3")
INFORMATIONAL_CHECKS = ("signoz", "openpanel", "authentik")
TODO_SUMMARY_CALL_SITE = "todo.summary"
TODO_SUMMARY_DECODING = DecodingSpec(
    decoding_version="todo.summary.v1",
    thinking=False,
    temperature=0.0,
    max_tokens=512,
    timeout=20.0,
)
SUMMARY_RATE_LIMIT = RateLimitWindow(max_requests=30, window_seconds=60.0)

_STATUS_LOCK = threading.Lock()
_STATUS_CACHE: tuple[float, dict[str, Any]] | None = None
_METER_LOCK = threading.Lock()
_METER_INSTRUMENTS: tuple[Any, Any, Any] | None = None
_STORAGE_LOCK = threading.Lock()
_STORAGE_CACHE: dict[str, tuple[type[Any], str, Any]] = {}
SERVER_START_TIME = time.time()


class _LlmNotConfigured(RuntimeError):
    """Raised when ``LLM_API_KEY`` is set and another LLM variable is missing or wrong."""


class _TodoStoreUnavailable(RuntimeError):
    """Raised when persistent PostgreSQL storage for todos is not configured."""


def _settings() -> CanarySettings:
    return CanarySettings.from_environ(os.environ)


def _elapsed_ms(start: float) -> float:
    return round((time.perf_counter() - start) * 1000, 1)


def _outcome(status: str, detail: str, *, latency_ms: float) -> dict[str, Any]:
    return {"status": status, "latency_ms": round(latency_ms, 1), "detail": detail}


def _to_outcome(res: ProbeResult) -> dict[str, Any]:
    return _outcome(PASS if res.ok else FAIL, res.detail, latency_ms=res.duration_ms)


def _unconfigured(start: float, detail: str) -> dict[str, Any]:
    return _outcome(UNCONFIGURED, detail, latency_ms=_elapsed_ms(start))


_MISSING_TABLE = "the todos table is missing: run `alembic -c alembic.ini upgrade head`"


def _close_adapter(adapter: Any) -> None:
    if adapter is None:
        return
    close_fn = getattr(adapter, "close", None)
    if callable(close_fn):
        with contextlib.suppress(Exception):
            close_fn()


def _get_cached_adapter(
    slot: str,
    adapter_cls: type[Any],
    raw_url: str,
    **kwargs: Any,
) -> Any:
    """Return a thread-safe module-level adapter singleton keyed by class and URL."""
    cleaned = raw_url.strip()
    stale: Any | None = None
    with _STORAGE_LOCK:
        entry = _STORAGE_CACHE.get(slot)
        if entry is not None:
            cached_cls, cached_url, cached_obj = entry
            if cached_cls is adapter_cls and cached_url == cleaned:
                return cached_obj
            stale = _STORAGE_CACHE.pop(slot)[2]
        try:
            created = adapter_cls(url=cleaned, **kwargs)
        except Exception:
            if stale is not None:
                _close_adapter(stale)
            raise
        _STORAGE_CACHE[slot] = (adapter_cls, cleaned, created)
    if stale is not None:
        _close_adapter(stale)
    return created


def _get_postgres(raw_url: str) -> Any:
    return _get_cached_adapter(
        "postgres",
        Postgres,
        raw_url,
        connect_timeout=5.0,
        statement_timeout=5.0,
    )


def _get_redis(raw_url: str) -> Any:
    return _get_cached_adapter(
        "redis",
        Redis,
        raw_url,
        connect_timeout=2.0,
        socket_timeout=2.0,
    )


def _close_storage_clients() -> None:
    """Close cached PostgreSQL and Redis singletons and all active Postgres pools."""
    with _STORAGE_LOCK:
        adapters = [entry[2] for entry in _STORAGE_CACHE.values()]
        _STORAGE_CACHE.clear()
    for adapter in adapters:
        _close_adapter(adapter)
    close_pools = getattr(Postgres, "close_pools", None)
    if callable(close_pools):
        with contextlib.suppress(Exception):
            close_pools()


def _with_todo_conn(fn: Callable[[Any], Any]) -> Any:
    raw = CanarySettings.read(os.environ, "database_url").strip()
    if not raw:
        raise _TodoStoreUnavailable("Missing PostgreSQL todo storage configuration")
    try:
        pg = _get_postgres(raw)
    except ValueError as exc:
        raise _TodoStoreUnavailable(redact(exc, extra_secrets=(raw,))) from None
    with pg.connection() as conn:
        exists_row = conn.execute("SELECT to_regclass('public.todos')").fetchone()
        if not exists_row or not exists_row[0]:
            # The app makes no table: a request has no right to, and two would race.
            raise _TodoStoreUnavailable(_MISSING_TABLE)
        return fn(conn)


def _row_to_todo(row: tuple[Any, ...]) -> dict[str, Any]:
    val = row[4]
    if isinstance(val, datetime):
        dt = val if val.tzinfo is not None else val.replace(tzinfo=UTC)
        ts = dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) if val is None else str(val)
    return {
        "id": int(row[0]),
        "title": str(row[1]),
        "completed": bool(row[2]),
        "capability": str(row[3] or "general"),
        "created_at": ts,
    }


def _list_todos_db(limit: int | None = None) -> list[dict[str, Any]]:
    def _query(conn: Any) -> list[dict[str, Any]]:
        if limit is None:
            rows = conn.execute(
                "SELECT id, title, completed, capability, created_at FROM todos ORDER BY id ASC"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, title, completed, capability, created_at FROM todos ORDER BY id DESC LIMIT %s",
                (limit,),
            ).fetchall()
        return [_row_to_todo(r) for r in rows]

    return _with_todo_conn(_query)


class TodoErrorResponse(BaseModel):
    error: str
    detail: str | None = None


class TodoItem(BaseModel):
    id: int
    title: str
    completed: bool
    capability: str = "general"
    created_at: str


class TodoCreateRequest(BaseModel):
    title: StrictStr | None = None
    completed: StrictBool = False
    capability: StrictStr = "general"


class TodoPatchRequest(BaseModel):
    title: StrictStr | None = None
    completed: StrictBool | None = None
    capability: StrictStr | None = None


class TodoDeleteResponse(BaseModel):
    ok: bool
    deleted_id: int
    item: TodoItem


class CanaryHealthSummary(BaseModel):
    ok: bool
    checked_at: str | None = None


class TodoHealthResponse(BaseModel):
    ok: bool
    request_id: str | None = None
    status: str
    service: str
    domain: str
    environment: str = "unknown"
    configuration_sha256: str = "unknown"
    sdk_version: str = "unknown"
    version: str
    git_sha: str
    image_digest: str | None = None
    canary: CanaryHealthSummary
    uptime_seconds: float


class CanaryCheckOutcome(BaseModel):
    status: str
    latency_ms: float | None = None
    detail: str


class CanaryStatusResponse(BaseModel):
    ok: bool
    unconfigured: list[str]
    failed: list[str]
    service: str
    domain: str
    timestamp: str
    gating: list[str]
    informational: list[str]
    checks: dict[str, CanaryCheckOutcome]
    age_seconds: float | None = None
    capabilities: dict[str, Any] = Field(default_factory=dict)


class AuthMeResponse(BaseModel):
    authenticated: bool
    username: str | None = None
    name: str | None = None
    email: str | None = None
    groups: list[str]


class TodoSummaryOutput(BaseModel):
    headline: str
    open_count: int
    completed_count: int
    focus: str


class TodoSummaryRequest(BaseModel):
    limit: int = Field(default=20, ge=1, le=50)
    stream: StrictBool = False


class TodoSummaryResponse(BaseModel):
    status: str
    summary: TodoSummaryOutput | None = None
    todo_count: int = 0
    model: str | None = None
    decoding_version: str
    prompt_sha256: str | None = None
    request_sha256: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    detail: str = ""


def _check_postgres(raw_url: str) -> dict[str, Any]:
    started = time.perf_counter()
    cleaned = raw_url.strip()
    if not cleaned:
        return _unconfigured(started, "DATABASE_URL is not configured")
    try:
        pg = _get_postgres(cleaned)
        res = pg.probe(write=True, pooled=True)
        if not res.ok:
            return _to_outcome(res)
        with pg.connection() as conn:
            exists_row = conn.execute("SELECT to_regclass('public.todos')").fetchone()
            if not exists_row or not exists_row[0]:
                return _outcome(FAIL, _MISSING_TABLE, latency_ms=_elapsed_ms(started))
            cap = conn.execute(f"SELECT 'postgres'::{CANARY_CAPABILITY_ENUM_NAME}::text").fetchone()
            cnt = conn.execute("SELECT count(*) FROM todos").fetchone()
            if not cap or cap[0] != "postgres" or cnt is None:
                return _outcome(
                    FAIL,
                    "todos schema verification returned unexpected row",
                    latency_ms=_elapsed_ms(started),
                )
    except Exception as exc:  # noqa: BLE001
        return _outcome(
            FAIL, redact(exc, extra_secrets=(cleaned,)), latency_ms=_elapsed_ms(started)
        )
    return _outcome(PASS, "ok (write + schema verified)", latency_ms=_elapsed_ms(started))


def _check_redis(raw_url: str) -> dict[str, Any]:
    started = time.perf_counter()
    cleaned = raw_url.strip()
    if not cleaned:
        return _unconfigured(started, "REDIS_URL is not configured")
    try:
        rds = _get_redis(cleaned)
    except ValueError as exc:
        return _outcome(
            FAIL, redact(exc, extra_secrets=(cleaned,)), latency_ms=_elapsed_ms(started)
        )
    if not urllib.parse.urlsplit(rds.url).password:
        return _unconfigured(
            started, "REDIS_URL has no password; the canary cannot prove an authenticated write"
        )
    return _to_outcome(rds.probe(write=True, key_prefix=_settings().redis_key_prefix, pooled=True))


def _check_s3(cfg: CanarySettings) -> dict[str, Any]:
    started = time.perf_counter()
    missing = [
        name
        for name, val in (
            ("S3_ENDPOINT", cfg.s3_endpoint),
            ("S3_BUCKET", cfg.s3_bucket),
            ("S3_ACCESS_KEY", cfg.s3_access_key),
            ("S3_SECRET_KEY", cfg.s3_secret_key),
        )
        if not val
    ]
    if missing:
        return _unconfigured(started, f"{', '.join(missing)} not configured")
    try:
        with S3.from_env(os.environ, connect_timeout=3.0, read_timeout=3.0) as s3:
            res = s3.probe(write=True, key_prefix=cfg.s3_key_prefix)
            if not res.ok:
                return _to_outcome(res)
            probe_key = f"{cfg.s3_key_prefix}presign-check-{secrets.token_hex(6)}.txt"
            payload = secrets.token_hex(8).encode("utf-8")
            client = s3.client()
            client.put_object(
                Bucket=s3.bucket,
                Key=probe_key,
                Body=payload,
                ContentType="text/plain",
            )
            try:
                for public_flag in (False, True) if cfg.s3_public_endpoint else (False,):
                    signed_url = s3.presign_get(
                        probe_key,
                        expires_in=60,
                        public=public_flag,
                    )
                    redacted = redact(signed_url)
                    sig_vals = urllib.parse.parse_qs(urllib.parse.urlsplit(signed_url).query).get(
                        "X-Amz-Signature", []
                    )
                    if not signed_url.startswith(("http://", "https://")) or any(
                        s and s in redacted for s in sig_vals
                    ):
                        return _outcome(
                            FAIL,
                            "S3 presign or URL redaction invariant failed",
                            latency_ms=_elapsed_ms(started),
                        )
                    if not public_flag:
                        with urllib.request.urlopen(signed_url, timeout=3.0) as resp:
                            if resp.status != 200 or resp.read() != payload:
                                return _outcome(
                                    FAIL,
                                    f"S3 presign HTTP GET mismatch ({resp.status})",
                                    latency_ms=_elapsed_ms(started),
                                )
            finally:
                with contextlib.suppress(Exception):
                    client.delete_object(Bucket=s3.bucket, Key=probe_key)
            return _outcome(
                PASS, "ok (round-trip + presign GET verified)", latency_ms=_elapsed_ms(started)
            )
    except Exception as exc:  # noqa: BLE001
        return _outcome(FAIL, redact(exc), latency_ms=_elapsed_ms(started))


async def _check_http(label: str, url: str, *, client: Any | None = None) -> dict[str, Any]:
    started = time.perf_counter()
    if not url:
        return _unconfigured(started, f"{label} is not configured")

    async def _get(http_client: Any) -> dict[str, Any]:
        try:
            resp = await http_client.get(url)
        except Exception as exc:  # noqa: BLE001
            return _outcome(FAIL, redact(exc), latency_ms=_elapsed_ms(started))
        ok = 200 <= resp.status_code < 400
        return _outcome(
            PASS if ok else FAIL, f"HTTP {resp.status_code}", latency_ms=_elapsed_ms(started)
        )

    if client is not None:
        return await _get(client)
    async with create_async_http_client(
        timeout=3.0, max_attempts=2, backoff_base=0.05
    ) as local_client:
        return await _get(local_client)


def _record_probe_telemetry(
    name: str,
    result: dict[str, Any],
    *,
    wall_ms: float | None = None,
    cpu_ms: float | None = None,
) -> None:
    global _METER_INSTRUMENTS
    meter = otel_metrics.get_meter(SERVICE_TRACER_NAME)
    with _METER_LOCK:
        if _METER_INSTRUMENTS is None or _METER_INSTRUMENTS[0] is not meter:
            _METER_INSTRUMENTS = (
                meter,
                meter.create_histogram("canary.probe.duration_ms", unit="ms"),
                meter.create_counter("canary.probe.outcomes", unit="1"),
            )
        hist, counter = _METER_INSTRUMENTS[1], _METER_INSTRUMENTS[2]
    attrs = {"canary.check": name, "canary.status": str(result.get("status", "unknown"))}
    hist.record(float(result.get("latency_ms") or 0.0), attrs)
    counter.add(1, attrs)
    if result["status"] != PASS:
        timing = (
            f" (wall_ms={wall_ms:.2f} cpu_ms={cpu_ms:.2f})"
            if wall_ms is not None and cpu_ms is not None
            else ""
        )
        LOGGER.warning(
            "canary check %s is %s: %s%s", name, result["status"], result["detail"], timing
        )


class _TimedCoroutine:
    """Measure only the event-loop thread CPU time spent inside one coroutine (#374)."""

    def __init__(self, coro: Any) -> None:
        self._coro = coro
        self.cpu_seconds = 0.0

    def __await__(self) -> Iterator[Any]:
        method: Callable[[Any], Any] = self._coro.send
        arg: Any = None
        while True:
            t0 = time.thread_time()
            try:
                yielded = method(arg)
            except StopIteration as stop:
                self.cpu_seconds += time.thread_time() - t0
                return stop.value
            except BaseException:
                self.cpu_seconds += time.thread_time() - t0
                raise
            self.cpu_seconds += time.thread_time() - t0
            try:
                arg = yield yielded
                method = self._coro.send
            except GeneratorExit:
                t1 = time.thread_time()
                try:
                    self._coro.close()
                finally:
                    self.cpu_seconds += time.thread_time() - t1
                raise
            except BaseException as exc:
                arg = exc
                method = self._coro.throw


class _SyncProbeHandle:
    """Track a daemon probe thread's future and live/final thread CPU time (#374)."""

    def __init__(self, future: asyncio.Future[dict[str, Any]]) -> None:
        self.future = future
        self._lock = threading.Lock()
        self._finished = False
        self._thread_id: int | None = None
        self._cpu_start: float | None = None
        self._cpu_ms: float = 0.0

    def start(self, cpu_start: float) -> None:
        with self._lock:
            self._thread_id = threading.get_ident()
            self._cpu_start = cpu_start

    def finish(self, cpu_end: float) -> None:
        with self._lock:
            self._finished = True
            if self._cpu_start is not None:
                self._cpu_ms = round(max(0.0, (cpu_end - self._cpu_start) * 1000.0), 2)

    def cpu_ms(self) -> float:
        with self._lock:
            if self._finished or self._cpu_start is None or self._thread_id is None:
                return self._cpu_ms
            if hasattr(time, "pthread_getcpuclockid"):
                with contextlib.suppress(OSError):
                    now = time.clock_gettime(time.pthread_getcpuclockid(self._thread_id))
                    return round(max(0.0, (now - self._cpu_start) * 1000.0), 2)
            return self._cpu_ms


_IN_FLIGHT_SYNC_LOCK = threading.Lock()
_IN_FLIGHT_SYNC_PROBES: set[str] = set()


def _run_sync_in_daemon_thread(
    name: str,
    fn: Callable[[], dict[str, Any]],
) -> _SyncProbeHandle:
    """Run a blocking probe in its own daemon thread (#374).

    `asyncio.to_thread` uses the default executor, and `asyncio.run()` joins that executor when
    it returns: a hung driver call then holds the run past `CHECK_DEADLINE_SECONDS`. A daemon
    thread is not joined, so the deadline of `asyncio.wait_for` holds, and at most one thread per
    probe name runs at a time.
    """
    loop = asyncio.get_running_loop()
    future: asyncio.Future[dict[str, Any]] = loop.create_future()
    handle = _SyncProbeHandle(future)
    with _IN_FLIGHT_SYNC_LOCK:
        if name in _IN_FLIGHT_SYNC_PROBES:
            future.set_result(
                _outcome(FAIL, "previous probe thread is still blocked", latency_ms=0.0)
            )
            return handle
        _IN_FLIGHT_SYNC_PROBES.add(name)

    def _settle(result: dict[str, Any] | None, exc: BaseException | None) -> None:
        if future.done():
            return
        if exc is not None:
            future.set_exception(exc)
        else:
            future.set_result(result)  # type: ignore[arg-type]

    def _target() -> None:
        result: dict[str, Any] | None = None
        error: BaseException | None = None
        handle.start(time.thread_time())
        try:
            result = fn()
        except BaseException as exc:  # noqa: BLE001
            error = exc
        finally:
            handle.finish(time.thread_time())
            with _IN_FLIGHT_SYNC_LOCK:
                _IN_FLIGHT_SYNC_PROBES.discard(name)
        # The loop is closed when the probe answers after the deadline: drop the answer.
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(_settle, result, error)

    ctx = contextvars.copy_context()
    threading.Thread(
        target=ctx.run, args=(_target,), name=f"canary-probe-{name}", daemon=True
    ).start()
    return handle


async def _sample_loop_lag(stop: asyncio.Event, interval: float = 0.05) -> float:
    max_lag_ms = 0.0
    while not stop.is_set():
        tick = time.perf_counter()
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
            break
        except TimeoutError:
            lag_ms = max(0.0, (time.perf_counter() - tick - interval) * 1000.0)
            if lag_ms > max_lag_ms:
                max_lag_ms = lag_ms
    return round(max_lag_ms, 2)


def run_all_checks() -> dict[str, Any]:
    """Execute all gating and informational dependency probes concurrently with bounded timeouts."""
    cfg = _settings()
    tracer = otel_trace.get_tracer(SERVICE_TRACER_NAME)

    async def _run_one(
        name: str, fn: Callable[[], Any], *, is_async: bool = False
    ) -> tuple[str, dict[str, Any]]:
        started = time.perf_counter()
        cpu_ms = 0.0
        with tracer.start_as_current_span(
            f"canary.check.{name}", attributes={"canary.check": name}
        ) as span:
            try:
                if is_async:
                    awaitable = fn()
                    if hasattr(awaitable, "send") and hasattr(awaitable, "throw"):
                        timed = _TimedCoroutine(awaitable)
                        try:
                            res = await asyncio.wait_for(timed, timeout=CHECK_DEADLINE_SECONDS)
                        finally:
                            cpu_ms = round(timed.cpu_seconds * 1000.0, 2)
                    else:
                        cpu_start = time.thread_time()
                        try:
                            res = await asyncio.wait_for(awaitable, timeout=CHECK_DEADLINE_SECONDS)
                        finally:
                            cpu_ms = round((time.thread_time() - cpu_start) * 1000.0, 2)
                else:
                    handle = _run_sync_in_daemon_thread(name, fn)
                    try:
                        res = await asyncio.wait_for(handle.future, timeout=CHECK_DEADLINE_SECONDS)
                    finally:
                        cpu_ms = handle.cpu_ms()
            except TimeoutError:
                res = _outcome(
                    FAIL,
                    f"probe timed out after {CHECK_DEADLINE_SECONDS:g}s",
                    latency_ms=CHECK_DEADLINE_SECONDS * 1000,
                )
            except Exception as exc:  # noqa: BLE001
                res = _outcome(FAIL, redact(exc), latency_ms=_elapsed_ms(started))
            wall_ms = _elapsed_ms(started)
            span.set_attribute("canary.status", res["status"])
            span.set_attribute("canary.latency_ms", res["latency_ms"])
            span.set_attribute("canary.wall_ms", wall_ms)
            span.set_attribute("canary.cpu_ms", cpu_ms)
            _record_probe_telemetry(name, res, wall_ms=wall_ms, cpu_ms=cpu_ms)
            return name, res

    async def _gather_all() -> tuple[dict[str, dict[str, Any]], float, float]:
        stop = asyncio.Event()
        loop_cpu0 = time.thread_time()
        lag_task = asyncio.create_task(_sample_loop_lag(stop))
        try:
            async with create_async_http_client(
                timeout=3.0, max_attempts=2, backoff_base=0.05
            ) as http_client:
                specs: tuple[tuple[str, Callable[[], Any], bool], ...] = (
                    (
                        "postgres",
                        lambda: _check_postgres(CanarySettings.read(os.environ, "database_url")),
                        False,
                    ),
                    ("redis", lambda: _check_redis(cfg.redis_url), False),
                    ("s3", lambda: _check_s3(cfg), False),
                    (
                        "signoz",
                        lambda: _check_http(
                            "SIGNOZ_OTEL_COLLECTOR",
                            cfg.signoz_otel_collector,
                            client=http_client,
                        ),
                        True,
                    ),
                    (
                        "openpanel",
                        lambda: _check_http(
                            "OPENPANEL_API_URL",
                            cfg.openpanel_health_url or cfg.openpanel_api_url,
                            client=http_client,
                        ),
                        True,
                    ),
                    (
                        "authentik",
                        lambda: _check_http(
                            "AUTHENTIK_ENDPOINT",
                            cfg.authentik_endpoint,
                            client=http_client,
                        ),
                        True,
                    ),
                )
                pairs = await asyncio.gather(*(_run_one(n, fn, is_async=a) for n, fn, a in specs))
        finally:
            stop.set()
            max_loop_lag_ms = await lag_task
        loop_cpu_ms = round((time.thread_time() - loop_cpu0) * 1000.0, 2)
        return dict(pairs), max_loop_lag_ms, loop_cpu_ms

    with tracer.start_as_current_span("canary.run") as run_span:
        final_checks, max_loop_lag_ms, loop_cpu_ms = asyncio.run(_gather_all())
        unconfigured = [n for n in GATING_CHECKS if final_checks[n]["status"] == UNCONFIGURED]
        failed = [n for n in GATING_CHECKS if final_checks[n]["status"] not in (PASS, UNCONFIGURED)]
        all_pass = not failed and not unconfigured
        run_span.set_attribute("canary.ok", all_pass)
        run_span.set_attribute("canary.max_loop_lag_ms", max_loop_lag_ms)
        run_span.set_attribute("canary.loop_cpu_ms", loop_cpu_ms)
        if all_pass:
            LOGGER.info("canary run ok: %d write paths passed", len(GATING_CHECKS))
        else:
            LOGGER.error(
                "canary run red: failed=%s unconfigured=%s max_loop_lag_ms=%.2f loop_cpu_ms=%.2f",
                ",".join(failed) or "-",
                ",".join(unconfigured) or "-",
                max_loop_lag_ms,
                loop_cpu_ms,
            )

    return {
        "ok": all_pass,
        "unconfigured": unconfigured,
        "failed": failed,
        "service": cfg.infra_service_id,
        "domain": cfg.canary_domain,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "gating": list(GATING_CHECKS),
        "informational": list(INFORMATIONAL_CHECKS),
        "checks": final_checks,
        "capabilities": {
            "openpanel_configured": bool(cfg.openpanel_client_id),
            "openpanel_api_url_set": bool(cfg.openpanel_api_url),
            "openpanel_script_url_set": bool(cfg.openpanel_script_url),
            "browser_otel_configured": bool(cfg.next_public_otel_exporter_otlp_endpoint),
            "browser_deployment_environment": cfg.next_public_deployment_environment or None,
            "browser_git_sha": cfg.next_public_git_sha or None,
            "llm_configured": bool(cfg.llm_api_key),
            "s3_public_endpoint_set": bool(cfg.s3_public_endpoint),
            "schema_enum": CANARY_CAPABILITY_ENUM_NAME,
        },
    }


def cached_canary_status() -> dict[str, Any]:
    """Return cached canary status with single-flight locking."""
    global _STATUS_CACHE
    ttl = _settings().status_cache_ttl_seconds
    with _STATUS_LOCK:
        cached = _STATUS_CACHE
        effective_ttl = (
            ttl
            if cached is not None and cached[1].get("ok") is True
            else min(ttl, NEGATIVE_STATUS_CACHE_TTL_SECONDS)
        )
        if cached is None or time.monotonic() - cached[0] >= effective_ttl:
            cached = (time.monotonic(), run_all_checks())
            _STATUS_CACHE = cached
        doc = dict(cached[1])
        doc["age_seconds"] = round(time.monotonic() - cached[0], 1)
        return doc


def _readiness_probe(dep_name: str) -> ProbeResult:
    started = time.perf_counter()
    entry = (cached_canary_status().get("checks") or {}).get(dep_name) or {}
    return ProbeResult(
        name=dep_name,
        ok=(entry.get("status") == PASS),
        detail=str(entry.get("detail") or entry.get("status") or "absent"),
        duration_ms=max(0.0, float(entry.get("latency_ms") or _elapsed_ms(started))),
    )


def _todo_health_extra(verdict: Mapping[str, Any] | None = None) -> dict[str, Any]:
    doc = dict(verdict) if verdict is not None else dict(_STATUS_CACHE[1]) if _STATUS_CACHE else {}
    canary_ok = doc.get("ok") is True
    cfg = _settings()
    return {
        "ok": canary_ok,
        "request_id": current_request_id(),
        "domain": cfg.canary_domain,
        "environment": cfg.environment or "unknown",
        "configuration_sha256": cfg.configuration_sha256 or "unknown",
        "sdk_version": _SDK_VERSION,
        "canary": {"ok": canary_ok, "checked_at": doc.get("timestamp")},
        "uptime_seconds": round(time.time() - SERVER_START_TIME, 1),
    }


def _db_unavailable_response(exc: Exception) -> JSONResponse | None:
    if not (
        isinstance(exc, (_TodoStoreUnavailable, OSError))
        or type(exc).__module__.startswith("psycopg")
    ):
        return None
    scrubbed = redact(exc, extra_secrets=(CanarySettings.read(os.environ, "database_url"),))
    LOGGER.warning("Todo PostgreSQL storage unavailable: %s", scrubbed)
    return JSONResponse(
        status_code=503, content={"error": "Todo database unavailable", "detail": scrubbed}
    )


def _run_todo_db(fn: Callable[[], Response]) -> Response:
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001
        if (resp := _db_unavailable_response(exc)) is not None:
            return resp
        raise


@asynccontextmanager
async def _canary_lifespan(_app: FastAPI) -> AsyncIterator[None]:
    try:
        yield
    finally:
        await asyncio.to_thread(flush_analytics, 1.0)
        await asyncio.to_thread(_close_storage_clients)


CANARY_ENV_MANIFEST = EnvironmentManifest.from_model(CanarySettings, source="canary/todo")
fastapi_app = FastAPI(
    title="Canary Todo",
    description="Canary Service",
    docs_url="/docs",
    redoc_url=None,
    lifespan=_canary_lifespan,
)


def _local_only_cors() -> bool:
    """Cross-origin requests only for a local run. A deployed slot serves its page and its
    API from one origin, and the platform probes call it server to server."""
    try:
        tier = resolve_tier(_settings().environment)
    except ValueError:
        return False
    return tier in {EnvironmentTier.LOCAL_DEV, EnvironmentTier.LOCAL_TEST}


if _local_only_cors():
    fastapi_app.add_middleware(
        CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"]
    )
init_service(
    fastapi_app,
    name=_BOOT_CFG.canary_service_name,
    checks={dep: (lambda name=dep: _readiness_probe(name)) for dep in GATING_CHECKS},
    manifest=CANARY_ENV_MANIFEST,
    check_timeout_seconds=READINESS_TIMEOUT_SECONDS,
    # The status cache of this application holds the check results.
    cache_seconds=0,
    health_extra=_todo_health_extra,
    include_api_health=False,
)


@fastapi_app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    _request: Request, exc: RequestValidationError
) -> JSONResponse:
    first = exc.errors()[0] if exc.errors() else {}
    return JSONResponse(
        status_code=400, content={"error": first.get("msg", "Invalid request"), "detail": str(exc)}
    )


@fastapi_app.get(
    "/api/health",
    tags=["Observability"],
    response_model=TodoHealthResponse,
    responses={503: {"model": TodoHealthResponse}},
)
@fastapi_app.head("/api/health", include_in_schema=False)
def fastapi_api_health() -> Response:
    try:
        verdict = cached_canary_status()
    except Exception:  # noqa: BLE001
        verdict = {"ok": False}
    extra = _todo_health_extra(verdict)
    canary_ok = bool(extra["ok"])
    rel = getattr(fastapi_app.state, "service_release", {})
    payload: dict[str, Any] = {
        **extra,
        "status": "healthy" if canary_ok else "unhealthy",
        "service": _settings().infra_service_id,
        "version": rel.get("version", "unknown"),
        "git_sha": rel.get("git_sha", "unknown"),
    }
    if digest := rel.get("image_digest"):
        payload["image_digest"] = digest
    return JSONResponse(status_code=200 if canary_ok else 503, content=payload)


@fastapi_app.get(
    "/api/canary/status",
    tags=["Observability"],
    response_model=CanaryStatusResponse,
    responses={503: {"model": CanaryStatusResponse}},
)
@fastapi_app.head("/api/canary/status", include_in_schema=False)
def fastapi_api_canary_status() -> Response:
    result = cached_canary_status()
    return JSONResponse(status_code=200 if result.get("ok") else 503, content=result)


@fastapi_app.get(
    "/api/todos",
    tags=["Todos"],
    response_model=list[TodoItem],
    responses={503: {"model": TodoErrorResponse}},
)
@fastapi_app.head("/api/todos", include_in_schema=False)
def fastapi_get_todos() -> Response:
    return _run_todo_db(lambda: JSONResponse(status_code=200, content=_list_todos_db()))


@fastapi_app.post(
    "/api/todos",
    tags=["Todos"],
    status_code=201,
    response_model=TodoItem,
    responses={400: {"model": TodoErrorResponse}, 503: {"model": TodoErrorResponse}},
)
def fastapi_create_todo(payload: TodoCreateRequest) -> Response:
    title = payload.title.strip() if payload.title is not None else f"Todo #{int(time.time())}"
    if not title:
        return JSONResponse(status_code=400, content={"error": "Field 'title' must not be blank"})

    def _do() -> Response:
        def _insert(conn: Any) -> dict[str, Any]:
            row = conn.execute(
                "INSERT INTO todos (title, completed, capability) VALUES (%s, %s, %s) RETURNING id, title, completed, capability, created_at",
                (title, bool(payload.completed), str(payload.capability)),
            ).fetchone()
            if not row:
                raise _TodoStoreUnavailable("INSERT into todos returned no row")
            return _row_to_todo(row)

        created = _with_todo_conn(_insert)
        track_event(
            "canary_todo_created",
            {"capability": created["capability"], "service": _settings().canary_service_name},
        )
        return JSONResponse(status_code=201, content=created)

    return _run_todo_db(_do)


@fastapi_app.patch(
    "/api/todos/{todo_id}",
    tags=["Todos"],
    response_model=TodoItem,
    responses={
        400: {"model": TodoErrorResponse},
        404: {"model": TodoErrorResponse},
        503: {"model": TodoErrorResponse},
    },
)
def fastapi_update_todo(
    todo_id: int, payload: TodoPatchRequest | None = Body(default=None)
) -> Response:
    patch = payload or TodoPatchRequest()
    title = patch.title.strip() if patch.title is not None else None
    if patch.title is not None and not title:
        return JSONResponse(status_code=400, content={"error": "Field 'title' must not be blank"})

    def _do() -> Response:
        def _update(conn: Any) -> dict[str, Any] | None:
            updates, params = [], []
            for col, val in (
                ("title", title),
                ("completed", patch.completed),
                ("capability", patch.capability),
            ):
                if val is not None:
                    updates.append(f"{col} = %s")
                    params.append(val)
            if not updates:
                updates.append("completed = NOT completed")
            params.append(todo_id)
            row = conn.execute(
                f"UPDATE todos SET {', '.join(updates)} WHERE id = %s RETURNING id, title, completed, capability, created_at",
                tuple(params),
            ).fetchone()
            return _row_to_todo(row) if row else None

        updated = _with_todo_conn(_update)
        return (
            JSONResponse(status_code=200, content=updated)
            if updated
            else JSONResponse(status_code=404, content={"error": "Todo not found"})
        )

    return _run_todo_db(_do)


@fastapi_app.delete(
    "/api/todos/{todo_id}",
    tags=["Todos"],
    response_model=TodoDeleteResponse,
    responses={404: {"model": TodoErrorResponse}, 503: {"model": TodoErrorResponse}},
)
def fastapi_delete_todo(todo_id: int) -> Response:
    def _do() -> Response:
        def _delete(conn: Any) -> dict[str, Any] | None:
            row = conn.execute(
                "DELETE FROM todos WHERE id = %s RETURNING id, title, completed, capability, created_at",
                (todo_id,),
            ).fetchone()
            return _row_to_todo(row) if row else None

        removed = _with_todo_conn(_delete)
        return (
            JSONResponse(
                status_code=200, content={"ok": True, "deleted_id": todo_id, "item": removed}
            )
            if removed
            else JSONResponse(status_code=404, content={"error": "Todo not found"})
        )

    return _run_todo_db(_do)


@functools.lru_cache(maxsize=4)
def _summary_agent(settings: LlmSettings, *, structured: bool, max_attempts: int) -> Any:
    """One agent for each configuration: its requests share connections."""
    output: dict[str, Any] = {"output_type": TodoSummaryOutput} if structured else {}
    return create_llm_agent(
        TODO_SUMMARY_CALL_SITE,
        role="small",
        settings=settings,
        decoding=TODO_SUMMARY_DECODING,
        instructions="Summarize recent infrastructure todo items concisely. Report open_count, completed_count, a brief headline, and the next focus.",
        max_attempts=max_attempts,
        **output,
    )


def _prepare_todo_summary(
    *,
    limit: int,
    todos_loader: Callable[[int], list[dict[str, Any]]] | None = None,
    max_attempts: int = 3,
    usage_limits: Any | None = None,
    structured: bool = True,
) -> tuple[list[dict[str, Any]], str, str, str, Any, Any] | None:
    """The input of one summary run. The last two items are the agent and its usage limit."""
    if not _settings().llm_api_key:
        return None
    from pydantic_ai.exceptions import UserError

    try:
        settings = LlmSettings.from_env(os.environ)
        model_label = settings.role_model("small")
        agent = _summary_agent(settings, structured=structured, max_attempts=max_attempts)
    except (ValueError, UserError) as exc:
        # pydantic_ai raises UserError for a model name that the provider cannot use.
        raise _LlmNotConfigured(redact(exc)) from None

    bounded = max(1, min(int(limit), 50))
    items = (todos_loader or _list_todos_db)(bounded)[:bounded]
    lines = [
        f"- [{'done' if item.get('completed') else 'open'}] ({item.get('capability', 'general')}) {item.get('title', '')}"
        for item in items
    ]
    prompt_text = "Recent todos:\n" + ("\n".join(lines) if lines else "(none)")
    p_sha = hashlib.sha256(prompt_text.encode("utf-8")).hexdigest()
    from pydantic_ai import UsageLimits

    eff_limits = usage_limits or UsageLimits(
        request_limit=1,
        output_tokens_limit=1024,
        total_tokens_limit=4096,
        cost_limit=Decimal("0.05"),
    )
    return items, prompt_text, p_sha, model_label, agent, eff_limits


async def summarize_recent_todos(
    *,
    limit: int = 20,
    stream: bool = False,
    model_override: Any | None = None,
    todos_loader: Callable[[int], list[dict[str, Any]]] | None = None,
    max_attempts: int = 3,
    usage_limits: Any | None = None,
) -> TodoSummaryResponse:
    """Summarize recent persisted todos through `infra2_sdk.llm.create_llm_agent`."""
    prepared = _prepare_todo_summary(
        limit=limit,
        todos_loader=todos_loader,
        max_attempts=max_attempts,
        usage_limits=usage_limits,
        structured=True,
    )
    if prepared is None:
        return TodoSummaryResponse(
            status=UNCONFIGURED,
            decoding_version=TODO_SUMMARY_DECODING.decoding_version,
            detail="Missing LLM_API_KEY",
        )
    items, prompt_text, p_sha, model_label, agent, limits = prepared
    run_kw: dict[str, Any] = {"usage_limits": limits, "model": model_override}
    s_sha = hashlib.sha256(
        json.dumps(
            TodoSummaryOutput.model_json_schema(), sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()
    r_sha = hashlib.sha256(
        json.dumps(
            {
                "model": model_label,
                "prompt": p_sha,
                "schema": s_sha,
                "decoding": TODO_SUMMARY_DECODING.model_dump(exclude_none=True),
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()

    with bind_log_context(
        **{
            "infra.llm.call_site": TODO_SUMMARY_CALL_SITE,
            "infra.llm.decoding_version": TODO_SUMMARY_DECODING.decoding_version,
            "infra.llm.prompt_sha256": p_sha,
        }
    ):
        if stream:
            async with agent.run_stream(prompt_text, **run_kw) as stream_res:
                summary_out, usage = await stream_res.get_output(), stream_res.usage
        else:
            run_res = await agent.run(prompt_text, **run_kw)
            summary_out, usage = run_res.output, run_res.usage
        LOGGER.info("todo summary ok: todos=%d stream=%s model=%s", len(items), stream, model_label)

    return TodoSummaryResponse(
        status=PASS,
        summary=summary_out,
        todo_count=len(items),
        model=model_label,
        decoding_version=TODO_SUMMARY_DECODING.decoding_version,
        prompt_sha256=p_sha,
        request_sha256=r_sha,
        input_tokens=int(getattr(usage, "input_tokens", 0) or 0),
        output_tokens=int(getattr(usage, "output_tokens", 0) or 0),
        detail=f"summarized {len(items)} todo item(s)",
    )


@fastapi_app.post(
    "/api/todos/summary",
    tags=["Todos"],
    response_model=TodoSummaryResponse,
    responses={
        429: {"model": TodoErrorResponse},
        502: {"model": TodoErrorResponse},
        503: {"model": TodoErrorResponse},
    },
)
async def fastapi_summarize_todos(
    payload: TodoSummaryRequest | None = Body(default=None),
) -> Response:
    allowed, retry_after = SUMMARY_RATE_LIMIT.acquire()
    if not allowed:
        return JSONResponse(
            status_code=429,
            headers={"Retry-After": str(max(1, math.ceil(retry_after)))},
            content={
                "error": "Summary rate limit exceeded",
                "detail": "rate_limited",
                "request_id": current_request_id(),
            },
        )
    req = payload or TodoSummaryRequest()
    if req.stream:
        return await _stream_todos_summary_sse(limit=req.limit)
    try:
        res = await summarize_recent_todos(limit=req.limit, stream=req.stream)
    except Exception as exc:  # noqa: BLE001
        return _summary_error_response(exc)
    return JSONResponse(status_code=200, content=res.model_dump(mode="json"))


def _summary_error(exc: BaseException) -> tuple[int, str, str]:
    """Map a failed summary to an HTTP status, an error title and a safe detail.

    429: a usage limit. 503: a later request can pass, or the LLM is not configured.
    502: the provider refused the request, or the application failed.
    """
    from pydantic_ai.capabilities import TRANSIENT_MODEL_ERRORS
    from pydantic_ai.exceptions import ModelAPIError, UsageLimitExceeded

    if isinstance(exc, UsageLimitExceeded):
        return 429, "LLM usage limit exceeded", type(exc).__name__
    if isinstance(exc, _LlmNotConfigured):
        return 503, "LLM is not configured", str(exc)
    status = 503 if isinstance(exc, TRANSIENT_MODEL_ERRORS) else 502
    # Only the SDK removes the provider text, and only from a `ModelAPIError`.
    detail = str(exc) if isinstance(exc, ModelAPIError) else type(exc).__name__
    return status, "LLM summary failed", detail


def _summary_error_response(exc: Exception) -> Response:
    if (db_resp := _db_unavailable_response(exc)) is not None:
        return db_resp
    status, error, detail = _summary_error(exc)
    LOGGER.warning("todo summary failed: %s", detail)
    retry_after = getattr(exc, "retry_after", None)
    headers = None if retry_after is None else {"Retry-After": str(math.ceil(retry_after))}
    return JSONResponse(
        status_code=status, content={"error": error, "detail": detail}, headers=headers
    )


async def _stream_todos_summary_sse(
    *,
    limit: int = 20,
    todos_loader: Callable[[int], list[dict[str, Any]]] | None = None,
) -> Response:
    try:
        prepared = _prepare_todo_summary(limit=limit, todos_loader=todos_loader, structured=False)
    except Exception as exc:  # noqa: BLE001
        return _summary_error_response(exc)
    if prepared is None:
        return JSONResponse(
            status_code=503,
            content={"error": "LLM stream unavailable", "detail": "Missing LLM_API_KEY"},
        )
    items, prompt_text, p_sha, model_label, agent, limits = prepared
    usage_out: dict[str, int] = {}
    return await sse_response(
        stream_text(agent, prompt_text, usage_limits=limits, usage_out=usage_out),
        meta={
            "model": model_label,
            "todo_count": len(items),
            "decoding_version": TODO_SUMMARY_DECODING.decoding_version,
            "prompt_sha256": p_sha,
        },
        done=usage_out,
        on_error=_summary_error,
    )


@fastapi_app.get("/api/attachments/presign", tags=["Storage"])
def fastapi_presign_attachment(key: str) -> Response:
    """Issue a short-lived S3 presigned download URL for a safe relative object key."""
    import re

    clean = key.strip()
    if (
        not clean
        or clean.startswith("/")
        or ".." in clean.split("/")
        or not re.fullmatch(r"[A-Za-z0-9._/-]+", clean)
    ):
        return JSONResponse(
            status_code=400,
            content={"error": "Invalid attachment key", "detail": "invalid_key"},
        )
    cfg = _settings()
    if not (cfg.s3_endpoint and cfg.s3_bucket and cfg.s3_access_key and cfg.s3_secret_key):
        return JSONResponse(
            status_code=503,
            content={"error": "S3 is not configured", "detail": "s3_unconfigured"},
        )
    full_key = f"{cfg.s3_key_prefix}{clean}"
    with S3.from_env(os.environ, connect_timeout=3.0, read_timeout=3.0) as s3:
        url = s3.presign_get(full_key, expires_in=300, public=bool(cfg.s3_public_endpoint))
    return JSONResponse(
        status_code=200,
        content={"key": full_key, "url": url, "expires_in": 300},
    )


@fastapi_app.get("/api/auth/me", tags=["Auth"], response_model=AuthMeResponse)
@fastapi_app.head("/api/auth/me", include_in_schema=False)
def fastapi_auth_me(request: Request) -> Response:
    username = request.headers.get("X-authentik-username", "")
    groups = [
        g.strip() for g in request.headers.get("X-authentik-groups", "").split(",") if g.strip()
    ]
    return JSONResponse(
        status_code=200,
        content={
            "authenticated": bool(username),
            "username": username or None,
            "name": request.headers.get("X-authentik-name") or None,
            "email": request.headers.get("X-authentik-email") or None,
            "groups": groups,
        },
    )


def _openpanel_init_script(cfg: CanarySettings) -> str:
    return render_openpanel_script(
        client_id=cfg.openpanel_client_id,
        api_url=cfg.openpanel_api_url,
        script_url=cfg.openpanel_script_url,
        environment=cfg.openpanel_environment.strip() or cfg.environment.strip(),
        service=cfg.canary_service_name,
    )


def _browser_otel_init_script(cfg: CanarySettings, resolved_sha: str) -> str:
    return render_browser_otel_script(
        endpoint=cfg.next_public_otel_exporter_otlp_endpoint,
        service=cfg.canary_service_name,
        environment=cfg.next_public_deployment_environment.strip() or cfg.environment.strip(),
        git_sha=cfg.next_public_git_sha.strip() or resolved_sha,
    )


@fastapi_app.get("/", tags=["UI"], response_class=HTMLResponse)
@fastapi_app.head("/", include_in_schema=False)
@fastapi_app.get("/index.html", include_in_schema=False, response_class=HTMLResponse)
@fastapi_app.head("/index.html", include_in_schema=False)
def fastapi_ui_index(request: Request) -> HTMLResponse:
    cfg = _settings()
    username = request.headers.get("X-authentik-username", "")
    user_display = request.headers.get("X-authentik-name", "") or username
    badge = f"SSO: {html.escape(user_display)}" if username else "Direct mode"
    resolved_sha = getattr(fastapi_app.state, "service_release", {}).get("git_sha", "unknown")
    sha = resolved_sha[:7] if resolved_sha != "unknown" else "unknown"
    return HTMLResponse(
        content=HTML_TEMPLATE.replace("${GIT_COMMIT_SHA}", sha)
        .replace("${AUTH_BADGE}", badge)
        .replace("${CANARY_DOMAIN}", cfg.canary_domain)
        .replace("${OPENPANEL_INIT_SCRIPT}", _openpanel_init_script(cfg))
        .replace("${BROWSER_OTEL_INIT_SCRIPT}", _browser_otel_init_script(cfg, sha)),
        status_code=200,
    )


app = fastapi_app


def validate_startup_environment(environ: Mapping[str, str] | None = None) -> None:
    """Fail closed at startup when any required variable in CanarySettings is missing."""
    assert_env(CANARY_ENV_MANIFEST, environ=environ)


def main() -> None:
    validate_startup_environment()
    LOGGER.info("Canary Todo starting")
    serve(fastapi_app)


if __name__ == "__main__":  # pragma: no cover
    main()

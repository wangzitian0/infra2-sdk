"""FastAPI health route, fail-before-headers SSE responses, and uvicorn runner."""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import inspect
import ipaddress
import json
import logging
import os
import socket
import sys
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from contextvars import copy_context
from datetime import date, timedelta
from datetime import time as dt_time
from decimal import Decimal
from enum import Enum, StrEnum
from functools import partial
from pathlib import PurePath
from threading import Lock, Thread
from typing import Any
from uuid import UUID

from opentelemetry import trace
from pydantic import BaseModel, ConfigDict, Field

from infra2_sdk._core import (
    API_HEALTH_PATH,
    HEALTH_PATH,
    PROBE_PATHS,
    REQUEST_ID_HEADER,
    ProbeResult,
    RuntimeEnvKey,
    bind_request_id,
    failing_critical_verdicts,
    read_runtime_env,
    require_optional,
    validate_positive_float,
)
from infra2_sdk._telemetry_runtime import flush_pipeline, process_identity, start_process
from infra2_sdk.analytics import _flush_analytics
from infra2_sdk.config import EnvironmentManifest, _redaction_keys
from infra2_sdk.storage import S3UnavailableError, unavailable_store
from infra2_sdk.telemetry import redact

_HTTP_OK = 200
_REQUEST_ID_HEADER = REQUEST_ID_HEADER.lower().encode("ascii")  # as ASGI names it
_DEFAULT_FORWARDED_ALLOW_IPS = "127.0.0.1,::1"
_DNS_CACHE_TTL_SECONDS = 2.0
_LOGGER = logging.getLogger("infra2_sdk.service")
#: The default time of one check of ``/health``. A container check gets a few seconds.
_DEFAULT_CHECK_TIMEOUT_SECONDS = 2.0
# nginx bounds a request body at the same size by default.
_MAX_BODY_BYTES = 1024 * 1024
_INITIALIZED_ATTR = "infra2_service_name"


_JSON_LEAVES = (
    str,
    int,
    float,
    bool,
    type(None),
    bytes,
    Decimal,
    UUID,
    Enum,
    PurePath,
    date,
    dt_time,
    timedelta,
)


def _require_json_data(value: Any) -> None:
    """Refuse an object that ``jsonable_encoder`` would publish through its attributes."""
    if isinstance(value, _JSON_LEAVES):
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            _require_json_data(key)
            _require_json_data(item)
    elif isinstance(value, (list, tuple, set, frozenset, deque)):
        for item in value:
            _require_json_data(item)
    elif dataclasses.is_dataclass(value) and not isinstance(value, type):
        for field in dataclasses.fields(value):
            _require_json_data(getattr(value, field.name))
    elif not isinstance(value, BaseModel):
        raise TypeError(f"health_extra holds a {type(value).__name__}, which is not JSON data")


class _HealthStatus(StrEnum):
    HEALTHY = "healthy"
    DEGRADED = "degraded"


class _ProbeStillRunning(RuntimeError):
    """Raised when a synchronous probe thread from an earlier run has not returned."""


_CheckOutcome = ProbeResult | tuple[bool, str] | bool
_ProbeFn = Callable[[], _CheckOutcome | Awaitable[_CheckOutcome]]


def _coerce_checks(raw: Mapping[str, _ProbeFn] | None) -> tuple[tuple[str, _ProbeFn], ...]:
    if raw is None:
        return ()
    if not isinstance(raw, Mapping):
        raise TypeError("checks must be a Mapping[name, callable]")
    items: list[tuple[str, _ProbeFn]] = []
    for raw_name, fn in raw.items():
        name = str(raw_name).strip()
        if not name:
            raise ValueError("probe name must not be blank")
        if not callable(fn):
            raise TypeError(f"probe {name!r} must be callable")
        if any(name == known for known, _ in items):
            raise ValueError(f"duplicate check name {name!r}")
        items.append((name, fn))
    return tuple(items)


class _RunningProbes:
    """The sync probe threads that have not returned.

    One event loop runs one evaluation at a time. A thread of a probe that is alive when
    the next evaluation of that loop starts did not return in the time of an earlier one.
    """

    def __init__(self) -> None:
        self._alive: dict[str, list[tuple[asyncio.AbstractEventLoop, float]]] = {}
        self._lock = Lock()

    def start(
        self, name: str, loop: asyncio.AbstractEventLoop
    ) -> tuple[asyncio.AbstractEventLoop, float]:
        """Record a new thread of ``name``. Refuse it when ``loop`` has one that is alive."""
        now = time.monotonic()
        with self._lock:
            alive = self._alive.setdefault(name, [])
            for owner, started in alive:
                if owner is loop:
                    age = now - started
                    raise _ProbeStillRunning(
                        f"probe {name!r} started {age:.1f}s ago and has not returned"
                    )
            entry = (loop, now)
            alive.append(entry)
        return entry

    def finish(self, name: str, entry: tuple[asyncio.AbstractEventLoop, float]) -> None:
        with self._lock:
            self._alive[name].remove(entry)


async def _run_sync_probe(probe: Callable[[], Any], *, name: str, running: _RunningProbes) -> Any:
    """Run a sync probe in a thread. A probe whose thread is alive gets no second thread."""
    loop = asyncio.get_running_loop()
    entry = running.start(name, loop)
    fut = loop.create_future()
    ctx = copy_context()

    def publish(*, result: Any = None, error: BaseException | None = None) -> None:
        if not fut.done():
            fut.set_exception(error) if error is not None else fut.set_result(result)

    def worker() -> None:
        try:
            cb = partial(publish, result=ctx.run(probe))
        except BaseException as exc:  # noqa: BLE001
            cb = partial(publish, error=exc)
        finally:
            running.finish(name, entry)
        with suppress(RuntimeError):
            loop.call_soon_threadsafe(cb)

    try:
        Thread(target=worker, name=f"infra2-probe-{name}", daemon=True).start()
    except BaseException:
        running.finish(name, entry)
        raise
    try:
        return await fut
    finally:
        if not fut.done():
            fut.cancel()


def _normalize_probe_outcome(name: str, outcome: Any, elapsed_ms: float) -> ProbeResult:
    if isinstance(outcome, ProbeResult):
        eff_ms = outcome.duration_ms if outcome.duration_ms > 0 else elapsed_ms
        if outcome.name != name or outcome.duration_ms <= 0:
            return ProbeResult(
                name=name,
                ok=outcome.ok,
                detail=outcome.detail,
                duration_ms=eff_ms,
            )
        return outcome
    if isinstance(outcome, tuple) and len(outcome) == 2:
        ok, detail = bool(outcome[0]), str(outcome[1] or ("ok" if outcome[0] else "failed"))
        return ProbeResult(name=name, ok=ok, detail=detail, duration_ms=elapsed_ms)
    if isinstance(outcome, bool):
        return ProbeResult(
            name=name,
            ok=outcome,
            detail="ok" if outcome else "failed",
            duration_ms=elapsed_ms,
        )
    raise TypeError(f"probe {name!r} returned unsupported type {type(outcome).__name__}")


def _coerce_critical_checks(
    raw: Collection[str] | None, known_names: Collection[str]
) -> frozenset[str]:
    if raw is None:
        return frozenset()
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Collection):
        raise TypeError("critical_checks must be a collection of check names")
    known = set(known_names)
    selected: set[str] = set()
    for raw_name in raw:
        name = str(raw_name).strip()
        if not name:
            raise ValueError("critical check name must not be blank")
        if name not in known:
            raise ValueError(f"critical check {name!r} is not in checks")
        selected.add(name)
    return frozenset(selected)


async def _evaluate_health(
    entries: tuple[tuple[str, _ProbeFn], ...],
    *,
    running: _RunningProbes,
    timeout_seconds: float = _DEFAULT_CHECK_TIMEOUT_SECONDS,
    critical: frozenset[str] = frozenset(),
) -> tuple[dict[str, Any], dict[str, Any]]:
    timeout_seconds = validate_positive_float(timeout_seconds, label="timeout_seconds")
    if not entries:
        empty = {"status": _HealthStatus.HEALTHY.value, "checks": {}, "reasons": []}
        return empty, copy.deepcopy(empty)

    async def execute(name: str, fn: _ProbeFn) -> tuple[ProbeResult, str]:
        started = time.perf_counter()
        try:
            if inspect.iscoroutinefunction(fn):
                raw = fn()
            else:
                raw = await _run_sync_probe(fn, name=name, running=running)
            if inspect.isawaitable(raw):
                raw = await raw
            elapsed_ms = (time.perf_counter() - started) * 1000
            result = _normalize_probe_outcome(name, raw, elapsed_ms)
            if result.ok:
                return result, "ok"
            return (
                ProbeResult(
                    name=result.name,
                    ok=False,
                    detail=redact(result.detail or "failed"),
                    duration_ms=result.duration_ms,
                ),
                "failed",
            )
        except _ProbeStillRunning as exc:
            return (
                ProbeResult(
                    name=name,
                    ok=False,
                    detail=redact(exc),
                    duration_ms=(time.perf_counter() - started) * 1000,
                ),
                "in_progress",
            )
        except Exception as exc:  # noqa: BLE001
            return (
                ProbeResult(
                    name=name,
                    ok=False,
                    detail=redact(exc),
                    duration_ms=(time.perf_counter() - started) * 1000,
                ),
                "failed",
            )

    async def bounded(name: str, fn: _ProbeFn) -> tuple[ProbeResult, str]:
        try:
            return await asyncio.wait_for(execute(name, fn), timeout=timeout_seconds)
        except TimeoutError:
            return (
                ProbeResult(
                    name=name,
                    ok=False,
                    detail=f"probe timed out after {timeout_seconds:g}s",
                    duration_ms=timeout_seconds * 1000,
                ),
                "timeout",
            )

    outcomes = tuple(await asyncio.gather(*(bounded(name, fn) for name, fn in entries)))
    public_checks: dict[str, dict[str, Any]] = {}
    detailed_checks: dict[str, dict[str, Any]] = {}
    for result, public_detail in sorted(outcomes, key=lambda item: item[0].name):
        if not result.ok:
            _LOGGER.warning(
                "health check %s failed (%s): %s",
                result.name,
                public_detail,
                result.detail or "failed",
            )
        is_critical = result.name in critical
        public_checks[result.name] = {
            "ok": result.ok,
            "detail": public_detail,
            "duration_ms": result.duration_ms,
            "critical": is_critical,
        }
        detailed_checks[result.name] = {
            "ok": result.ok,
            "detail": result.detail,
            "duration_ms": result.duration_ms,
            "critical": is_critical,
        }
    failing = [name for name, entry in public_checks.items() if not entry["ok"]]
    status = _HealthStatus.DEGRADED if failing else _HealthStatus.HEALTHY
    public_body = {
        "status": status.value,
        "checks": public_checks,
        "reasons": [f"{n}: {public_checks[n]['detail']}" for n in failing],
    }
    detailed_body = {
        "status": status.value,
        "checks": detailed_checks,
        "reasons": [f"{n}: {detailed_checks[n]['detail'] or 'failed'}" for n in failing],
    }
    return public_body, detailed_body


class CheckDetail(BaseModel):
    """One check verdict inside a ``/health`` response body."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ok: bool
    detail: str
    duration_ms: float
    critical: bool = False


class HealthVerdict(BaseModel):
    """One non-probe verdict inside a ``/health`` response body."""

    model_config = ConfigDict(frozen=True, extra="allow")

    name: str
    ok: bool | None = None
    critical: bool = False


class HealthResponse(BaseModel):
    """Response body of ``/health`` and ``/api/health``."""

    model_config = ConfigDict(frozen=True, extra="allow")

    status: str
    service: str
    version: str
    git_sha: str
    image_digest: str | None = None
    checks: dict[str, CheckDetail]
    verdicts: list[HealthVerdict] = Field(default_factory=list)
    reasons: list[str]

    def critical_failures(self) -> tuple[str, ...]:
        """Sorted names of critical probe checks and verdicts that failed.

        On non-probe ``verdicts``, ``ok=None`` counts as a failure, not a pass.
        """
        failures = {
            name for name, check in self.checks.items() if check.critical and check.ok is not True
        }
        failures.update(failing_critical_verdicts(self.verdicts))
        return tuple(sorted(failures))


_BODY_LIMIT_SENT_TYPE = "starlette.middleware.body_limit._RequestBodyLimitResponseSent"


class _BodyLimitFilteringLogger:
    """Suppress Starlette's 413 control-flow signal raised across mounted FastAPI sub-apps."""

    __slots__ = ("_inner",)

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def emit(self, *args: Any, **kwargs: Any) -> None:
        exc = kwargs.get("exception")
        if (
            exc is not None
            and f"{type(exc).__module__}.{type(exc).__qualname__}" == _BODY_LIMIT_SENT_TYPE
        ):
            return
        if (
            args
            and isinstance(attrs := getattr(args[0], "attributes", None), Mapping)
            and attrs.get("exception.type") == _BODY_LIMIT_SENT_TYPE
        ):
            return
        self._inner.emit(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


async def _rid_middleware(inner: Any, scope: Any, receive: Any, send: Any) -> None:
    if scope["type"] != "http":
        await inner(scope, receive, send)
        return
    if (rt := scope.get("fastapi.telemetry")) is not None:
        logger = getattr(rt, "logger", None)
        if logger is not None and not isinstance(logger, _BodyLimitFilteringLogger):
            with suppress(AttributeError):
                rt.logger = _BodyLimitFilteringLogger(logger)
    raw = next((v for k, v in scope.get("headers") or () if k.lower() == _REQUEST_ID_HEADER), b"")
    with bind_request_id(raw.decode("latin1").strip() or None) as rid:
        scope.setdefault("state", {})["request_id"] = rid
        span = trace.get_current_span()
        if span is not None and span.is_recording():
            span.set_attribute("request_id", rid)
        hdr = (_REQUEST_ID_HEADER, rid.encode("latin1"))

        async def _send(msg: Any) -> None:
            if msg["type"] == "http.response.start":
                headers = [p for p in msg.get("headers", ()) if p[0].lower() != _REQUEST_ID_HEADER]
                msg = {**msg, "headers": [*headers, hdr]}
            await send(msg)

        await inner(scope, receive, _send)


def _release_info(name: str) -> dict[str, str]:
    """The release that the health answer states."""
    version = process_identity(name)["service.version"]
    git_sha = read_runtime_env(RuntimeEnvKey.GIT_COMMIT_SHA) or "unknown"
    info = {"version": git_sha if version == "unknown" else version, "git_sha": git_sha}
    for key in (
        RuntimeEnvKey.CONFIGURATION_SHA256,
        RuntimeEnvKey.IMAGE_DIGEST,
        RuntimeEnvKey.RELEASE_ID,
    ):
        if value := read_runtime_env(key):
            info[key.value.lower()] = value
    return info


def _store_error_classes() -> tuple[type[BaseException], ...]:
    """Return installed storage exception classes to inspect for 503 mapping."""
    classes: list[type[BaseException]] = [S3UnavailableError]
    for module_name, attr_names in (
        ("psycopg", ("OperationalError",)),
        ("sqlalchemy.exc", ("DBAPIError", "TimeoutError", "DisconnectionError")),
        ("redis.exceptions", ("ConnectionError", "TimeoutError")),
        (
            "botocore.exceptions",
            (
                "ConnectionError",
                "ConnectionClosedError",
                "ReadTimeoutError",
                "IncompleteReadError",
                "ClientError",
            ),
        ),
    ):
        try:
            mod = __import__(module_name, fromlist=attr_names)
        except ImportError:
            continue
        for attr in attr_names:
            cls = getattr(mod, attr, None)
            if isinstance(cls, type) and issubclass(cls, BaseException):
                classes.append(cls)
    return tuple(classes)


async def _call_handler(handler: Any, request: Any, target: BaseException) -> Any:
    if inspect.iscoroutinefunction(handler):
        return await handler(request, target)
    result = await asyncio.to_thread(handler, request, target)
    return await result if inspect.isawaitable(result) else result


def _register_store_error_handlers(
    app: Any, json_response_cls: Any, http_exception_cls: Any
) -> None:
    """Map unreachable/timed-out storage errors to 503 with one redacted warning log."""

    async def _handle_store_unavailable(request: Any, exc: BaseException) -> Any:
        handlers = getattr(app, "exception_handlers", {})
        for cls in type(exc).__mro__:
            if cls in (Exception, BaseException):
                break
            handler = handlers.get(cls)
            if handler is None or handler is _handle_store_unavailable:
                continue
            return await _call_handler(handler, request, exc)
        store = unavailable_store(exc)
        if store is None:
            raise exc
        said = next(iter(str(exc).splitlines()), "")
        _LOGGER.warning("store unavailable (%s): %s", store, redact(said))
        detail = f"{store}_unavailable"
        http_exc = http_exception_cls(status_code=503, detail=detail)
        status_handler = handlers.get(503)
        if status_handler is not None:
            return await _call_handler(status_handler, request, http_exc)
        for cls in type(http_exc).__mro__:
            if cls in (Exception, BaseException):
                break
            handler = handlers.get(cls)
            if handler is not None:
                return await _call_handler(handler, request, http_exc)
        return json_response_cls(status_code=503, content={"detail": detail})

    existing = getattr(app, "exception_handlers", {})
    for exc_cls in _store_error_classes():
        if exc_cls not in existing:
            app.add_exception_handler(exc_cls, _handle_store_unavailable)


def init_service(
    app: Any,
    name: str,
    *,
    checks: Mapping[str, _ProbeFn] | None = None,
    critical_checks: Collection[str] | None = None,
    manifest: EnvironmentManifest | None = None,
    health_extra: Callable[[], Mapping[str, Any]] | None = None,
    check_timeout_seconds: float = _DEFAULT_CHECK_TIMEOUT_SECONDS,
    cache_seconds: float = 5.0,
    log_level: int | None = logging.INFO,
    store_error_handlers: bool = True,
) -> None:
    """Mount the health routes and the request-ID middleware, and start logs and telemetry.

    When ``store_error_handlers`` is true (default), installs FastAPI exception handlers that map
    unreachable, lost, or timed-out PostgreSQL, Redis, and S3 errors (via
    ``infra2_sdk.storage.unavailable_store``) to HTTP 503 ``{"detail": "<store>_unavailable"}``
    with one redacted warning log. Any App exception handler registered on the error class or a
    parent class below ``Exception`` (before or after ``init_service``) takes precedence; generic
    ``Exception`` handlers do not intercept store outages. When a 503 response is produced, it
    delegates through the App's ``HTTPException`` handler (FastAPI's or Starlette's) when present.
    Schema errors, constraint violations, statement timeouts, deadlocks, and missing S3 keys are
    re-raised as 500 (or handled by an App handler). Handlers the App already registered for those
    exact classes are left untouched.

    A request body is at most 1 MiB, because FastAPI reads it before it asks who sends it. A
    larger one gets 413. An App that takes more says so with FastAPI's own ``max_body_size``, on
    the application or on a route; that setting wins over this default.

    The standard OpenTelemetry variables configure the export, as for ``Telemetry.init``.
    The shutdown of the application sends the buffered telemetry.

    ``/health`` and ``/api/health`` give 200 when
    the process answers, with ``status`` set to ``healthy`` or ``degraded`` and sanitized
    check outcomes in ``checks``. The checks run at the same time, each for
    ``check_timeout_seconds`` at most; then ``health_extra`` runs, for the same time at most. So
    an answer takes up to twice ``check_timeout_seconds``. Give a probe a timeout of its own below
    that value: a probe that is cut off keeps its thread, and the next evaluation reports it as
    still running. The result stays for ``cache_seconds`` (0 keeps no result). Requests at the
    same time share one evaluation.
    ``app.state.health_report`` gives the status code and body to a route of the
    application: ``code, body = await app.state.health_report()`` (pass
    ``include_details=True`` for full redacted failure text).
    """
    JSONResponse = require_optional("fastapi.responses", extra="fastapi").JSONResponse
    http_exception_cls = require_optional("fastapi", extra="fastapi").HTTPException
    jsonable_encoder = require_optional("fastapi.encoders", extra="fastapi").jsonable_encoder
    if hasattr(app.state, _INITIALIZED_ATTR):
        raise RuntimeError("init_service was already called for this app")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name must not be blank")
    check_timeout_seconds = validate_positive_float(
        check_timeout_seconds, label="check_timeout_seconds"
    )
    if (
        isinstance(cache_seconds, bool)
        or not isinstance(cache_seconds, int | float)
        or not (0 <= cache_seconds < float("inf"))
    ):
        raise ValueError("cache_seconds must be a finite number that is not negative")

    all_entries = _coerce_checks(checks)
    critical_names = _coerce_critical_checks(critical_checks, [name for name, _ in all_entries])
    sensitive, declared = _redaction_keys(manifest)
    start_process(
        name,
        sensitive_keys=sensitive,
        declared_keys=declared,
        log_level=log_level,
        suppress_probes=True,
    )
    release_info = _release_info(name)

    # FastAPI makes its request spans and metrics with the global providers.
    if isinstance(tel := getattr(app, "_telemetry", None), dict):
        # FastAPI would add exporters of its own, outside the redaction, and send twice.
        tel["auto_configure"] = False
        prev_exclude = tel.get("exclude")
        tel["exclude"] = lambda scope, p=prev_exclude: (
            (scope.get("path") in PROBE_PATHS) or bool(p and p(scope))
        )
    app_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def _lifespan(scope_app: Any) -> AsyncIterator[Any]:
        try:
            async with app_lifespan(scope_app) as state:
                yield state
        finally:
            await asyncio.gather(
                asyncio.to_thread(flush_pipeline),
                asyncio.to_thread(_flush_analytics),
            )

    app.router.lifespan_context = _lifespan

    app.state.service_release = release_info
    setattr(app.state, _INITIALIZED_ATTR, name)
    if store_error_handlers:
        _register_store_error_handlers(app, JSONResponse, http_exception_cls)

    orig_stack = app.build_middleware_stack
    # Use FastAPI's built-in AppBodyLimitMiddleware (inside ExceptionTelemetryMiddleware and
    # outside every user middleware) so refused 413 responses do not export ERROR telemetry.
    if getattr(app, "max_body_size", None) is None:
        app.max_body_size = _MAX_BODY_BYTES
    app.build_middleware_stack = lambda: partial(_rid_middleware, orig_stack())
    app.middleware_stack = None

    running, extra_running = _RunningProbes(), _RunningProbes()
    kept: dict[str, Any] = {"at": 0.0, "result": None, "task": None}

    async def extra_fields() -> dict[str, Any]:
        if health_extra is None:
            return {}
        if inspect.iscoroutinefunction(health_extra):
            raw = health_extra()
        else:
            raw = await _run_sync_probe(health_extra, name="health_extra", running=extra_running)
        if inspect.isawaitable(raw):
            raw = await raw
        fields = dict(raw)
        _require_json_data(fields)
        encoded = jsonable_encoder(fields)
        # Render as JSONResponse does: a value it rejects (NaN, a lone surrogate) degrades here.
        json.dumps(encoded, ensure_ascii=False, allow_nan=False).encode("utf-8")
        return encoded

    async def evaluate() -> tuple[dict[str, Any], dict[str, Any]]:
        """Run each check, then ``health_extra``. Keep the result for ``cache_seconds``."""
        public_body, detailed_body = await _evaluate_health(
            all_entries,
            running=running,
            timeout_seconds=check_timeout_seconds,
            critical=critical_names,
        )
        try:
            extra = await asyncio.wait_for(extra_fields(), timeout=check_timeout_seconds)
        except Exception as exc:  # noqa: BLE001
            pub_reason = (
                "health_extra: timeout" if isinstance(exc, TimeoutError) else "health_extra: failed"
            )
            det_reason = (
                "health_extra: timed out"
                if isinstance(exc, TimeoutError)
                else f"health_extra: {redact(exc)}"
            )
            _LOGGER.warning(
                "health_extra failed (%s): %s",
                "timeout" if isinstance(exc, TimeoutError) else "failed",
                redact(exc),
            )
            extra = {}
            public_body = {
                **public_body,
                "status": _HealthStatus.DEGRADED.value,
                "reasons": [*public_body["reasons"], pub_reason],
            }
            detailed_body = {
                **detailed_body,
                "status": _HealthStatus.DEGRADED.value,
                "reasons": [*detailed_body["reasons"], det_reason],
            }
        bad_verdicts = failing_critical_verdicts(extra.get("verdicts"))
        if bad_verdicts:
            verdict_reasons = [f"verdict {v}: failed" for v in bad_verdicts]
            public_body = {
                **public_body,
                "status": _HealthStatus.DEGRADED.value,
                "reasons": [*public_body["reasons"], *verdict_reasons],
            }
            detailed_body = {
                **detailed_body,
                "status": _HealthStatus.DEGRADED.value,
                "reasons": [*detailed_body["reasons"], *verdict_reasons],
            }
        result = (
            {**extra, **public_body, "service": name, **release_info},
            {**extra, **detailed_body, "service": name, **release_info},
        )
        if cache_seconds > 0:
            kept["result"], kept["at"] = result, time.monotonic()
        return result

    async def report(*, include_details: bool = False) -> tuple[int, dict[str, Any]]:
        """The status code and the body of ``/health``.

        Callers at the same time await one evaluation. A caller that is cancelled does not
        stop it. The evaluation uses the context variables of the caller that starts it.
        """
        if kept["result"] is not None and time.monotonic() - kept["at"] < cache_seconds:
            public_body, detailed_body = kept["result"]
        else:
            loop = asyncio.get_running_loop()
            task = kept["task"]
            if task is None or task.done() or task.get_loop() is not loop:
                task = kept["task"] = loop.create_task(evaluate())
            public_body, detailed_body = await asyncio.shield(task)
        chosen = detailed_body if include_details else public_body
        return _HTTP_OK, copy.deepcopy(chosen)

    app.state.health_report = report
    tags = ["Observability"]

    @app.get(
        HEALTH_PATH,
        tags=tags,
        response_model=HealthResponse,
    )
    async def health():
        code, body = await report()
        return JSONResponse(body, status_code=code)

    has_api_health = any(getattr(route, "path", None) == API_HEALTH_PATH for route in app.routes)
    if not has_api_health:

        @app.get(
            API_HEALTH_PATH,
            tags=tags,
            response_model=HealthResponse,
            include_in_schema=False,
        )
        async def api_health():
            code, body = await report()
            return JSONResponse(body, status_code=code)


async def sse_response(
    text_stream: AsyncIterator[str],
    *,
    meta: Mapping[str, Any] | None = None,
    done: Mapping[str, Any] | Callable[[], Mapping[str, Any]] | None = None,
    on_error: Callable[[BaseException], tuple[int, str, str]] | None = None,
) -> Any:
    """Turn an async text delta iterator into a fail-before-headers SSE ``StreamingResponse``."""
    responses = require_optional("fastapi.responses", extra="fastapi")

    def _map_error(exc: BaseException) -> tuple[int, str, str]:
        if on_error is not None:
            return on_error(exc)
        return (503, "Stream unavailable", redact(exc))

    aiter_obj = text_stream.__aiter__()

    async def _close_stream() -> None:
        for obj in (aiter_obj, text_stream):
            aclose = getattr(obj, "aclose", None)
            if callable(aclose):
                with suppress(Exception):
                    await aclose()
                break

    def _sse_frame(event: str, payload: Mapping[str, Any]) -> bytes:
        return f"event: {event}\ndata: {json.dumps(dict(payload), ensure_ascii=False)}\n\n".encode()

    sentinel = object()
    first_chunk: Any = sentinel
    try:
        first_chunk = await anext(aiter_obj, sentinel)
    except Exception as exc:  # noqa: BLE001
        await _close_stream()
        status_code, err_title, detail = _map_error(exc)
        return responses.JSONResponse(
            status_code=status_code,
            content={"error": err_title, "detail": detail},
        )
    except BaseException:
        await _close_stream()
        raise

    async def _generate() -> Any:
        try:
            yield _sse_frame("meta", dict(meta) if meta is not None else {})
            if first_chunk is not sentinel:
                yield _sse_frame("delta", {"text": str(first_chunk)})
            async for chunk in aiter_obj:
                yield _sse_frame("delta", {"text": str(chunk)})
            raw_done = done() if callable(done) else done
            done_payload = dict(raw_done) if raw_done else {}
            yield _sse_frame("done", done_payload)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            _, _, detail = _map_error(exc)
            yield _sse_frame("error", {"error": detail})
        finally:
            await _close_stream()

    return responses.StreamingResponse(
        _generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


_IpAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


def _normalize_ip(raw: str) -> _IpAddress | None:
    candidate = raw.strip()
    if not candidate:
        return None
    try:
        addr = ipaddress.ip_address(candidate)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def _split_forwarded_allow_ips(raw: str | Sequence[str]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Split trusted proxy entries into static IP/CIDR/`*` entries and DNS hostnames."""
    parts = raw.split(",") if isinstance(raw, str) else [p for item in raw for p in item.split(",")]
    static_entries: list[str] = []
    hostnames: list[str] = []
    for raw_entry in parts:
        entry = raw_entry.strip()
        if not entry:
            continue
        if entry == "*":
            static_entries.append("*")
            continue
        addr = _normalize_ip(entry)
        if addr is not None:
            static_entries.append(str(addr))
            continue
        if "/" in entry:
            try:
                static_entries.append(str(ipaddress.ip_network(entry, strict=False)))
            except ValueError:
                hostnames.append(entry)
            continue
        hostnames.append(entry)
    return (tuple(dict.fromkeys(static_entries)), tuple(dict.fromkeys(hostnames)))


class _HostnameProxyHeadersMiddleware:
    """Resolve DNS hostnames (2s TTL) and delegate header handling to uvicorn."""

    def __init__(
        self,
        app: Any,
        *,
        static_entries: tuple[str, ...],
        hostnames: tuple[str, ...],
    ) -> None:
        from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

        self.app = app
        self._proxy_cls = ProxyHeadersMiddleware
        self._static_entries = static_entries
        self._hostnames = hostnames
        self._dns_lock = Lock()
        self._dns_cache: dict[str, tuple[float, frozenset[str]]] = {}
        self._delegate_key: tuple[str, ...] | None = None
        self._delegate: Any = None

    def _current_delegate(self) -> Any:
        now = time.monotonic()
        with self._dns_lock:
            if self._delegate is not None and all(
                (entry := self._dns_cache.get(host)) is not None and entry[0] > now
                for host in self._hostnames
            ):
                return self._delegate
        return None

    def _refresh_delegate_sync(self) -> Any:
        now = time.monotonic()
        found: set[str] = set()
        with self._dns_lock:
            for host in self._hostnames:
                cached = self._dns_cache.get(host)
                if cached is not None and cached[0] > now:
                    found.update(cached[1])
                    continue
                resolved: set[str] = set()
                try:
                    infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
                except OSError:
                    infos = []
                for info in infos:
                    sockaddr = info[4]
                    if sockaddr and isinstance(sockaddr[0], str):
                        addr = _normalize_ip(sockaddr[0])
                        if addr is not None:
                            resolved.add(str(addr))
                frozen = frozenset(resolved)
                self._dns_cache[host] = (now + _DNS_CACHE_TTL_SECONDS, frozen)
                found.update(frozen)
            combined = (*self._static_entries, *sorted(found))
            if self._delegate is None or combined != self._delegate_key:
                self._delegate = self._proxy_cls(self.app, trusted_hosts=list(combined))
                self._delegate_key = combined
            return self._delegate

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") == "lifespan":
            await self.app(scope, receive, send)
            return
        delegate = self._current_delegate()
        if delegate is None:
            delegate = await asyncio.to_thread(self._refresh_delegate_sync)
        next_scope = dict(scope)
        client = next_scope.get("client")
        if client and client[0]:
            norm = _normalize_ip(str(client[0]))
            if norm is not None:
                port = client[1] if len(client) > 1 else 0
                next_scope["client"] = (str(norm), port)
        await delegate(next_scope, receive, send)


def serve(
    app: Any,
    *,
    host: str = "0.0.0.0",
    port: int | None = None,
    environ: Mapping[str, str] | None = None,
    log_level: str | None = None,
    **kwargs: Any,
) -> None:
    """Serve a FastAPI/ASGI app via uvicorn keeping SDK JSON logging and PORT default."""
    uvicorn = require_optional("uvicorn", extra="fastapi")
    if port is None:
        raw_port = read_runtime_env(RuntimeEnvKey.PORT, environ)
        try:
            resolved_port = int(raw_port) if raw_port else 8000
        except ValueError:
            raise ValueError(f"invalid PORT {raw_port!r}") from None
    elif isinstance(port, bool) or not isinstance(port, int):
        raise ValueError("port must be an integer between 1 and 65535")
    else:
        resolved_port = port
    if not (1 <= resolved_port <= 65535):
        raise ValueError(f"port must be between 1 and 65535, got {resolved_port}")
    run_kwargs = dict(kwargs)
    run_kwargs.setdefault("log_config", None)
    if log_level is not None:
        run_kwargs["log_level"] = log_level
    proxy_headers = bool(run_kwargs.get("proxy_headers", True))
    if not proxy_headers:
        run_kwargs["proxy_headers"] = False
        uvicorn.run(app, host=host, port=resolved_port, **run_kwargs)
        return
    if "forwarded_allow_ips" in run_kwargs and run_kwargs["forwarded_allow_ips"] is not None:
        raw_ips: str | Sequence[str] = run_kwargs.pop("forwarded_allow_ips")
    else:
        run_kwargs.pop("forwarded_allow_ips", None)
        env = os.environ if environ is None else environ
        if RuntimeEnvKey.FORWARDED_ALLOW_IPS.value in env:
            raw_ips = str(env[RuntimeEnvKey.FORWARDED_ALLOW_IPS.value]).strip()
        else:
            raw_ips = _DEFAULT_FORWARDED_ALLOW_IPS
    static_entries, hostnames = _split_forwarded_allow_ips(raw_ips)
    if "*" in static_entries or not hostnames:
        run_kwargs["forwarded_allow_ips"] = ",".join(static_entries)
        uvicorn.run(app, host=host, port=resolved_port, **run_kwargs)
        return
    if (
        isinstance(app, str)
        and not run_kwargs.get("reload")
        and int(run_kwargs.get("workers") or 1) <= 1
    ):
        if (app_dir := run_kwargs.pop("app_dir", None)) is not None:
            sys.path.insert(0, str(app_dir))
        from uvicorn.importer import import_from_string

        app = import_from_string(app)
        if run_kwargs.pop("factory", False):
            app = app()
    app = _HostnameProxyHeadersMiddleware(
        app,
        static_entries=static_entries,
        hostnames=hostnames,
    )
    run_kwargs["proxy_headers"] = False
    uvicorn.run(app, host=host, port=resolved_port, **run_kwargs)


def __dir__() -> list[str]:
    return sorted(__all__)


__all__ = (
    "CheckDetail",
    "HealthResponse",
    "HealthVerdict",
    "ProbeResult",
    "init_service",
    "serve",
    "sse_response",
)

"""FastAPI liveness and health bootstrap, fail-before-headers SSE responses, and uvicorn runner."""

from __future__ import annotations

import asyncio as _asyncio
import copy as _copy
import inspect as _inspect
import json as _json
import logging as _logging
import time as _time
from collections.abc import AsyncIterator as _AsyncIterator
from collections.abc import Awaitable as _Awaitable
from collections.abc import Callable as _Callable
from collections.abc import Mapping as _Mapping
from concurrent.futures import Future as _Future
from contextlib import asynccontextmanager as _asynccontextmanager
from contextlib import suppress as _suppress
from contextvars import copy_context as _copy_context
from enum import StrEnum as _StrEnum
from functools import partial as _partial
from threading import Lock as _Lock
from threading import Thread as _Thread
from typing import Any as _Any

from opentelemetry import trace as _otel_trace
from pydantic import ConfigDict as _ConfigDict
from pydantic import create_model as _create_model

from infra2_sdk._core import (
    PROBE_PATHS as _PROBE_PATHS,
)
from infra2_sdk._core import (
    OtelSettings as _OtelSettings,
)
from infra2_sdk._core import (
    ProbeResult,
)
from infra2_sdk._core import (
    RuntimeEnvKey as _RuntimeEnvKey,
)
from infra2_sdk._core import (
    bind_request_id as _bind_request_id,
)
from infra2_sdk._core import (
    bootstrap_telemetry as _bootstrap_telemetry,
)
from infra2_sdk._core import (
    configure_telemetry as _configure_telemetry,
)
from infra2_sdk._core import (
    read_runtime_env as _read_runtime_env,
)
from infra2_sdk._core import (
    require_optional as _require_optional,
)
from infra2_sdk._core import (
    validate_positive_float as _validate_positive_float,
)
from infra2_sdk.config import EnvironmentManifest as _EnvironmentManifest
from infra2_sdk.telemetry import redact as _redact

_HTTP_OK, _HTTP_UNAVAILABLE = 200, 503
_LOGGER = _logging.getLogger("infra2_sdk.service")
_INITIALIZED_ATTR = "infra2_service_name"


class _HealthStatus(_StrEnum):
    HEALTHY = "healthy"
    UNHEALTHY = "unhealthy"


_CheckOutcome = ProbeResult | tuple[bool, str] | bool
_ProbeFn = _Callable[[], _CheckOutcome | _Awaitable[_CheckOutcome]]


def _coerce_checks(raw: _Mapping[str, _ProbeFn] | None) -> tuple[tuple[str, _ProbeFn], ...]:
    if raw is None:
        return ()
    if not isinstance(raw, _Mapping):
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


async def _await(awaitable: _Awaitable[_Any]) -> _Any:
    return await awaitable


class _SyncProbeRuns:
    """The sync probes that run now. Each probe has at most one thread."""

    def __init__(self) -> None:
        self._runs: dict[str, tuple[_Future[_Any], float]] = {}
        self._lock = _Lock()

    def join(
        self, name: str, probe: _Callable[[], _Any], loop: _asyncio.AbstractEventLoop
    ) -> tuple[_Future[_Any], float]:
        """Return the run of ``name`` and its start time. Start the run when there is none.

        The run uses the context variables of the caller that starts it. A probe that
        returns an awaitable: the run awaits it one time, on ``loop`` of that caller.
        """
        with self._lock:
            if (run := self._runs.get(name)) is not None:
                return run
            fut: _Future[_Any] = _Future()
            run = self._runs[name] = (fut, _time.monotonic())
        ctx = _copy_context()

        def finish(result: _Any, error: BaseException | None) -> None:
            with self._lock:
                self._runs.pop(name, None)
            fut.set_exception(error) if error is not None else fut.set_result(result)

        def finish_awaited(done: _Future[_Any]) -> None:
            try:
                result = done.result()
            except BaseException as exc:  # noqa: BLE001
                finish(None, exc)
            else:
                finish(result, None)

        def worker() -> None:
            try:
                result = ctx.run(probe)
                if _inspect.isawaitable(result):
                    coro = _await(result)
                    try:
                        awaited = _asyncio.run_coroutine_threadsafe(coro, loop)
                    except BaseException:
                        coro.close()
                        raise
                    awaited.add_done_callback(finish_awaited)
                    return
            except BaseException as exc:  # noqa: BLE001
                finish(None, exc)
            else:
                finish(result, None)

        try:
            _Thread(target=worker, name=f"infra2-probe-{name}", daemon=True).start()
        except BaseException as exc:
            finish(None, exc)
            raise
        return run


async def _run_sync_probe(
    probe: _Callable[[], _Any], *, name: str, runs: _SyncProbeRuns, timeout_seconds: float
) -> _Any:
    """Await the one run of a sync probe. Callers at the same time share its result.

    The timeout counts from the start of the run. A run that is older than
    ``timeout_seconds`` gets no second thread: the caller fails immediately.
    """
    loop = _asyncio.get_running_loop()
    fut, started = runs.join(name, probe, loop)
    age = _time.monotonic() - started
    if age >= timeout_seconds:
        raise RuntimeError(f"probe {name!r} started {age:.1f}s ago and has not returned")
    waiter = loop.create_future()

    def copy_result(done: _Future[_Any]) -> None:
        if waiter.done():
            return
        if (error := done.exception()) is not None:
            waiter.set_exception(error)
        else:
            waiter.set_result(done.result())

    def publish(done: _Future[_Any]) -> None:
        # The probe thread calls this. The loop of the caller can be closed by then.
        with _suppress(RuntimeError):
            loop.call_soon_threadsafe(copy_result, done)

    fut.add_done_callback(publish)
    try:
        return await _asyncio.wait_for(waiter, timeout=timeout_seconds - age)
    except TimeoutError:
        raise TimeoutError(f"probe timed out after {timeout_seconds:g}s") from None


def _normalize_probe_outcome(name: str, outcome: _Any, elapsed_ms: float) -> ProbeResult:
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


async def _evaluate_health(
    entries: tuple[tuple[str, _ProbeFn], ...],
    *,
    runs: _SyncProbeRuns,
    timeout_seconds: float = 10.0,
) -> tuple[int, dict[str, _Any]]:
    timeout_seconds = _validate_positive_float(timeout_seconds, label="timeout_seconds")
    if not entries:
        return _HTTP_OK, {"status": _HealthStatus.HEALTHY.value, "checks": {}, "reasons": []}

    async def execute(name: str, fn: _ProbeFn) -> ProbeResult:
        started = _time.perf_counter()
        try:
            if _inspect.iscoroutinefunction(fn):
                raw = await fn()
            else:
                raw = await _run_sync_probe(
                    fn, name=name, runs=runs, timeout_seconds=timeout_seconds
                )
            elapsed_ms = (_time.perf_counter() - started) * 1000
            return _normalize_probe_outcome(name, raw, elapsed_ms)
        except Exception as exc:  # noqa: BLE001
            return ProbeResult(
                name=name,
                ok=False,
                detail=_redact(exc),
                duration_ms=(_time.perf_counter() - started) * 1000,
            )

    async def bounded(name: str, fn: _ProbeFn) -> ProbeResult:
        try:
            return await _asyncio.wait_for(execute(name, fn), timeout=timeout_seconds)
        except TimeoutError:
            return ProbeResult(
                name=name,
                ok=False,
                detail=f"probe timed out after {timeout_seconds:g}s",
                duration_ms=timeout_seconds * 1000,
            )

    results = tuple(await _asyncio.gather(*(bounded(name, fn) for name, fn in entries)))
    entry_map: dict[str, dict[str, _Any]] = {
        r.name: {
            "ok": r.ok,
            "detail": r.detail,
            "duration_ms": r.duration_ms,
        }
        for r in results
    }
    failing = sorted(n for n, e in entry_map.items() if not e["ok"])
    status = _HealthStatus.UNHEALTHY if failing else _HealthStatus.HEALTHY
    body = {
        "status": status.value,
        "checks": dict(sorted(entry_map.items())),
        "reasons": [f"{n}: {entry_map[n]['detail'] or 'failed'}" for n in failing],
    }
    return (_HTTP_UNAVAILABLE if status is _HealthStatus.UNHEALTHY else _HTTP_OK), body


#: The OpenAPI response models. ``create_model`` gives each one its public schema name.
_ProbeResponse = _create_model(
    "ProbeResponse",
    __config__=_ConfigDict(frozen=True, extra="forbid"),
    status=(str, ...),
    service=(str, ...),
)
_CheckDetail = _create_model(
    "CheckDetail",
    __config__=_ConfigDict(frozen=True, extra="forbid"),
    ok=(bool, ...),
    detail=(str, ...),
    duration_ms=(float, ...),
)
_HealthResponse = _create_model(
    "HealthResponse",
    __config__=_ConfigDict(frozen=True, extra="allow"),
    status=(str, ...),
    service=(str, ...),
    version=(str, ...),
    git_sha=(str, ...),
    checks=(dict[str, _CheckDetail], ...),
    reasons=(list[str], ...),
)


async def _rid_middleware(inner: _Any, scope: _Any, receive: _Any, send: _Any) -> None:
    if scope["type"] != "http":
        await inner(scope, receive, send)
        return
    raw = next((v for k, v in scope.get("headers") or () if k.lower() == b"x-request-id"), b"")
    with _bind_request_id(raw.decode("latin1").strip() or None) as rid:
        scope.setdefault("state", {})["request_id"] = rid
        span = _otel_trace.get_current_span()
        if span is not None and span.is_recording():
            span.set_attribute("request_id", rid)
        hdr = (b"x-request-id", rid.encode("latin1"))

        async def _send(msg: _Any) -> None:
            if msg["type"] == "http.response.start":
                headers = [p for p in msg.get("headers", ()) if p[0].lower() != b"x-request-id"]
                msg = {**msg, "headers": [*headers, hdr]}
            await send(msg)

        await inner(scope, receive, _send)


def _attach_telemetry(app: _Any, settings: _OtelSettings, *, strict: bool) -> None:
    try:
        providers = _configure_telemetry(settings, set_global=True)
        app.state.telemetry_providers = providers
        if isinstance(tel := getattr(app, "_telemetry", None), dict):
            tel["tracer_provider"] = providers.tracer_provider
            tel["meter_provider"] = providers.meter_provider
            tel["logger_provider"] = providers.logger_provider
            tel["auto_configure"] = False
        original = app.router.lifespan_context

        @_asynccontextmanager
        async def _lifespan(scope_app: _Any):
            try:
                async with original(scope_app) as state:
                    yield state
            finally:
                with _suppress(Exception):
                    providers.force_flush()
                providers.shutdown()

        app.router.lifespan_context = _lifespan
        _LOGGER.info(
            "OpenTelemetry started for '%s' -> %s", settings.service_name, settings.endpoint
        )
    except Exception as exc:  # noqa: BLE001
        if strict:
            raise
        _LOGGER.warning("Could not initialize OpenTelemetry: %s", exc)


def init_service(
    app: _Any,
    name: str,
    *,
    checks: _Mapping[str, _ProbeFn] | None = None,
    manifest: _EnvironmentManifest | None = None,
    health_extra: _Callable[[], _Mapping[str, _Any]] | None = None,
    environ: _Mapping[str, str] | None = None,
    strict_otel: bool = True,
    check_timeout_seconds: float = 10.0,
    cache_seconds: float = 5.0,
    log_level: int | None = _logging.INFO,
) -> None:
    """Mount /livez, /health, request-ID middleware, JSON logging, and OTel lifespan.

    ``/livez`` runs no check. ``/health`` runs each check and ``health_extra``, and keeps
    the result for ``cache_seconds`` (0 keeps no result). Callers at the same time share one
    run of a sync check. ``app.state.health_report`` gives the same result to a route of
    the application: ``code, body = await app.state.health_report()``.
    """
    JSONResponse = _require_optional("fastapi.responses", extra="fastapi").JSONResponse
    if hasattr(app.state, _INITIALIZED_ATTR):
        raise RuntimeError("init_service was already called for this app")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name must not be blank")
    check_timeout_seconds = _validate_positive_float(
        check_timeout_seconds, label="check_timeout_seconds"
    )
    if (
        isinstance(cache_seconds, bool)
        or not isinstance(cache_seconds, int | float)
        or not (0 <= cache_seconds < float("inf"))
    ):
        raise ValueError("cache_seconds must be a finite number that is not negative")

    all_entries = _coerce_checks(checks)
    extra_keys = manifest._sensitive_env_names() if manifest is not None else ()
    _parsed, active_settings, _tier, release_info = _bootstrap_telemetry(
        name,
        environ=environ,
        strict_otel=strict_otel,
        suppress_probes=True,
        log_level=log_level,
        clear_root_handlers=False,
        extra_sensitive_keys=extra_keys,
        logger=_LOGGER,
        strict_hint="pass strict_otel=False only for emergency alerting bridges",
    )

    if isinstance(tel := getattr(app, "_telemetry", None), dict):
        prev_exclude = tel.get("exclude")
        tel["exclude"] = lambda scope, p=prev_exclude: (
            (scope.get("path") in _PROBE_PATHS) or bool(p and p(scope))
        )

    if active_settings is not None:
        _attach_telemetry(app, active_settings, strict=strict_otel)

    app.state.service_release = release_info
    setattr(app.state, _INITIALIZED_ATTR, name)

    orig_stack = app.build_middleware_stack
    app.build_middleware_stack = lambda: _partial(_rid_middleware, orig_stack())
    app.middleware_stack = None

    runs, extra_runs = _SyncProbeRuns(), _SyncProbeRuns()
    cached: dict[str, _Any] = {"at": 0.0, "result": None, "lock": None, "loop": None}

    async def extra_fields() -> dict[str, _Any]:
        if health_extra is None:
            return {}
        if _inspect.iscoroutinefunction(health_extra):
            raw = await _asyncio.wait_for(health_extra(), timeout=check_timeout_seconds)
        else:
            raw = await _asyncio.wait_for(
                _run_sync_probe(
                    health_extra,
                    name="health_extra",
                    runs=extra_runs,
                    timeout_seconds=check_timeout_seconds,
                ),
                timeout=check_timeout_seconds,
            )
        return dict(raw)

    async def evaluate() -> tuple[int, dict[str, _Any]]:
        """Run each check, then ``health_extra``."""
        code, body = await _evaluate_health(
            all_entries, runs=runs, timeout_seconds=check_timeout_seconds
        )
        try:
            extra = await extra_fields()
        except Exception as exc:  # noqa: BLE001
            extra = {"health_extra_error": type(exc).__name__}
            body = {
                **body,
                "status": _HealthStatus.UNHEALTHY.value,
                "reasons": [*body["reasons"], f"health_extra:{type(exc).__name__}"],
            }
            code = _HTTP_UNAVAILABLE
        return code, {**extra, **body, "service": name, **release_info}

    def is_fresh() -> bool:
        return cached["result"] is not None and _time.monotonic() - cached["at"] < cache_seconds

    async def report() -> tuple[int, dict[str, _Any]]:
        """The status code and the body of ``/health``. Callers in the cache time share one run."""
        if cache_seconds <= 0:
            return await evaluate()
        if not is_fresh():
            loop = _asyncio.get_running_loop()
            if cached["loop"] is not loop:
                cached["lock"], cached["loop"] = _asyncio.Lock(), loop
            async with cached["lock"]:
                if not is_fresh():
                    cached["result"] = await evaluate()
                    cached["at"] = _time.monotonic()
        code, body = cached["result"]
        return code, _copy.deepcopy(body)

    app.state.health_report = report
    tags = ["Observability"]

    @app.get("/livez", tags=tags, response_model=_ProbeResponse)
    async def livez():
        return JSONResponse({"status": "alive", "service": name})

    @app.get(
        "/health",
        tags=tags,
        response_model=_HealthResponse,
        responses={503: {"model": _HealthResponse}},
    )
    async def health():
        code, body = await report()
        return JSONResponse(body, status_code=code)


async def sse_response(
    text_stream: _AsyncIterator[str],
    *,
    meta: _Mapping[str, _Any] | None = None,
    done: _Mapping[str, _Any] | _Callable[[], _Mapping[str, _Any]] | None = None,
    on_error: _Callable[[BaseException], tuple[int, str, str]] | None = None,
) -> _Any:
    """Turn an async text delta iterator into a fail-before-headers SSE ``StreamingResponse``."""
    responses = _require_optional("fastapi.responses", extra="fastapi")

    def _map_error(exc: BaseException) -> tuple[int, str, str]:
        if on_error is not None:
            return on_error(exc)
        return (503, "Stream unavailable", _redact(exc))

    aiter_obj = text_stream.__aiter__()

    async def _close_stream() -> None:
        for obj in (aiter_obj, text_stream):
            aclose = getattr(obj, "aclose", None)
            if callable(aclose):
                with _suppress(Exception):
                    await aclose()
                break

    def _sse_frame(event: str, payload: _Mapping[str, _Any]) -> bytes:
        return (
            f"event: {event}\ndata: {_json.dumps(dict(payload), ensure_ascii=False)}\n\n".encode()
        )

    sentinel = object()
    first_chunk: _Any = sentinel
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

    async def _generate() -> _Any:
        try:
            yield _sse_frame("meta", dict(meta) if meta is not None else {})
            if first_chunk is not sentinel:
                yield _sse_frame("delta", {"text": str(first_chunk)})
            async for chunk in aiter_obj:
                yield _sse_frame("delta", {"text": str(chunk)})
            raw_done = done() if callable(done) else done
            done_payload = dict(raw_done) if raw_done else {}
            yield _sse_frame("done", done_payload)
        except _asyncio.CancelledError:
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


def serve(
    app: _Any,
    *,
    host: str = "0.0.0.0",
    port: int | None = None,
    environ: _Mapping[str, str] | None = None,
    log_level: str | None = None,
    **kwargs: _Any,
) -> None:
    """Serve a FastAPI/ASGI app via uvicorn keeping SDK JSON logging and PORT default."""
    uvicorn = _require_optional("uvicorn", extra="fastapi")
    if port is None:
        raw_port = _read_runtime_env(_RuntimeEnvKey.PORT, environ)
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
    uvicorn.run(app, host=host, port=resolved_port, **run_kwargs)


def __dir__() -> list[str]:
    return sorted(__all__)


__all__ = (
    "ProbeResult",
    "init_service",
    "serve",
    "sse_response",
)

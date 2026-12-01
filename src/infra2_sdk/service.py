"""FastAPI liveness and health bootstrap, fail-before-headers SSE responses, and uvicorn runner."""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from contextvars import copy_context
from enum import StrEnum
from functools import partial
from threading import Lock, Thread
from typing import Any

from opentelemetry import trace
from pydantic import ConfigDict, create_model

from infra2_sdk._core import (
    PROBE_PATHS,
    ProbeResult,
    RuntimeEnvKey,
    bind_request_id,
    read_runtime_env,
    require_optional,
    validate_positive_float,
)
from infra2_sdk._telemetry_runtime import (
    OtelSettings,
    bootstrap_telemetry,
    configure_telemetry,
)
from infra2_sdk.config import EnvironmentManifest
from infra2_sdk.telemetry import redact

_HTTP_OK, _HTTP_UNAVAILABLE = 200, 503
_LOGGER = logging.getLogger("infra2_sdk.service")
_INITIALIZED_ATTR = "infra2_service_name"


class _HealthStatus(StrEnum):
    HEALTHY = "healthy"
    UNHEALTHY = "unhealthy"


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
                    raise RuntimeError(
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


async def _evaluate_health(
    entries: tuple[tuple[str, _ProbeFn], ...],
    *,
    running: _RunningProbes,
    timeout_seconds: float = 10.0,
) -> tuple[int, dict[str, Any]]:
    timeout_seconds = validate_positive_float(timeout_seconds, label="timeout_seconds")
    if not entries:
        return _HTTP_OK, {"status": _HealthStatus.HEALTHY.value, "checks": {}, "reasons": []}

    async def execute(name: str, fn: _ProbeFn) -> ProbeResult:
        started = time.perf_counter()
        try:
            if inspect.iscoroutinefunction(fn):
                raw = fn()
            else:
                raw = await _run_sync_probe(fn, name=name, running=running)
            if inspect.isawaitable(raw):
                raw = await raw
            elapsed_ms = (time.perf_counter() - started) * 1000
            return _normalize_probe_outcome(name, raw, elapsed_ms)
        except Exception as exc:  # noqa: BLE001
            return ProbeResult(
                name=name,
                ok=False,
                detail=redact(exc),
                duration_ms=(time.perf_counter() - started) * 1000,
            )

    async def bounded(name: str, fn: _ProbeFn) -> ProbeResult:
        try:
            return await asyncio.wait_for(execute(name, fn), timeout=timeout_seconds)
        except TimeoutError:
            return ProbeResult(
                name=name,
                ok=False,
                detail=f"probe timed out after {timeout_seconds:g}s",
                duration_ms=timeout_seconds * 1000,
            )

    results = tuple(await asyncio.gather(*(bounded(name, fn) for name, fn in entries)))
    entry_map: dict[str, dict[str, Any]] = {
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
_ProbeResponse = create_model(
    "ProbeResponse",
    __config__=ConfigDict(frozen=True, extra="forbid"),
    status=(str, ...),
    service=(str, ...),
)
_CheckDetail = create_model(
    "CheckDetail",
    __config__=ConfigDict(frozen=True, extra="forbid"),
    ok=(bool, ...),
    detail=(str, ...),
    duration_ms=(float, ...),
)
_HealthResponse = create_model(
    "HealthResponse",
    __config__=ConfigDict(frozen=True, extra="allow"),
    status=(str, ...),
    service=(str, ...),
    version=(str, ...),
    git_sha=(str, ...),
    checks=(dict[str, _CheckDetail], ...),
    reasons=(list[str], ...),
)


async def _rid_middleware(inner: Any, scope: Any, receive: Any, send: Any) -> None:
    if scope["type"] != "http":
        await inner(scope, receive, send)
        return
    raw = next((v for k, v in scope.get("headers") or () if k.lower() == b"x-request-id"), b"")
    with bind_request_id(raw.decode("latin1").strip() or None) as rid:
        scope.setdefault("state", {})["request_id"] = rid
        span = trace.get_current_span()
        if span is not None and span.is_recording():
            span.set_attribute("request_id", rid)
        hdr = (b"x-request-id", rid.encode("latin1"))

        async def _send(msg: Any) -> None:
            if msg["type"] == "http.response.start":
                headers = [p for p in msg.get("headers", ()) if p[0].lower() != b"x-request-id"]
                msg = {**msg, "headers": [*headers, hdr]}
            await send(msg)

        await inner(scope, receive, _send)


def _attach_telemetry(app: Any, settings: OtelSettings, *, strict: bool) -> None:
    try:
        providers = configure_telemetry(settings, set_global=True)
        app.state.telemetry_providers = providers
        if isinstance(tel := getattr(app, "_telemetry", None), dict):
            tel["tracer_provider"] = providers.tracer_provider
            tel["meter_provider"] = providers.meter_provider
            tel["logger_provider"] = providers.logger_provider
            tel["auto_configure"] = False
        original = app.router.lifespan_context

        @asynccontextmanager
        async def _lifespan(scope_app: Any):
            try:
                async with original(scope_app) as state:
                    yield state
            finally:
                with suppress(Exception):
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
    app: Any,
    name: str,
    *,
    checks: Mapping[str, _ProbeFn] | None = None,
    manifest: EnvironmentManifest | None = None,
    health_extra: Callable[[], Mapping[str, Any]] | None = None,
    environ: Mapping[str, str] | None = None,
    strict_otel: bool = True,
    check_timeout_seconds: float = 10.0,
    cache_seconds: float = 5.0,
    log_level: int | None = logging.INFO,
) -> None:
    """Mount /livez, /health, request-ID middleware, JSON logging, and OTel lifespan.

    ``/livez`` runs no check. ``/health`` runs each check and ``health_extra``, and keeps
    the result for ``cache_seconds`` (0 keeps no result). Requests at the same time share
    one evaluation. ``app.state.health_report`` gives the same status code and body to a
    route of the application: ``code, body = await app.state.health_report()``.
    """
    JSONResponse = require_optional("fastapi.responses", extra="fastapi").JSONResponse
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
    extra_keys = manifest._sensitive_env_names() if manifest is not None else ()
    _parsed, active_settings, _tier, release_info = bootstrap_telemetry(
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
            (scope.get("path") in PROBE_PATHS) or bool(p and p(scope))
        )

    if active_settings is not None:
        _attach_telemetry(app, active_settings, strict=strict_otel)

    app.state.service_release = release_info
    setattr(app.state, _INITIALIZED_ATTR, name)

    orig_stack = app.build_middleware_stack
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
        return dict(raw)

    async def evaluate() -> tuple[int, dict[str, Any]]:
        """Run each check, then ``health_extra``. Keep the result for ``cache_seconds``."""
        code, body = await _evaluate_health(
            all_entries, running=running, timeout_seconds=check_timeout_seconds
        )
        try:
            extra = await asyncio.wait_for(extra_fields(), timeout=check_timeout_seconds)
        except Exception as exc:  # noqa: BLE001
            extra = {"health_extra_error": type(exc).__name__}
            body = {
                **body,
                "status": _HealthStatus.UNHEALTHY.value,
                "reasons": [*body["reasons"], f"health_extra:{type(exc).__name__}"],
            }
            code = _HTTP_UNAVAILABLE
        result = code, {**extra, **body, "service": name, **release_info}
        if cache_seconds > 0:
            kept["result"], kept["at"] = result, time.monotonic()
        return result

    async def report() -> tuple[int, dict[str, Any]]:
        """The status code and the body of ``/health``.

        Callers at the same time await one evaluation. A caller that is cancelled does not
        stop it. The evaluation uses the context variables of the caller that starts it.
        """
        if kept["result"] is not None and time.monotonic() - kept["at"] < cache_seconds:
            code, body = kept["result"]
        else:
            loop = asyncio.get_running_loop()
            task = kept["task"]
            if task is None or task.done() or task.get_loop() is not loop:
                task = kept["task"] = loop.create_task(evaluate())
            code, body = await asyncio.shield(task)
        return code, copy.deepcopy(body)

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
    uvicorn.run(app, host=host, port=resolved_port, **run_kwargs)


def __dir__() -> list[str]:
    return sorted(__all__)


__all__ = (
    "ProbeResult",
    "init_service",
    "serve",
    "sse_response",
)

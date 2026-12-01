"""FastAPI health/readiness bootstrap, fail-before-headers SSE responses, and uvicorn runner."""

from __future__ import annotations

import asyncio as _asyncio
import inspect as _inspect
import json as _json
import logging as _logging
import time as _time
from collections.abc import AsyncIterator as _AsyncIterator
from collections.abc import Awaitable as _Awaitable
from collections.abc import Callable as _Callable
from collections.abc import Mapping as _Mapping
from contextlib import asynccontextmanager as _asynccontextmanager
from contextlib import suppress as _suppress
from contextvars import copy_context as _copy_context
from enum import StrEnum as _StrEnum
from functools import partial as _partial
from threading import Thread as _Thread
from typing import Any as _Any
from weakref import WeakKeyDictionary as _WeakKeyDictionary

from opentelemetry import trace as _otel_trace
from pydantic import ConfigDict as _ConfigDict

from infra2_sdk._core import (
    PROBE_PATHS as _PROBE_PATHS,
)
from infra2_sdk._core import (
    ContractModel as _ContractModel,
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

_MAX_CONCURRENT_SYNC_PROBES = 16
_SYNC_SEMAPHORES: _WeakKeyDictionary[_asyncio.AbstractEventLoop, _asyncio.Semaphore] = (
    _WeakKeyDictionary()
)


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
        items.append((name, fn))
    return tuple(items)


def _sync_semaphore() -> _asyncio.Semaphore:
    loop = _asyncio.get_running_loop()
    if (sem := _SYNC_SEMAPHORES.get(loop)) is None:
        sem = _SYNC_SEMAPHORES[loop] = _asyncio.Semaphore(_MAX_CONCURRENT_SYNC_PROBES)
    return sem


async def _run_sync_probe(probe: _Callable[[], _Any], *, name: str) -> _Any:
    loop = _asyncio.get_running_loop()
    fut = loop.create_future()
    sem = _sync_semaphore()
    ctx = _copy_context()

    def publish(*, result: _Any = None, error: BaseException | None = None) -> None:
        if not fut.done():
            fut.set_exception(error) if error is not None else fut.set_result(result)

    await sem.acquire()

    def worker() -> None:
        try:
            cb = _partial(publish, result=ctx.run(probe))
        except BaseException as exc:  # noqa: BLE001
            cb = _partial(publish, error=exc)
        finally:
            with _suppress(RuntimeError):
                loop.call_soon_threadsafe(sem.release)
        with _suppress(RuntimeError):
            loop.call_soon_threadsafe(cb)

    try:
        _Thread(target=worker, name=f"infra2-probe-{name}", daemon=True).start()
    except BaseException:
        sem.release()
        raise
    try:
        return await fut
    finally:
        if not fut.done():
            fut.cancel()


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
    timeout_seconds: float = 10.0,
) -> tuple[int, dict[str, _Any]]:
    timeout_seconds = _validate_positive_float(timeout_seconds, label="timeout_seconds")
    if len(entries) != len({name for name, _ in entries}):
        raise ValueError("duplicate check name")
    if not entries:
        return _HTTP_OK, {"status": _HealthStatus.HEALTHY.value, "checks": {}, "reasons": []}

    async def execute(name: str, fn: _ProbeFn) -> ProbeResult:
        started = _time.perf_counter()
        try:
            raw = fn() if _inspect.iscoroutinefunction(fn) else await _run_sync_probe(fn, name=name)
            if _inspect.isawaitable(raw):
                raw = await raw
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


def _build_response_models() -> tuple[
    type[_ContractModel], type[_ContractModel], type[_ContractModel]
]:
    class ProbeResponse(_ContractModel):
        status: str
        service: str
        reasons: list[str] | None = None

    class CheckDetail(_ContractModel):
        ok: bool
        detail: str
        duration_ms: float

    class HealthResponse(_ContractModel):
        model_config = _ConfigDict(frozen=True, extra="allow", populate_by_name=True)

        status: str
        service: str
        version: str
        git_sha: str
        checks: dict[str, CheckDetail]
        reasons: list[str]

    return ProbeResponse, CheckDetail, HealthResponse


_ProbeResponse, _CheckDetail, _HealthResponse = _build_response_models()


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
    log_level: int | None = _logging.INFO,
) -> None:
    """Mount /livez, /readyz, /health, request-ID middleware, JSON logging, and OTel lifespan."""
    JSONResponse = _require_optional("fastapi.responses", extra="fastapi").JSONResponse
    if hasattr(app.state, _INITIALIZED_ATTR):
        raise RuntimeError("init_service was already called for this app")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name must not be blank")
    check_timeout_seconds = _validate_positive_float(
        check_timeout_seconds, label="check_timeout_seconds"
    )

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

    async def report() -> tuple[int, dict[str, _Any]]:
        return await _evaluate_health(all_entries, timeout_seconds=check_timeout_seconds)

    tags = ["Observability"]

    @app.get("/livez", tags=tags, response_model=_ProbeResponse)
    async def livez():
        return JSONResponse({"status": "alive", "service": name})

    @app.get(
        "/readyz",
        tags=tags,
        response_model=_ProbeResponse,
        responses={503: {"model": _ProbeResponse}},
    )
    async def readyz():
        code, body = await report()
        payload: dict[str, _Any] = {
            "status": "ready" if code == _HTTP_OK else "not_ready",
            "service": name,
        }
        if code != _HTTP_OK:
            payload["reasons"] = body["reasons"]
        return JSONResponse(payload, status_code=code)

    @app.get(
        "/health",
        tags=tags,
        response_model=_HealthResponse,
        responses={503: {"model": _HealthResponse}},
    )
    async def health():
        code, body = await report()
        if health_extra is not None:
            try:
                if _inspect.iscoroutinefunction(health_extra):
                    raw_extra = await _asyncio.wait_for(
                        health_extra(), timeout=check_timeout_seconds
                    )
                else:
                    raw_extra = await _asyncio.wait_for(
                        _run_sync_probe(health_extra, name="health_extra"),
                        timeout=check_timeout_seconds,
                    )
                    if _inspect.isawaitable(raw_extra):
                        raw_extra = await _asyncio.wait_for(
                            raw_extra, timeout=check_timeout_seconds
                        )
                extra = dict(raw_extra)
            except Exception as exc:  # noqa: BLE001
                extra = {"health_extra_error": type(exc).__name__}
                body = {
                    **body,
                    "status": _HealthStatus.UNHEALTHY.value,
                    "reasons": [*body.get("reasons", ()), f"health_extra:{type(exc).__name__}"],
                }
                code = _HTTP_UNAVAILABLE
        else:
            extra = {}
        return JSONResponse({**extra, **body, "service": name, **release_info}, status_code=code)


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
        if type(exc).__name__ == "UsageLimitExceeded":
            return (429, "Usage limit exceeded", type(exc).__name__)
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

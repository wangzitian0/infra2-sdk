"""OpenTelemetry OTLP worker bootstrap, structured contextvars, instrumentation, and redaction."""

from __future__ import annotations

import atexit as _atexit
import contextlib as _contextlib
import logging as _logging
from collections.abc import Callable as _Callable
from collections.abc import Collection as _Collection
from collections.abc import Iterator as _Iterator
from collections.abc import Mapping as _Mapping
from contextlib import contextmanager as _contextmanager
from typing import Any as _Any

from infra2_sdk._core import ProbeResult, TelemetryProviders
from infra2_sdk._core import bind_log_context as _bind_log_context
from infra2_sdk._core import bootstrap_telemetry as _bootstrap_telemetry
from infra2_sdk._core import configure_telemetry as _configure_telemetry
from infra2_sdk._core import current_request_id as _current_request_id
from infra2_sdk._core import redact_value as _redact_value
from infra2_sdk.config import EnvironmentManifest as _EnvironmentManifest


class _NoopSpanContext:
    is_valid: bool = False
    trace_id: int = 0
    span_id: int = 0


_NOOP_SPAN_CONTEXT = _NoopSpanContext()


class _NoopSpan:
    def __enter__(self) -> _NoopSpan:
        return self

    def __exit__(self, exc_type: _Any, exc: _Any, tb: _Any) -> bool:
        return False

    def set_attribute(self, key: str, value: _Any) -> None:
        return None

    def set_attributes(self, attributes: _Mapping[str, _Any]) -> None:
        return None

    def add_event(
        self, name: str, attributes: _Mapping[str, _Any] | None = None, timestamp: int | None = None
    ) -> None:
        return None

    def record_exception(
        self,
        exception: BaseException,
        attributes: _Mapping[str, _Any] | None = None,
        timestamp: int | None = None,
        escaped: bool = False,
    ) -> None:
        return None

    def set_status(self, status: _Any, description: str | None = None) -> None:
        return None

    def update_name(self, name: str) -> None:
        return None

    def end(self, end_time: int | None = None) -> None:
        return None

    def is_recording(self) -> bool:
        return False

    def get_span_context(self) -> _NoopSpanContext:
        return _NOOP_SPAN_CONTEXT


class _NoopTracer:
    def start_span(self, name: str, **_kwargs: _Any) -> _NoopSpan:
        return _NoopSpan()

    def start_as_current_span(self, name: str, **_kwargs: _Any) -> _NoopSpan:
        return _NoopSpan()


class _NoopMetric:
    def record(self, value: float, attributes: _Mapping[str, _Any] | None = None) -> None:
        return None

    def add(self, amount: int | float, attributes: _Mapping[str, _Any] | None = None) -> None:
        return None

    def set(self, amount: int | float, attributes: _Mapping[str, _Any] | None = None) -> None:
        return None


class _NoopMeter:
    def create_histogram(self, *_args: _Any, **_kwargs: _Any) -> _NoopMetric:
        return _NoopMetric()

    def create_counter(self, *_args: _Any, **_kwargs: _Any) -> _NoopMetric:
        return _NoopMetric()

    def create_up_down_counter(self, *_args: _Any, **_kwargs: _Any) -> _NoopMetric:
        return _NoopMetric()

    def create_gauge(self, *_args: _Any, **_kwargs: _Any) -> _NoopMetric:
        return _NoopMetric()

    def create_observable_counter(self, *_args: _Any, **_kwargs: _Any) -> _NoopMetric:
        return _NoopMetric()

    def create_observable_up_down_counter(self, *_args: _Any, **_kwargs: _Any) -> _NoopMetric:
        return _NoopMetric()

    def create_observable_gauge(self, *_args: _Any, **_kwargs: _Any) -> _NoopMetric:
        return _NoopMetric()


def get_tracer(name: str, tracer_provider: _Any | None = None) -> _Any:
    """Return an OpenTelemetry tracer when installed, else a lightweight no-op tracer."""
    try:
        from opentelemetry import trace as otel_trace
    except ImportError:
        return _NoopTracer()
    provider = tracer_provider or otel_trace.get_tracer_provider()
    return provider.get_tracer(name)


def get_meter(name: str, meter_provider: _Any | None = None) -> _Any:
    """Return an OpenTelemetry meter when installed, else a lightweight no-op meter."""
    try:
        from opentelemetry import metrics as otel_metrics
    except ImportError:
        return _NoopMeter()
    provider = meter_provider or otel_metrics.get_meter_provider()
    return provider.get_meter(name)


def current_request_id() -> str | None:
    """Return the active request ID bound to the current execution context."""
    return _current_request_id()


@_contextmanager
def bind_log_context(**fields: _Any) -> _Iterator[dict[str, _Any]]:
    """Bind structured context fields onto JSON logs and OTLP log records."""
    with _bind_log_context(**fields) as bound:
        yield bound


def redact(
    value: str | BaseException,
    *,
    extra_secrets: _Collection[str] = (),
) -> str:
    """Redact credentials, URL passwords, tokens, emails, and init-cached secret values."""
    return _redact_value(value, extra_secrets=extra_secrets)


def _init_worker(
    name: str,
    *,
    environ: _Mapping[str, str] | None = None,
    manifest: _EnvironmentManifest | None = None,
    strict: bool = True,
    log_level: int | None = _logging.INFO,
    set_global: bool = True,
    clear_root_handlers: bool = True,
    default_instance_id: str | None = None,
) -> TelemetryProviders | None:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name must not be blank")
    extra_keys = manifest._sensitive_env_names() if manifest is not None else ()
    _parsed, active_settings, _tier, _release_info = _bootstrap_telemetry(
        name,
        environ=environ,
        strict_otel=strict,
        suppress_probes=False,
        log_level=log_level,
        clear_root_handlers=clear_root_handlers,
        extra_sensitive_keys=extra_keys,
        default_instance_id=default_instance_id,
    )
    if active_settings is None:
        return None
    try:
        providers = _configure_telemetry(active_settings, set_global=set_global)
    except Exception as exc:  # noqa: BLE001
        if strict:
            raise
        from warnings import warn

        warn(str(exc), RuntimeWarning, stacklevel=2)
        return None
    if set_global:
        _atexit.register(providers.shutdown)
    return providers


def init_worker(
    name: str,
    *,
    environ: _Mapping[str, str] | None = None,
    manifest: _EnvironmentManifest | None = None,
    strict: bool = True,
    log_level: int | None = _logging.INFO,
) -> TelemetryProviders | None:
    """Configure JSON stdout logging, redaction snapshot, and global OTLP telemetry for a worker."""
    return _init_worker(
        name,
        environ=environ,
        manifest=manifest,
        strict=strict,
        log_level=log_level,
    )


@_contextmanager
def worker_run(
    name: str,
    *,
    environ: _Mapping[str, str] | None = None,
    manifest: _EnvironmentManifest | None = None,
    strict: bool = True,
    log_level: int | None = _logging.INFO,
    on_sigterm: _Callable[[], _Any] | None = None,
) -> _Iterator[TelemetryProviders | None]:
    """Run a worker with strict init, unique instance ID, SIGTERM handling, and forced flush."""
    import signal
    import threading
    import uuid

    prev_sigterm: _Any = None
    installed_sigterm = False
    stopping = False
    if threading.current_thread() is threading.main_thread():
        prev_sigterm = signal.getsignal(signal.SIGTERM)

        def _handle_sigterm(signum: int, _frame: _Any) -> None:
            nonlocal stopping
            if stopping:
                return
            stopping = True
            if callable(on_sigterm):
                on_sigterm()
            raise SystemExit(128 + signum)

        signal.signal(signal.SIGTERM, _handle_sigterm)
        installed_sigterm = True

    providers: TelemetryProviders | None = None
    try:
        providers = _init_worker(
            name,
            environ=environ,
            manifest=manifest,
            strict=strict,
            log_level=log_level,
            default_instance_id=str(uuid.uuid4()),
        )
        yield providers
    finally:
        stopping = True
        try:
            if installed_sigterm:
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
            if providers is not None:
                with _contextlib.suppress(Exception):
                    providers.force_flush()
                providers.shutdown()
        finally:
            if installed_sigterm:
                signal.signal(signal.SIGTERM, prev_sigterm)


def __dir__() -> list[str]:
    return sorted(__all__)


__all__ = (
    "ProbeResult",
    "TelemetryProviders",
    "bind_log_context",
    "current_request_id",
    "get_meter",
    "get_tracer",
    "init_worker",
    "redact",
    "worker_run",
)

"""The JSON logs and the OpenTelemetry pipeline of a process, from the standard variables only."""

from __future__ import annotations

import atexit
import json
import logging
import math
import os
import sys
import threading
import time
import weakref
from collections.abc import Collection, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import replace as _dc_replace
from datetime import UTC, datetime
from typing import Any
from urllib.parse import unquote, urlsplit

from opentelemetry import _logs, metrics, trace

from infra2_sdk._core import (
    PROBE_PATHS,
    EnvironmentTier,
    RuntimeEnvKey,
    canonicalize_preview_name,
    current_request_id,
    is_sensitive_log_key,
    merged_log_context,
    read_runtime_env,
    redact_value,
    refresh_redaction,
    require_optional,
    resolve_tier,
    safe_request_id,
)

_DEFAULT_NOISY_LOGGERS: tuple[str, ...] = ("httpx", "httpx2", "httpcore", "botocore.credentials")
_STD_LOG_ATTRS = frozenset(logging.makeLogRecord({}).__dict__) | {
    "message",
    "asctime",
    "otelTraceID",
    "otelSpanID",
    "otelTraceSampled",
    "otelServiceName",
}
_LOGGER = logging.getLogger("infra2_sdk.telemetry")
_LOCK = threading.Lock()
_FLUSH_LOCK = threading.Lock()
#: The running flush and the providers that it flushes.
_flusher: tuple[threading.Thread, tuple[Any, ...]] | None = None
#: The providers that this module made. The exit shuts down only these.
_OWN: weakref.WeakSet[Any] = weakref.WeakSet()
_SCRUB_CACHE: weakref.WeakKeyDictionary[logging.LogRecord, dict[str, Any]] = (
    weakref.WeakKeyDictionary()
)
_SCRUB_CACHE_LOCK = threading.Lock()
_CURRENT_SCRUB: ContextVar[dict[str, Any] | None] = ContextVar("infra2_current_scrub", default=None)
_exit_registered = False
#: The longest wait for the shutdown at exit. The three providers stop at the same time.
EXIT_SECONDS = 5.0
#: The longest wait for the buffered telemetry at a stop. A container stop gives 10 s.
FLUSH_SECONDS = 5.0


def _json_safe(val: Any) -> Any:
    if isinstance(val, float) and not math.isfinite(val):
        return str(val)
    if isinstance(val, Mapping):
        return {str(k): _json_safe(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_json_safe(x) for x in val]
    return val


def scrub_log_value(val: Any, key: str | None = None, *, config_tier: bool = True) -> Any:
    """Scrub a log or span value. ``config_tier=False`` keeps the values of the variables that
    are not secret: a span attribute is a label that people search."""
    if key and is_sensitive_log_key(key):
        return "[REDACTED]"
    if val is None or isinstance(val, (bool, int)):
        return val
    if isinstance(val, float):
        return val if math.isfinite(val) else str(val)
    if isinstance(val, str):
        return redact_value(val, config_tier=config_tier)
    if isinstance(val, Mapping):
        return {str(k): scrub_log_value(v, str(k), config_tier=config_tier) for k, v in val.items()}
    if isinstance(val, list):
        return [scrub_log_value(x, config_tier=config_tier) for x in val]
    if isinstance(val, tuple):
        return tuple(scrub_log_value(x, config_tier=config_tier) for x in val)
    try:
        return redact_value(str(val), config_tier=config_tier)
    except Exception as exc:  # noqa: BLE001
        return f"<unformattable {type(val).__name__}: {type(exc).__name__}>"


def scrub_context_extras(extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
    ctx = merged_log_context()
    merged = ctx | dict(extra or {})
    out = {str(k): scrub_log_value(v, str(k)) for k, v in merged.items()}
    if rid := current_request_id():
        out["request_id"] = rid
    elif "request_id" in out:
        out["request_id"] = safe_request_id(out["request_id"])
    return out


def _scrub_record_once(
    record: logging.LogRecord,
    *,
    formatter: logging.Formatter | None = None,
) -> dict[str, Any]:
    """Scrub a stdlib LogRecord once and cache the result for both stdout and OTLP."""
    with _SCRUB_CACHE_LOCK:
        cached = _SCRUB_CACHE.get(record)
    if cached is not None:
        if formatter is not None:
            if record.exc_info and cached["exc"] is None:
                cached["exc"] = scrub_log_value(formatter.formatException(record.exc_info))
            if record.stack_info and cached["stack"] is None:
                cached["stack"] = scrub_log_value(formatter.formatStack(record.stack_info))
        return cached

    try:
        raw_msg = record.getMessage()
    except Exception as exc:  # noqa: BLE001
        raw_msg = f"{record.msg!r} (format error: {type(exc).__name__})"

    raw_extras = {k: v for k, v in record.__dict__.items() if k not in _STD_LOG_ATTRS}
    entry: dict[str, Any] = {
        "raw_msg": raw_msg,
        "msg": scrub_log_value(raw_msg),
        "ctx": scrub_context_extras(raw_extras),
        "extra_keys": frozenset(raw_extras),
        "exc": (
            scrub_log_value(formatter.formatException(record.exc_info))
            if formatter is not None and record.exc_info
            else None
        ),
        "stack": (
            scrub_log_value(formatter.formatStack(record.stack_info))
            if formatter is not None and record.stack_info
            else None
        ),
    }
    with _SCRUB_CACHE_LOCK:
        _SCRUB_CACHE[record] = entry
    return entry


class JsonLogFormatter(logging.Formatter):
    """Compact single-line JSON formatter with OTel trace ID and SSOT secret scrubbing."""

    def __init__(self, identity: Mapping[str, str] | None = None) -> None:
        super().__init__()
        self._identity = dict(identity or {})

    def format(self, record: logging.LogRecord) -> str:
        tid, sid = record.__dict__.get("otelTraceID"), record.__dict__.get("otelSpanID")
        if tid and set(str(tid)) != {"0"}:
            tid_s: str | None = str(tid)
            sid_s: str | None = str(sid) if (sid and set(str(sid)) != {"0"}) else None
        elif (ot := sys.modules.get("opentelemetry.trace")) and (
            sc := ot.get_current_span().get_span_context()
        ).is_valid:
            tid_s, sid_s = format(sc.trace_id, "032x"), format(sc.span_id, "016x")
        else:
            tid_s = sid_s = None

        scrubbed = _scrub_record_once(record, formatter=self)
        ctx = scrubbed["ctx"]
        out: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": scrubbed["msg"],
            "trace_id": tid_s,
            "span_id": sid_s,
            "request_id": ctx.get("request_id"),
            **self._identity,
        }
        for k, v in ctx.items():
            if k not in out:
                out[k] = v
        if scrubbed["exc"] is not None:
            out["exception"] = scrubbed["exc"]
        if scrubbed["stack"] is not None:
            out["stack_info"] = scrubbed["stack"]
        return json.dumps(_json_safe(out), separators=(",", ":"), allow_nan=False, default=str)


def process_identity(name: str) -> dict[str, str]:
    """The service, version and environment that the logs and the telemetry of a process state.

    The standard OpenTelemetry variables come first, then ``SERVICE_VERSION`` and
    ``ENVIRONMENT``, then ``name``. ``SERVICE_VERSION`` wins over ``service.version``.
    """
    found: dict[str, str] = {}
    for item in read_runtime_env(RuntimeEnvKey.OTEL_RESOURCE_ATTRIBUTES).split(","):
        key, _, value = item.partition("=")
        if key.strip() and value.strip():
            found[key.strip()] = unquote(value.strip())
    environment = found.get("deployment.environment.name")
    version = read_runtime_env(RuntimeEnvKey.SERVICE_VERSION) or found.get("service.version")
    return {
        "service.name": read_runtime_env(RuntimeEnvKey.OTEL_SERVICE_NAME)
        or found.get("service.name")
        or name,
        "service.version": version or "unknown",
        "deployment.environment.name": environment
        or _environment_name(read_runtime_env(RuntimeEnvKey.ENVIRONMENT)),
    }


def _environment_name(raw: str) -> str:
    """The canonical name of ``ENVIRONMENT``: ``prod`` is ``production``, unset is local."""
    if not raw:
        return EnvironmentTier.LOCAL_DEV.value
    github_actions = read_runtime_env(RuntimeEnvKey.GITHUB_ACTIONS).lower() == "true"
    try:
        tier = resolve_tier(raw, github_actions=github_actions)
    except ValueError:
        return raw
    if tier is EnvironmentTier.PREVIEW:
        preview = canonicalize_preview_name(raw.strip().lower())
        return preview if preview != "preview" else tier.value
    return tier.value


class _ProbeAccessFilter(logging.Filter):
    """Drop the access-log lines of the health probes."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and len(record.args) >= 3:
            return str(record.args[2]).split("?", 1)[0] not in PROBE_PATHS
        return True


def configure_logging(
    identity: Mapping[str, str], *, level: int | None, suppress_probes: bool = False
) -> None:
    """Write the root log as JSON lines to stdout, in place of the console handlers.

    The handler that an earlier call added goes too. Each other handler stays, for example
    one that writes a file, also with the JSON format of the SDK.
    """
    if level is not None:
        root = logging.getLogger()
        consoles = (sys.stdout, sys.stderr, sys.__stdout__, sys.__stderr__)
        for old in list(root.handlers):
            if (
                type(old) is logging.StreamHandler and isinstance(old.formatter, JsonLogFormatter)
            ) or (isinstance(old, logging.StreamHandler) and old.stream in consoles):
                root.removeHandler(old)
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(JsonLogFormatter(identity))
        root.addHandler(handler)
        root.setLevel(level)
        for noisy in _DEFAULT_NOISY_LOGGERS:
            logging.getLogger(noisy).setLevel(max(level, logging.WARNING))
    access = logging.getLogger("uvicorn.access")
    if suppress_probes and not any(isinstance(f, _ProbeAccessFilter) for f in access.filters):
        access.addFilter(_ProbeAccessFilter())


def _exports(signal: str) -> bool:
    """True when the standard variables ask for the OTLP export of ``signal``."""
    if os.environ.get(f"OTEL_{signal}_EXPORTER", "").strip().lower() == "none":
        return False
    endpoint = (
        os.environ.get(f"OTEL_EXPORTER_OTLP_{signal}_ENDPOINT", "").strip()
        or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
    )
    if not endpoint:
        return False
    try:
        parts = urlsplit(endpoint)
    except ValueError:  # `http://[::1`: an unclosed bracket
        parts = None
    if parts is None or parts.scheme not in {"http", "https"} or not parts.netloc:
        _LOGGER.warning("%s: no export, the OTLP endpoint is not an http(s) URL", signal)
        return False
    protocol = (
        os.environ.get(f"OTEL_EXPORTER_OTLP_{signal}_PROTOCOL", "").strip()
        or os.environ.get("OTEL_EXPORTER_OTLP_PROTOCOL", "").strip()
        or "http/protobuf"
    )
    if protocol != "http/protobuf":
        _LOGGER.warning("%s: no export, the OTLP protocol is %s", signal, protocol)
        return False
    return True


def _is_placeholder(provider: Any) -> bool:
    """True for the provider of the API package: the application set none of its own."""
    return type(provider).__module__.startswith(
        (
            "opentelemetry.trace",
            "opentelemetry.metrics",
            "opentelemetry._logs",
            "opentelemetry.logs",
        )
    )


def _scrubbed(attributes: Mapping[str, Any] | None) -> dict[str, Any]:
    return {
        str(k): scrub_log_value(v, str(k), config_tier=False) for k, v in (attributes or {}).items()
    }


def _redacting_span_exporter(exporter: Any) -> Any:
    from opentelemetry.attributes import BoundedAttributes
    from opentelemetry.sdk.trace import Event, ReadableSpan
    from opentelemetry.sdk.trace.export import SpanExporter
    from opentelemetry.sdk.util import BoundedList
    from opentelemetry.trace import Link, Status

    def attrs(item: Any) -> Any:
        """The redacted attributes of a span, an event or a link, with its dropped count."""
        safe = BoundedAttributes(
            maxlen=None, attributes=_scrubbed(item.attributes), immutable=False
        )
        safe.dropped = int(getattr(item, "dropped_attributes", 0) or 0)
        return safe

    def bounded(items: list[Any], dropped: int) -> Any:
        out = BoundedList.from_seq(None, items)
        out.dropped = dropped
        return out

    def redacted(span: Any) -> ReadableSpan:
        # The rebuild keeps each field, and the counts of what the span limits dropped.
        text = span.status.description
        events = [
            Event(redact_value(e.name, config_tier=False), attrs(e), e.timestamp)
            for e in span.events
        ]
        links = [Link(link.context, attrs(link)) for link in span.links]
        return ReadableSpan(
            name=redact_value(span.name, config_tier=False),
            context=span.context,
            parent=span.parent,
            resource=span.resource,
            attributes=attrs(span),
            events=bounded(events, span.dropped_events),
            links=bounded(links, span.dropped_links),
            kind=span.kind,
            status=Status(
                span.status.status_code,
                redact_value(text, config_tier=False) if text else None,
            ),
            start_time=span.start_time,
            end_time=span.end_time,
            instrumentation_scope=span.instrumentation_scope,
        )

    class _RedactingSpanExporter(SpanExporter):
        def export(self, spans: Sequence[Any]) -> Any:
            return exporter.export([redacted(span) for span in spans])

        def shutdown(self) -> None:
            exporter.shutdown()

        def force_flush(self, timeout_millis: int = 30_000) -> bool:
            return exporter.force_flush(timeout_millis)

    return _RedactingSpanExporter()


class _RedactingLogProcessor:
    """Redact each log record, and add the bound context. Runs before the exporter."""

    def on_emit(self, record: Any) -> None:
        log_record = getattr(record, "log_record", record)
        cached = _CURRENT_SCRUB.get()
        if cached is not None:
            if log_record.body is not None:
                log_record.body = (
                    cached["msg"]
                    if log_record.body == cached["raw_msg"]
                    else scrub_log_value(log_record.body)
                )
            merged = dict(cached["ctx"])
            extra_keys = cached["extra_keys"]
            for k, v in (log_record.attributes or {}).items():
                key = str(k)
                if key in extra_keys:
                    continue
                if key == "exception.type":
                    merged[key] = str(v)
                elif key == "exception.stacktrace" and cached["exc"] is not None:
                    merged[key] = cached["exc"]
                else:
                    merged[key] = scrub_log_value(v, key)
            log_record.attributes = merged
            return
        if log_record.body is not None:
            log_record.body = scrub_log_value(log_record.body)
        log_record.attributes = scrub_context_extras(log_record.attributes or {})

    def enabled(self, *_: Any, **__: Any) -> bool:
        return True

    def shutdown(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def force_flush(self, timeout_millis: int = 30_000) -> bool:
        del timeout_millis
        return True


def _scrub_metric_attrs(attributes: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    if not attributes:
        return attributes
    changed = False
    clean: dict[str, Any] = {}
    for k, v in attributes.items():
        key = str(k)
        if is_sensitive_log_key(key):
            clean[key] = "[REDACTED]"
            changed = True
        elif isinstance(v, str):
            red = redact_value(v, config_tier=False)
            clean[key] = red
            if red != v:
                changed = True
        elif isinstance(v, (tuple, list)):
            seq = [
                redact_value(item, config_tier=False) if isinstance(item, str) else item
                for item in v
            ]
            out_seq: Any = tuple(seq) if isinstance(v, tuple) else seq
            clean[key] = out_seq
            if out_seq != v:
                changed = True
        else:
            clean[key] = v
    return clean if changed else attributes


def _redacting_metric_exporter(exporter: Any) -> Any:
    from opentelemetry.sdk.metrics.export import MetricExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.util.instrumentation import InstrumentationScope

    def _scrub_exemplar(ex: Any) -> Any:
        attrs = getattr(ex, "filtered_attributes", None)
        cleaned = _scrub_metric_attrs(attrs)
        return ex if cleaned is attrs else _dc_replace(ex, filtered_attributes=cleaned)

    def _scrub_point(pt: Any) -> Any:
        attrs = getattr(pt, "attributes", None)
        cleaned = _scrub_metric_attrs(attrs)
        exemplars = getattr(pt, "exemplars", ()) or ()
        if exemplars:
            new_ex = [_scrub_exemplar(ex) for ex in exemplars]
            ex_changed = any(a is not b for a, b in zip(new_ex, exemplars, strict=True))
        else:
            new_ex = exemplars
            ex_changed = False
        if cleaned is attrs and not ex_changed:
            return pt
        updates: dict[str, Any] = {}
        if cleaned is not attrs:
            updates["attributes"] = cleaned
        if ex_changed:
            updates["exemplars"] = tuple(new_ex) if isinstance(exemplars, tuple) else new_ex
        return _dc_replace(pt, **updates)

    def _scrub_metric(metric: Any) -> Any:
        data = metric.data
        pts = getattr(data, "data_points", None)
        if not pts:
            return metric
        new_pts = [_scrub_point(pt) for pt in pts]
        if all(a is b for a, b in zip(new_pts, pts, strict=True)):
            return metric
        return _dc_replace(metric, data=_dc_replace(data, data_points=new_pts))

    def _scrub_scope(sm: Any) -> Any:
        scope = getattr(sm, "scope", None)
        scope_attrs = getattr(scope, "attributes", None)
        cleaned_scope_attrs = _scrub_metric_attrs(scope_attrs)
        new_metrics = [_scrub_metric(m) for m in sm.metrics]
        metrics_changed = any(a is not b for a, b in zip(new_metrics, sm.metrics, strict=True))
        scope_changed = cleaned_scope_attrs is not scope_attrs
        if not metrics_changed and not scope_changed:
            return sm
        updates: dict[str, Any] = {}
        if metrics_changed:
            updates["metrics"] = new_metrics
        if scope_changed and scope is not None:
            updates["scope"] = InstrumentationScope(
                scope.name,
                version=scope.version,
                schema_url=scope.schema_url,
                attributes=cleaned_scope_attrs,
            )
        return _dc_replace(sm, **updates)

    def _scrub_resource(rm: Any) -> Any:
        resource = getattr(rm, "resource", None)
        res_attrs = getattr(resource, "attributes", None)
        cleaned_res_attrs = _scrub_metric_attrs(res_attrs)
        new_scopes = [_scrub_scope(sm) for sm in rm.scope_metrics]
        scopes_changed = any(a is not b for a, b in zip(new_scopes, rm.scope_metrics, strict=True))
        res_changed = cleaned_res_attrs is not res_attrs
        if not scopes_changed and not res_changed:
            return rm
        updates: dict[str, Any] = {}
        if scopes_changed:
            updates["scope_metrics"] = new_scopes
        if res_changed and resource is not None:
            updates["resource"] = Resource(
                dict(cleaned_res_attrs or {}),
                schema_url=getattr(resource, "schema_url", None),
            )
        return _dc_replace(rm, **updates)

    class _RedactingMetricExporter(MetricExporter):
        def __init__(self) -> None:
            super().__init__(
                preferred_temporality=getattr(exporter, "_preferred_temporality", None),
                preferred_aggregation=getattr(exporter, "_preferred_aggregation", None),
            )

        def export(self, metrics_data: Any, timeout_millis: float = 10_000, **kwargs: Any) -> Any:
            new_rms = [_scrub_resource(rm) for rm in metrics_data.resource_metrics]
            payload = (
                metrics_data
                if all(a is b for a, b in zip(new_rms, metrics_data.resource_metrics, strict=True))
                else _dc_replace(metrics_data, resource_metrics=new_rms)
            )
            return exporter.export(payload, timeout_millis=timeout_millis, **kwargs)

        def force_flush(self, timeout_millis: float = 10_000) -> bool:
            return exporter.force_flush(timeout_millis)

        def shutdown(self, timeout_millis: float = 30_000, **kwargs: Any) -> None:
            exporter.shutdown(timeout_millis=timeout_millis, **kwargs)

    return _RedactingMetricExporter()


def _start_traces(resource: Any) -> None:
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    provider = TracerProvider(resource=resource, shutdown_on_exit=False)
    _OWN.add(provider)
    provider.add_span_processor(BatchSpanProcessor(_redacting_span_exporter(OTLPSpanExporter())))
    trace.set_tracer_provider(provider)


def _start_metrics(resource: Any) -> None:
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader

    reader = PeriodicExportingMetricReader(_redacting_metric_exporter(OTLPMetricExporter()))
    meter_provider = MeterProvider(
        resource=resource, metric_readers=[reader], shutdown_on_exit=False
    )
    _OWN.add(meter_provider)
    metrics.set_meter_provider(meter_provider)
    started = time.monotonic()
    # Alert rules read this heartbeat: no sample means that the process sends no telemetry.
    metrics.get_meter("infra2_sdk").create_observable_gauge(
        "process.uptime",
        callbacks=[lambda _: (metrics.Observation(time.monotonic() - started),)],
        unit="s",
    )


def _start_logs(resource: Any) -> None:
    from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
    from opentelemetry.instrumentation.logging.handler import LoggingHandler
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk._logs.export import BatchLogRecordProcessor

    class _SafeHandler(LoggingHandler):
        def emit(self, record: logging.LogRecord) -> None:
            with _SCRUB_CACHE_LOCK:
                cached = _SCRUB_CACHE.get(record)
            token = _CURRENT_SCRUB.set(cached) if cached is not None else None
            try:
                super().emit(record)
            except Exception:  # noqa: BLE001 - a log call never fails its caller
                self.handleError(record)
            finally:
                if token is not None:
                    _CURRENT_SCRUB.reset(token)

    provider = LoggerProvider(resource=resource, shutdown_on_exit=False)
    _OWN.add(provider)
    provider.add_log_record_processor(_RedactingLogProcessor())
    provider.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter()))
    _logs.set_logger_provider(provider)
    logging.getLogger().addHandler(_SafeHandler(logger_provider=provider))


def _start_pipeline(identity: Mapping[str, str]) -> bool:
    """Set the global providers that the standard variables ask for. True when one exports.

    The OpenTelemetry classes read the endpoint, the headers, the sampler and the intervals
    themselves. Only a signal with the placeholder provider of the API starts: a provider
    that the application set stays, and a second call starts nothing. OpenTelemetry shuts
    the providers down when the process exits. A problem is a warning: telemetry does not
    stop a process.
    """
    with _LOCK:
        if os.environ.get("OTEL_SDK_DISABLED", "").strip().lower() == "true":
            return False
        wanted = {signal for signal in ("TRACES", "METRICS", "LOGS") if _exports(signal)}
        if not wanted:
            return False
        try:
            resources = require_optional("opentelemetry.sdk.resources", extra="telemetry")
            resource = resources.Resource.create(dict(identity))
            if "TRACES" in wanted and _is_placeholder(trace.get_tracer_provider()):
                _start_traces(resource)
            if "METRICS" in wanted and _is_placeholder(metrics.get_meter_provider()):
                _start_metrics(resource)
            if "LOGS" in wanted and _is_placeholder(_logs.get_logger_provider()):
                _start_logs(resource)
            global _exit_registered
            if not _exit_registered:
                atexit.register(_shutdown_at_exit)
                _exit_registered = True
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("OpenTelemetry did not start: %s", redact_value(exc))
            return False
        return True


def start_process(
    name: str,
    *,
    sensitive_keys: Collection[str] = (),
    declared_keys: Collection[str] = (),
    log_level: int | None = logging.INFO,
    suppress_probes: bool = False,
) -> bool:
    """Start the redaction, the JSON logs and the OpenTelemetry pipeline of a process."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name must not be blank")
    refresh_redaction(extra_sensitive_keys=sensitive_keys, extra_declared_keys=declared_keys)
    identity = process_identity(name.strip())
    configure_logging(identity, level=log_level, suppress_probes=suppress_probes)
    exporting = _start_pipeline(identity)
    if not exporting:
        _LOGGER.log(
            logging.WARNING if _is_deployed() else logging.DEBUG,
            "OpenTelemetry export is off for %s",
            identity["service.name"],
        )
    return exporting


def _is_deployed() -> bool:
    try:
        tier = resolve_tier(read_runtime_env(RuntimeEnvKey.ENVIRONMENT))
    except ValueError:
        return False
    return tier in {EnvironmentTier.PREVIEW, EnvironmentTier.STAGING, EnvironmentTier.PRODUCTION}


def _global_providers() -> tuple[Any, Any, Any]:
    return trace.get_tracer_provider(), metrics.get_meter_provider(), _logs.get_logger_provider()


def _flush_all(providers: tuple[Any, ...], timeout_millis: int) -> bool:
    ok = True
    for provider in providers:
        flush = getattr(provider, "force_flush", None)
        if callable(flush):
            try:
                ok = flush(timeout_millis) is not False and ok
            except Exception:  # noqa: BLE001
                ok = False
    return ok


def _flush_into(result: list[bool], providers: tuple[Any, ...], timeout_millis: int) -> None:
    result.append(_flush_all(providers, timeout_millis))


def flush_pipeline(timeout_seconds: float = FLUSH_SECONDS) -> bool:
    """Send the buffered spans, metrics and logs. False when they are not sent in time.

    The batch processors of OpenTelemetry do not stop a flush at its timeout: with no
    collector, each batch tries again for seconds. A daemon thread does the flush, so a
    stop waits for ``timeout_seconds`` at most. While a flush of the same providers runs, a
    second call waits for it and then flushes again, for the data that came after it.
    """
    global _flusher
    deadline = time.monotonic() + timeout_seconds
    providers = _global_providers()
    while True:
        with _FLUSH_LOCK:
            running = _flusher
            if running is None or not running[0].is_alive() or running[1] != providers:
                result: list[bool] = []
                worker = threading.Thread(
                    target=_flush_into,
                    args=(result, providers, max(1, int((deadline - time.monotonic()) * 1000))),
                    name="infra2-telemetry-flush",
                    daemon=True,
                )
                _flusher = (worker, providers)
                worker.start()
                break
        running[0].join(max(0.0, deadline - time.monotonic()))
        if running[0].is_alive():
            return False
    worker.join(max(0.0, deadline - time.monotonic()))
    return bool(result) and result[0]


def _shutdown_at_exit() -> None:
    """Shut down the providers of this module, each in its own thread. A collector that
    does not answer waits ``EXIT_SECONDS`` at most, not the 30 s of OpenTelemetry."""
    deadline = time.monotonic() + EXIT_SECONDS
    stoppers = [
        threading.Thread(target=provider.shutdown, name="infra2-telemetry-exit", daemon=True)
        for provider in _global_providers()
        if provider in _OWN
    ]
    for stopper in stoppers:
        stopper.start()
    for stopper in stoppers:
        stopper.join(max(0.0, deadline - time.monotonic()))

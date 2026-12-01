"""Internal OpenTelemetry OTLP pipeline, JSON logging, and bootstrap runtime."""

from __future__ import annotations

import atexit
import json
import logging
import math
import os
import re
import sys
import threading
import time
import uuid
from collections.abc import Collection, Mapping
from contextlib import suppress
from dataclasses import dataclass
from dataclasses import field as dc_field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit, urlunsplit
from warnings import warn

from pydantic import Field, field_validator, model_validator

from infra2_sdk._core import (
    PROBE_PATHS,
    ContractModel,
    EnvironmentTier,
    RuntimeEnvKey,
    canonicalize_preview_name,
    current_request_id,
    is_preview_alias,
    is_sensitive_log_key,
    merged_log_context,
    read_runtime_env,
    redact_value,
    refresh_redaction,
    require_optional,
    resolve_tier,
    safe_request_id,
    validate_http_url,
)

_REQUIRED_ISSUED_ATTRIBUTES: tuple[str, ...] = (
    "deployment.environment.name",
    "infra.service.id",
    "service.version",
    "infra.iac.ref",
)
_INTERVAL_MESSAGE = "export_interval_millis must be positive"
_INVALID_PERCENT_RE = re.compile(r"%(?![0-9a-fA-F]{2})")
_RATIO_SAMPLERS = frozenset({"traceidratio", "parentbased_traceidratio"})
_TRACES_SAMPLER_NAMES = (
    "always_on",
    "always_off",
    "traceidratio",
    "parentbased_always_on",
    "parentbased_always_off",
    "parentbased_traceidratio",
)
_DEFAULT_SAMPLER = "parentbased_always_on"
_DEFAULT_NOISY_LOGGERS: tuple[str, ...] = ("httpx", "httpx2", "httpcore", "botocore.credentials")

_STD_LOG_ATTRS = frozenset(logging.makeLogRecord({}).__dict__) | {
    "message",
    "asctime",
    "otelTraceID",
    "otelSpanID",
    "otelTraceSampled",
    "otelServiceName",
}

_GLOBAL_LOCK = threading.RLock()
_ACTIVE_GLOBAL: tuple[Any, OtelSettings] | None = None
_PROCESS_INSTANCE_ID = str(uuid.uuid4())


@dataclass(frozen=True, slots=True)
class RuntimeEnvironment:
    name: str
    tier: EnvironmentTier


def platform_owned_tiers() -> frozenset[EnvironmentTier]:
    return frozenset({EnvironmentTier.PREVIEW, EnvironmentTier.STAGING, EnvironmentTier.PRODUCTION})


def resolve_environment(
    environ: Mapping[str, str] | None = None, *, required: bool = False
) -> RuntimeEnvironment:
    values = os.environ if environ is None else environ
    raw = read_runtime_env(
        RuntimeEnvKey.ENVIRONMENT,
        values,
        default="" if required else EnvironmentTier.LOCAL_DEV.value,
        required=required,
    )
    github_actions = (
        str(values.get(RuntimeEnvKey.GITHUB_ACTIONS.value, "")).strip().lower() == "true"
    )
    tier = resolve_tier(raw, github_actions=github_actions)
    canonical_name = canonicalize_preview_name(raw.strip().lower())
    name = (
        canonical_name
        if tier is EnvironmentTier.PREVIEW and canonical_name != "preview"
        else tier.value
    )
    return RuntimeEnvironment(name=name, tier=tier)


def _json_safe(val: Any) -> Any:
    if isinstance(val, float) and not math.isfinite(val):
        return str(val)
    if isinstance(val, Mapping):
        return {str(k): _json_safe(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_json_safe(x) for x in val]
    return val


def scrub_log_value(val: Any, key: str | None = None) -> Any:
    if key and is_sensitive_log_key(key):
        return "[REDACTED]"
    if val is None or isinstance(val, (bool, int)):
        return val
    if isinstance(val, float):
        return val if math.isfinite(val) else str(val)
    if isinstance(val, str):
        return redact_value(val)
    if isinstance(val, Mapping):
        return {str(k): scrub_log_value(v, str(k)) for k, v in val.items()}
    if isinstance(val, list):
        return [scrub_log_value(x) for x in val]
    if isinstance(val, tuple):
        return tuple(scrub_log_value(x) for x in val)
    try:
        return redact_value(str(val))
    except Exception as exc:  # noqa: BLE001
        return f"<unformattable {type(val).__name__}: {type(exc).__name__}>"


def _scrub_context_extras(extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
    ctx = merged_log_context()
    merged = ctx | dict(extra or {})
    out = {str(k): scrub_log_value(v, str(k)) for k, v in merged.items()}
    if rid := current_request_id():
        out["request_id"] = rid
    elif "request_id" in out:
        out["request_id"] = safe_request_id(out["request_id"])
    return out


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

        try:
            raw_msg = record.getMessage()
        except Exception as exc:  # noqa: BLE001
            raw_msg = f"{record.msg!r} (format error: {type(exc).__name__})"

        ctx = _scrub_context_extras(
            {k: v for k, v in record.__dict__.items() if k not in _STD_LOG_ATTRS}
        )
        out: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": scrub_log_value(raw_msg),
            "trace_id": tid_s,
            "span_id": sid_s,
            "request_id": ctx.get("request_id"),
            **self._identity,
        }
        for k, v in ctx.items():
            if k not in out:
                out[k] = v
        if record.exc_info:
            out["exception"] = scrub_log_value(self.formatException(record.exc_info))
        if record.stack_info:
            out["stack_info"] = scrub_log_value(self.formatStack(record.stack_info))
        return json.dumps(_json_safe(out), separators=(",", ":"), allow_nan=False, default=str)


def configure_logging(
    *,
    level: int | None = logging.INFO,
    service_name: str = "",
    environment: str = "local_dev",
    service_version: str = "unknown",
    probe_paths: Collection[str] = PROBE_PATHS,
    suppress_probes: bool = True,
    clear_root_handlers: bool = False,
) -> None:
    if level is not None:
        root = logging.getLogger()
        active_otlp_handler = (
            _ACTIVE_GLOBAL[0].logging_handler if _ACTIVE_GLOBAL is not None else None
        )
        if clear_root_handlers:
            for h in list(root.handlers):
                if h is not active_otlp_handler:
                    root.removeHandler(h)
        ident = {
            "service.name": service_name or "unknown_service",
            "deployment.environment.name": environment,
            "service.version": service_version,
        }
        existing = [h for h in root.handlers if isinstance(h.formatter, JsonLogFormatter)]
        if existing:
            for h in existing:
                assert isinstance(h.formatter, JsonLogFormatter)
                h.formatter._identity = dict(ident)
        else:
            for h in list(root.handlers):
                if isinstance(h, logging.StreamHandler) and not isinstance(
                    h.formatter, JsonLogFormatter
                ):
                    root.removeHandler(h)
            handler = logging.StreamHandler(sys.stdout)
            handler.setFormatter(JsonLogFormatter(ident))
            root.addHandler(handler)
        root.setLevel(level)
        for noisy in _DEFAULT_NOISY_LOGGERS:
            logging.getLogger(noisy).setLevel(max(level, logging.WARNING))
    if suppress_probes:
        access = logging.getLogger("uvicorn.access")
        paths = frozenset(probe_paths)
        existing_filter = next(
            (f for f in access.filters if getattr(f, "_infra2_probe_filter", False)),
            None,
        )
        if existing_filter is not None:
            existing_filter._paths = paths  # type: ignore[attr-defined]
        else:

            class _AccessFilter(logging.Filter):
                _infra2_probe_filter = True

                def __init__(self, target_paths: frozenset[str]) -> None:
                    super().__init__()
                    self._paths = target_paths

                def filter(self, record: logging.LogRecord) -> bool:
                    if isinstance(record.args, tuple) and len(record.args) >= 3:
                        raw_path = str(record.args[2]).split("?", 1)[0]
                        if raw_path in self._paths:
                            return False
                    msg = record.getMessage()
                    return not any(
                        f" {p} " in msg or f" {p}?" in msg or f' "{p} ' in msg for p in self._paths
                    )

            access.addFilter(_AccessFilter(paths))


def _parse_key_value_csv(value: str, *, env_name: str, allow_empty_value: bool) -> dict[str, str]:
    if not value.strip():
        return {}
    parsed: dict[str, str] = {}
    for item in value.split(","):
        if "=" not in item:
            raise ValueError(f"{env_name} entries must use key=value")
        ek, raw = (part.strip() for part in item.split("=", 1))
        if _INVALID_PERCENT_RE.search(ek) or _INVALID_PERCENT_RE.search(raw):
            raise ValueError(f"{env_name} contains an invalid percent escape")
        try:
            from urllib.parse import unquote_to_bytes

            key = unquote_to_bytes(ek).decode("utf-8")
            decoded = unquote_to_bytes(raw).decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError(f"{env_name} contains invalid UTF-8") from None
        if not key or (not allow_empty_value and not decoded):
            raise ValueError(f"{env_name} entries must be non-empty")
        if key in parsed:
            raise ValueError(f"{env_name} repeats {key!r}")
        parsed[key] = decoded
    return parsed


def _parse_resource_attributes(value: str) -> dict[str, str]:
    return _parse_key_value_csv(value, env_name="OTEL_RESOURCE_ATTRIBUTES", allow_empty_value=False)


def _parse_otlp_headers(value: str) -> dict[str, str]:
    return _parse_key_value_csv(
        value, env_name="OTEL_EXPORTER_OTLP_HEADERS", allow_empty_value=True
    )


def _parse_otel_boolean(value: str | None, *, default: bool = False) -> bool:
    if value is None or not value.strip():
        return default
    norm = value.strip().lower()
    if norm == "true":
        return True
    if norm == "false":
        return False
    raise ValueError("OpenTelemetry boolean environment variables must be true or false")


def _parse_traces_sampler(name: str | None, arg: str | None = None) -> tuple[str, float | None]:
    norm = (name or "").strip().lower()
    if not norm:
        return _DEFAULT_SAMPLER, None
    if norm not in _TRACES_SAMPLER_NAMES:
        expected = ", ".join(_TRACES_SAMPLER_NAMES)
        raise ValueError(f"unsupported OTEL_TRACES_SAMPLER {norm!r}; expected one of {expected}")
    if norm not in _RATIO_SAMPLERS:
        return norm, None
    raw = (arg or "").strip()
    if not raw:
        return norm, 1.0
    try:
        ratio = float(raw)
    except ValueError:
        raise ValueError("OTEL_TRACES_SAMPLER_ARG must be a number between 0 and 1") from None
    if not math.isfinite(ratio) or not 0.0 <= ratio <= 1.0:
        raise ValueError("OTEL_TRACES_SAMPLER_ARG must be a number between 0 and 1")
    return norm, ratio


def _normalize_deployment_env(value: str, tier: Any) -> str:
    resolved = resolve_tier(tier)
    cleaned = value.strip().lower()
    if not cleaned:
        return resolved.value
    if resolved is EnvironmentTier.PREVIEW:
        if cleaned == EnvironmentTier.PREVIEW.value or is_preview_alias(cleaned):
            return canonicalize_preview_name(cleaned)
        raise ValueError("deployment_environment disagrees with environment tier")
    if resolve_tier(cleaned) is not resolved:
        raise ValueError("deployment_environment disagrees with environment tier")
    return resolved.value


def _strict_or_warn(fn: Any, *, fallback: Any, strict: bool, prefix: str) -> Any:
    try:
        return fn()
    except ValueError as exc:
        if strict:
            raise ValueError(f"{prefix}: {exc}" if prefix else str(exc)) from exc
        warn(f"{prefix}: {exc}" if prefix else str(exc), RuntimeWarning, stacklevel=3)
        return fallback


class OtelSettings(ContractModel):
    """Explicit OpenTelemetry exporter, resource identity, and sampling configuration."""

    service_name: str
    endpoint: str | None = None
    headers: dict[str, str] = Field(default_factory=dict, repr=False)
    service_version: str = "unknown"
    environment: str = "local_dev"
    deployment_environment: str = ""
    instance_id: str = ""
    resource_attributes: dict[str, str] = Field(default_factory=dict)
    enabled: bool = True
    export_interval_millis: int = 60_000
    traces_sampler: str = ""
    traces_sampler_arg: str = ""
    sdk_disabled: bool = False
    suppress_probe_telemetry: bool = False

    @field_validator("export_interval_millis")
    @classmethod
    def _positive_interval(cls, v: int) -> int:
        if v <= 0:
            raise ValueError(_INTERVAL_MESSAGE)
        return v

    @model_validator(mode="after")
    def _normalize_settings(self) -> OtelSettings:
        svc = self.service_name.strip()
        if not svc:
            raise ValueError("service_name is required")
        object.__setattr__(self, "service_name", svc)
        object.__setattr__(self, "service_version", self.service_version.strip() or "unknown")
        object.__setattr__(self, "instance_id", self.instance_id.strip())
        ep = (
            self.endpoint.strip()
            if isinstance(self.endpoint, str) and self.endpoint.strip()
            else None
        )
        object.__setattr__(self, "endpoint", ep)
        if self.sdk_disabled:
            object.__setattr__(self, "enabled", False)
        tier = resolve_tier(self.environment)
        object.__setattr__(self, "environment", tier.value)
        dep_env = _normalize_deployment_env(self.deployment_environment, tier)
        object.__setattr__(self, "deployment_environment", dep_env)
        if self.enabled and not ep:
            raise ValueError("enabled telemetry requires an OTLP HTTP endpoint")
        if ep:
            validate_http_url(ep, label="OTLP endpoint", allow_fragment=False)
        sampler, _ = _parse_traces_sampler(self.traces_sampler, self.traces_sampler_arg)
        object.__setattr__(self, "traces_sampler", sampler if self.traces_sampler.strip() else "")
        object.__setattr__(self, "traces_sampler_arg", self.traces_sampler_arg.strip())
        if any(
            not str(k).strip() or not str(v).strip() for k, v in self.resource_attributes.items()
        ):
            raise ValueError("resource attributes must have non-empty string keys and values")
        return self

    def resolved_resource_attributes(self) -> dict[str, str]:
        attrs = {
            **self.resource_attributes,
            "service.name": self.service_name,
            "service.version": self.service_version,
            "deployment.environment.name": self.deployment_environment,
        }
        if self.instance_id:
            attrs["service.instance.id"] = self.instance_id
        return attrs

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
        *,
        default_service_name: str | None = None,
        default_instance_id: str | None = None,
        strict: bool = True,
        suppress_probe_telemetry: bool = False,
    ) -> OtelSettings:
        values = os.environ if environ is None else environ
        env_raw = read_runtime_env(RuntimeEnvKey.ENVIRONMENT, values)
        github_actions = (
            str(values.get(RuntimeEnvKey.GITHUB_ACTIONS.value, "")).strip().lower() == "true"
        )
        rt = resolve_environment(values, required=False)

        raw_attrs = read_runtime_env(RuntimeEnvKey.OTEL_RESOURCE_ATTRIBUTES, values)
        attrs = _strict_or_warn(
            lambda: _parse_resource_attributes(raw_attrs),
            fallback={},
            strict=strict,
            prefix="invalid OTEL_RESOURCE_ATTRIBUTES",
        )
        for k in ("service.name", "service.version", "service.instance.id"):
            if k in attrs:
                if attrs[k].strip():
                    attrs[k] = attrs[k].strip()
                else:
                    del attrs[k]
        dep_env = attrs.get("deployment.environment.name", "").strip() or None

        if dep_env:
            try:
                inferred = resolve_tier(dep_env, github_actions=github_actions)
            except ValueError as exc:
                raise ValueError(
                    f"invalid deployment.environment.name {dep_env!r}: {exc}"
                ) from None
            dep_env = _normalize_deployment_env(dep_env, inferred)
            if (
                env_raw
                and rt.tier is not inferred
                and not (rt.tier is EnvironmentTier.STAGING and inferred is EnvironmentTier.PREVIEW)
            ):
                raise ValueError("deployment_environment disagrees with environment tier")
            rt = RuntimeEnvironment(name=dep_env, tier=inferred)

        endpoint = read_runtime_env(RuntimeEnvKey.OTEL_EXPORTER_OTLP_ENDPOINT, values) or None
        raw_headers = read_runtime_env(RuntimeEnvKey.OTEL_EXPORTER_OTLP_HEADERS, values)
        headers = _strict_or_warn(
            lambda: _parse_otlp_headers(raw_headers),
            fallback={},
            strict=strict,
            prefix="invalid OTEL_EXPORTER_OTLP_HEADERS",
        )
        disabled = _strict_or_warn(
            lambda: _parse_otel_boolean(values.get(RuntimeEnvKey.OTEL_SDK_DISABLED.value)),
            fallback=False,
            strict=strict,
            prefix="invalid OTEL_SDK_DISABLED",
        )
        eff_ep = None if disabled else endpoint

        if eff_ep and not env_raw and not dep_env:
            _strict_or_warn(
                lambda: (_ for _ in ()).throw(
                    ValueError(
                        "ENVIRONMENT or deployment.environment.name is required when "
                        "OTEL_EXPORTER_OTLP_ENDPOINT is set"
                    )
                ),
                fallback=None,
                strict=strict,
                prefix="",
            )

        enforce_identity = rt.tier in platform_owned_tiers()
        if enforce_identity and eff_ep:
            missing: list[str] = []
            if not read_runtime_env(RuntimeEnvKey.OTEL_SERVICE_NAME, values):
                missing.append(RuntimeEnvKey.OTEL_SERVICE_NAME.value)
            for attr_key in _REQUIRED_ISSUED_ATTRIBUTES:
                has_attr = bool(attrs.get(attr_key, "").strip())
                if attr_key == "service.version":
                    has_attr = has_attr or bool(
                        read_runtime_env(RuntimeEnvKey.SERVICE_VERSION, values)
                    )
                if not has_attr:
                    missing.append(attr_key)
            if missing:
                raise ValueError(
                    "telemetry requires issued identity attributes when OTLP endpoint is set; "
                    f"missing: {', '.join(missing)}"
                )

        service_name = (
            read_runtime_env(RuntimeEnvKey.OTEL_SERVICE_NAME, values)
            or attrs.get("service.name")
            or default_service_name
            or "unknown_service"
        )
        service_version = (
            read_runtime_env(RuntimeEnvKey.SERVICE_VERSION, values)
            or attrs.get("service.version")
            or "unknown"
        )
        instance_id = attrs.get("service.instance.id", "") or (default_instance_id or "").strip()

        s_name = str(values.get(RuntimeEnvKey.OTEL_TRACES_SAMPLER.value) or "").strip()
        s_arg = str(values.get(RuntimeEnvKey.OTEL_TRACES_SAMPLER_ARG.value) or "").strip()
        s_name, s_arg = _strict_or_warn(
            lambda: (_parse_traces_sampler(s_name, s_arg), (s_name, s_arg))[1],
            fallback=("", ""),
            strict=strict,
            prefix="invalid OTEL_TRACES_SAMPLER",
        )

        raw_interval = str(
            values.get(RuntimeEnvKey.OTEL_METRIC_EXPORT_INTERVAL.value) or ""
        ).strip()
        interval = 60_000
        if raw_interval:

            def _parse_int() -> int:
                val = int(raw_interval)
                if val <= 0:
                    raise ValueError(_INTERVAL_MESSAGE)
                return val

            interval = _strict_or_warn(
                _parse_int,
                fallback=60_000,
                strict=strict,
                prefix="invalid OTEL_METRIC_EXPORT_INTERVAL",
            )

        return cls(
            service_name=service_name,
            endpoint=eff_ep,
            headers=headers,
            service_version=service_version,
            environment=rt.tier.value,
            deployment_environment=dep_env or rt.name,
            instance_id=instance_id,
            resource_attributes=attrs,
            enabled=bool(eff_ep),
            export_interval_millis=interval,
            traces_sampler=s_name,
            traces_sampler_arg=s_arg,
            sdk_disabled=disabled,
            suppress_probe_telemetry=suppress_probe_telemetry,
        )


@dataclass(slots=True)
class TelemetryProviders:
    """Active OpenTelemetry trace, metric, and log providers with lifecycle controls."""

    tracer_provider: Any | None = None
    meter_provider: Any | None = None
    logger_provider: Any | None = None
    logging_instrumentor: Any | None = None
    logging_handler: logging.Handler | None = None
    _closed: bool = dc_field(default=False, init=False, repr=False)

    def force_flush(self, timeout_millis: int = 30_000) -> bool:
        """Flush buffered spans, metrics, and logs across all attached providers."""
        ok = True
        for provider in (self.tracer_provider, self.meter_provider, self.logger_provider):
            flush = getattr(provider, "force_flush", None)
            if callable(flush):
                try:
                    if flush(timeout_millis) is False:
                        ok = False
                except Exception:  # noqa: BLE001
                    ok = False
        return ok

    def shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        with suppress(Exception):
            atexit.unregister(self.shutdown)
        clear_active_global(self)
        if self.logging_handler is not None:
            with suppress(Exception):
                logging.getLogger().removeHandler(self.logging_handler)
            self.logging_handler = None
        if self.logging_instrumentor is not None:
            with suppress(Exception):
                self.logging_instrumentor.uninstrument()
        for provider in (self.logger_provider, self.meter_provider, self.tracer_provider):
            if provider is not None:
                with suppress(Exception):
                    provider.shutdown()
        for mod_name, set_attr, val_attr, own in (
            (
                "opentelemetry.trace",
                "_TRACER_PROVIDER_SET_ONCE",
                "_TRACER_PROVIDER",
                self.tracer_provider,
            ),
            (
                "opentelemetry.metrics._internal",
                "_METER_PROVIDER_SET_ONCE",
                "_METER_PROVIDER",
                self.meter_provider,
            ),
            (
                "opentelemetry._logs._internal",
                "_LOGGER_PROVIDER_SET_ONCE",
                "_LOGGER_PROVIDER",
                self.logger_provider,
            ),
        ):
            if (
                own is not None
                and (mod := sys.modules.get(mod_name)) is not None
                and getattr(mod, val_attr, None) is own
                and (once := getattr(mod, set_attr, None)) is not None
            ):
                once._done = False
                setattr(mod, val_attr, None)


def clear_active_global(providers: Any) -> None:
    global _ACTIVE_GLOBAL
    with _GLOBAL_LOCK:
        if _ACTIVE_GLOBAL is not None and _ACTIVE_GLOBAL[0] is providers:
            _ACTIVE_GLOBAL = None


class _RedactingLogRecordProcessor:
    def on_emit(self, record: Any) -> None:
        try:
            rec = getattr(record, "log_record", record)
            if rec.body is not None:
                rec.body = scrub_log_value(rec.body)
            scrubbed_attrs = _scrub_context_extras(rec.attributes or {})
            if scrubbed_attrs:
                rec.attributes = scrubbed_attrs
        except Exception:  # noqa: BLE001
            return

    def enabled(self, *_: Any, **__: Any) -> bool:
        return True

    def shutdown(self) -> None:
        pass

    def force_flush(self, _t: int = 30_000) -> bool:
        return True


def _ot(module: str) -> Any:
    return require_optional(f"opentelemetry.{module}", extra="telemetry")


def signal_endpoint(base_endpoint: str | None, signal: str) -> str:
    """Derive the OTLP/HTTP per-signal URL while preserving query parameters."""
    if not isinstance(base_endpoint, str) or not base_endpoint.strip():
        raise ValueError("OTLP endpoint is required")
    validate_http_url(base_endpoint.strip(), label="OTLP endpoint", allow_fragment=False)
    ep = urlsplit(base_endpoint.strip())
    cleaned = ep.path.rstrip("/")
    for known in ("traces", "metrics", "logs"):
        if cleaned.endswith(suffix := f"/v1/{known}"):
            cleaned = cleaned[: -len(suffix)]
            break
    return urlunsplit((ep.scheme, ep.netloc, f"{cleaned}/v1/{signal}", ep.query, ""))


def _is_probe_span(name: str, attributes: Mapping[str, Any] | None) -> bool:
    if any(name == p or name.endswith(f" {p}") or name.startswith(f"{p} ") for p in PROBE_PATHS):
        return True
    return bool(
        attributes
        and any(
            isinstance(v := attributes.get(k), str) and v.split("?", 1)[0] in PROBE_PATHS
            for k in ("url.path", "http.target", "http.route")
        )
    )


def _build_sampler(sampling: Any, settings: OtelSettings) -> Any:
    name, ratio = _parse_traces_sampler(settings.traces_sampler, settings.traces_sampler_arg)
    root = {"always_on": sampling.ALWAYS_ON, "always_off": sampling.ALWAYS_OFF}.get(
        name.removeprefix("parentbased_")
    ) or sampling.TraceIdRatioBased(ratio)
    delegate = sampling.ParentBased(root) if name.startswith("parentbased_") else root
    if not settings.suppress_probe_telemetry:
        return delegate

    class _DropProbeSampler(sampling.Sampler):  # type: ignore[misc]
        def should_sample(
            self,
            parent_context: Any,
            trace_id: int,
            span_name: str,
            kind: Any = None,
            attributes: Any = None,
            links: Any = None,
            trace_state: Any = None,
        ) -> Any:
            if _is_probe_span(span_name, attributes):
                return sampling.SamplingResult(sampling.Decision.DROP, {}, trace_state)
            return delegate.should_sample(
                parent_context, trace_id, span_name, kind, attributes, links, trace_state
            )

        def get_description(self) -> str:
            return f"DropProbeSampler({delegate.get_description()})"

    return _DropProbeSampler()


def _isolated_exporter(exporter: Any, explicit_headers: Mapping[str, str]) -> Any:
    """Prevent OTel exporter env fallback when Telemetry runs with isolated settings."""
    client = getattr(exporter, "_client", None)
    hdrs = getattr(client, "_headers", None)
    if isinstance(hdrs, dict):
        allowed = {"content-type", "content-encoding"} | {k.lower() for k in explicit_headers}
        client._headers = {k: v for k, v in hdrs.items() if k.lower() in allowed}
    return exporter


def _build_providers(
    settings: OtelSettings, *, set_global: bool, capture_logs: bool
) -> tuple[TelemetryProviders, list[str]]:
    trace_api, metrics_api, logs_api = _ot("trace"), _ot("metrics"), _ot("_logs")
    inst_mod = _ot("instrumentation.logging") if set_global else None
    handler_cls = (
        _ot("instrumentation.logging.handler").LoggingHandler
        if (set_global and capture_logs)
        else None
    )
    res = _ot("sdk.resources").Resource(settings.resolved_resource_attributes())
    exporter_headers = dict(settings.headers) if settings.headers else None
    tp = _ot("sdk.trace").TracerProvider(
        resource=res, sampler=_build_sampler(_ot("sdk.trace.sampling"), settings)
    )
    tp.add_span_processor(
        _ot("sdk.trace.export").BatchSpanProcessor(
            _isolated_exporter(
                _ot("exporter.otlp.proto.http.trace_exporter").OTLPSpanExporter(
                    endpoint=signal_endpoint(settings.endpoint, "traces"),
                    headers=exporter_headers,
                ),
                settings.headers,
            )
        )
    )
    mp = _ot("sdk.metrics").MeterProvider(
        resource=res,
        metric_readers=[
            _ot("sdk.metrics.export").PeriodicExportingMetricReader(
                _isolated_exporter(
                    _ot("exporter.otlp.proto.http.metric_exporter").OTLPMetricExporter(
                        endpoint=signal_endpoint(settings.endpoint, "metrics"),
                        headers=exporter_headers,
                    ),
                    settings.headers,
                ),
                export_interval_millis=settings.export_interval_millis,
            )
        ],
    )
    started = time.monotonic()
    mp.get_meter("infra2_sdk").create_observable_gauge(
        "process.uptime",
        callbacks=[lambda _: (metrics_api.Observation(time.monotonic() - started),)],
        unit="s",
    )
    lp = _ot("sdk._logs").LoggerProvider(resource=res)
    lp.add_log_record_processor(_RedactingLogRecordProcessor())
    lp.add_log_record_processor(
        _ot("sdk._logs.export").BatchLogRecordProcessor(
            _isolated_exporter(
                _ot("exporter.otlp.proto.http._log_exporter").OTLPLogExporter(
                    endpoint=signal_endpoint(settings.endpoint, "logs"),
                    headers=exporter_headers,
                ),
                settings.headers,
            )
        )
    )
    providers = TelemetryProviders(tp, mp, lp)
    if not set_global:
        return providers, []
    try:
        trace_api.set_tracer_provider(tp)
        metrics_api.set_meter_provider(mp)
        logs_api.set_logger_provider(lp)
        not_installed = [
            sig
            for sig, ok in (
                ("tracer", trace_api.get_tracer_provider() is tp),
                ("meter", metrics_api.get_meter_provider() is mp),
                ("logger", logs_api.get_logger_provider() is lp),
            )
            if not ok
        ]
        assert inst_mod is not None
        inst = inst_mod.LoggingInstrumentor()
        inst.instrument(
            tracer_provider=tp, inject_trace_context=True, enable_log_auto_instrumentation=False
        )
        providers.logging_instrumentor = inst
        if handler_cls is not None:

            class _SafeOtlpLoggingHandler(handler_cls):  # type: ignore[misc]
                def emit(self, record: logging.LogRecord) -> None:
                    try:
                        super().emit(record)
                    except Exception:  # noqa: BLE001
                        self.handleError(record)

            handler = _SafeOtlpLoggingHandler(level=logging.NOTSET, logger_provider=lp)
            logging.getLogger().addHandler(handler)
            providers.logging_handler = handler
    except Exception:
        providers.shutdown()
        raise
    return providers, not_installed


def configure_telemetry(
    settings: OtelSettings,
    *,
    set_global: bool = False,
    capture_logs: bool = True,
) -> TelemetryProviders:
    """Create (and optionally install) OpenTelemetry trace, metric, and log providers."""
    global _ACTIVE_GLOBAL
    if not settings.enabled or settings.sdk_disabled:
        return TelemetryProviders()
    with _GLOBAL_LOCK:
        if set_global and _ACTIVE_GLOBAL is not None:
            active, active_settings = _ACTIVE_GLOBAL
            if active_settings != settings:
                warn(
                    "telemetry is already configured globally; ignoring the new settings",
                    RuntimeWarning,
                    stacklevel=2,
                )
            return active
        providers, not_installed = _build_providers(
            settings, set_global=set_global, capture_logs=capture_logs
        )
        if set_global:
            _ACTIVE_GLOBAL = (providers, settings)
    if not_installed:
        warn(
            f"the global {', '.join(not_installed)} provider was already set and stays in "
            "place; this call's provider is not global",
            RuntimeWarning,
            stacklevel=2,
        )
    return providers


def bootstrap_telemetry(
    name: str,
    *,
    environ: Mapping[str, str] | None = None,
    strict_otel: bool = True,
    suppress_probes: bool = False,
    log_level: int | None = logging.INFO,
    clear_root_handlers: bool = False,
    extra_sensitive_keys: Collection[str] = (),
    logger: logging.Logger | None = None,
    strict_hint: str = "",
    default_instance_id: str | None = None,
) -> tuple[OtelSettings | None, OtelSettings | None, str, dict[str, str]]:
    """Build init redaction snapshot, parse OtelSettings, configure logging, return metadata."""
    values = os.environ if environ is None else environ
    refresh_redaction(values, extra_sensitive_keys=extra_sensitive_keys)

    parsed_settings: OtelSettings | None = None
    active_settings: OtelSettings | None = None
    try:
        fallback_rt = resolve_environment(values, required=False)
    except ValueError:
        fallback_rt = RuntimeEnvironment(
            name=EnvironmentTier.LOCAL_DEV.value, tier=EnvironmentTier.LOCAL_DEV
        )
    tier = fallback_rt.tier.value
    dep_env_fallback = fallback_rt.name

    try:
        parsed_settings = OtelSettings.from_env(
            values,
            strict=strict_otel,
            default_service_name=name,
            default_instance_id=default_instance_id,
            suppress_probe_telemetry=suppress_probes,
        )
        tier = parsed_settings.environment
        if parsed_settings.endpoint and not parsed_settings.sdk_disabled:
            active_settings = parsed_settings
        elif logger is not None:
            deployed = EnvironmentTier(tier) in platform_owned_tiers()
            logger.log(
                logging.WARNING if deployed else logging.DEBUG,
                "%s is not set or disabled; OpenTelemetry export is off",
                RuntimeEnvKey.OTEL_EXPORTER_OTLP_ENDPOINT.value,
            )
    except Exception as exc:  # noqa: BLE001
        if strict_otel:
            if strict_hint and isinstance(exc, ValueError):
                raise ValueError(f"{exc}; {strict_hint}") from exc
            raise
        if logger is not None:
            logger.warning("Could not initialize OpenTelemetry: %s", exc)
        else:
            warn(str(exc), RuntimeWarning, stacklevel=2)

    sha = read_runtime_env(RuntimeEnvKey.GIT_COMMIT_SHA, values) or "unknown"
    otel_ver = (
        parsed_settings.service_version
        if parsed_settings is not None
        else (read_runtime_env(RuntimeEnvKey.SERVICE_VERSION, values) or "unknown")
    )
    release_ver = otel_ver if otel_ver and otel_ver != "unknown" else sha
    release_info: dict[str, str] = {"version": release_ver, "git_sha": sha}
    for key, rkey in (
        ("configuration_sha256", RuntimeEnvKey.CONFIGURATION_SHA256),
        ("image_digest", RuntimeEnvKey.IMAGE_DIGEST),
        ("release_id", RuntimeEnvKey.RELEASE_ID),
    ):
        if val := read_runtime_env(rkey, values):
            release_info[key] = val
    configure_logging(
        level=log_level,
        service_name=parsed_settings.service_name if parsed_settings else name,
        environment=parsed_settings.deployment_environment if parsed_settings else dep_env_fallback,
        service_version=otel_ver,
        suppress_probes=suppress_probes,
        clear_root_handlers=clear_root_handlers,
    )
    return parsed_settings, active_settings, tier, release_info

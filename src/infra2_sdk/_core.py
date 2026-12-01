"""Internal primitives shared across infra2_sdk modules (strict DAG root)."""

from __future__ import annotations

import atexit
import functools
import hashlib
import importlib
import json
import logging
import math
import os
import re
import sys
import threading
import time
import uuid
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version
from importlib.resources import files as _resource_files
from types import MappingProxyType, ModuleType
from typing import Any, Self
from urllib.parse import parse_qsl, unquote, unquote_to_bytes, urlencode, urlsplit, urlunsplit
from warnings import warn

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_UNDERSCORE_PREVIEW_RE = re.compile(
    r"\A(?P<prefix>branch|pr|commit|tag)_(?P<rest>[a-z0-9][a-z0-9._-]*)\Z"
)

_SENSITIVE_WORD_STEMS = (
    r"secret|token|password|passwd|apikey|api[_-]?key|access[_-]?key|"
    r"secret[_-]?key|private[_-]?key|credential|authorization|auth|cookie|"
    r"set[_-]?cookie|dsn|webhook|signature|sig"
)
_SECRET_ENV_RE = re.compile(
    r"(?:^|_)(?:SECRET|TOKEN|PASSWORD|PASSWD|KEY|AUTH|CREDENTIAL|COOKIE|WEBHOOK|DSN)(?:_URL)?$",
    re.I,
)
_EMAIL_RE = re.compile(r"\b[\w.%+-]+@[\w.-]+\.[A-Za-z]{2,}\b")
_SECRET_VAL_RE = re.compile(
    r"(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+"
    r"|eyJ[\w-]{8,}\.[\w-]+\.[\w-]*"
    r"|(?:gh[opusr]_|github_pat_|sk-|ops_|op_)[\w-]{8,}"
    r"|AKIA[0-9A-Z]{16}",
    re.I,
)
_SECRET_KV_RE = re.compile(
    r"""(["']?(?:[A-Za-z0-9_.-]+[_-])?(?:api[_-]?key|apikey|access[_-]?token|auth[_-]?token|refresh[_-]?token|secret[_-]?key|private[_-]?key|authorization|cookie|dsn|token|secret|password|passwd|credential)["']?\s*[=:]\s*)(?:"([^"\\]*(?:\\.[^"\\]*)*)"|'([^'\\]*(?:\\.[^'\\]*)*)'|([^\s,;'"&)}\]]+))""",
    re.I,
)
_INLINE_CRED_URL_RE = re.compile(
    r"(?:https?|postgres(?:ql)?(?:\+[a-z0-9_]+)?|rediss?|amqps?|mysql|mongodb(?:\+srv)?|sftp|ftp|wss?)://[^\s'\"<>()]+",
    re.I,
)
_SENSITIVE_QUERY_RE = re.compile(
    r"(?:^|[_-])(?:api[_-]?key|apikey|awsaccesskeyid|key|token|access[_-]?token|secret|password|auth|code|sig|signature|credential)s?$",
    re.I,
)
_SENSITIVE_HEADER_NAMES = frozenset({"openai-organization", "openai-project"})
_SENSITIVE_HEADER_RE = re.compile(r"(?:secret|token|key|password|auth|cookie|credential)", re.I)

SECRET_LOG_KEY_RE = re.compile(
    rf"^(?:.*[_-])?(?:{_SENSITIVE_WORD_STEMS}|database_url|redis_url|set-cookie)$|"
    r"^(?:raw_prompt|raw_response|response_body|error_body)$",
    re.I,
)

PROBE_PATHS: frozenset[str] = frozenset({"/livez", "/readyz", "/health", "/api/health"})
_REQUIRED_ISSUED_ATTRIBUTES: tuple[str, ...] = (
    "deployment.environment.name",
    "infra.service.id",
    "service.version",
    "infra.iac.ref",
)
_INTERVAL_MESSAGE = "export_interval_millis must be positive"
_INVALID_PERCENT_RE = re.compile(r"%(?![0-9a-fA-F]{2})")
_REQUEST_ID_SAFE_RE = re.compile(r"^[A-Za-z0-9._:/@-]{1,128}$")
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

_EXPLICIT_SECRET_MIN_LEN = 4
_HEURISTIC_SECRET_MIN_LEN = 8

REQUEST_ID_VAR: ContextVar[str | None] = ContextVar("infra2_request_id", default=None)
LOG_CONTEXT_VAR: ContextVar[Mapping[str, Any] | None] = ContextVar("infra2_log_ctx", default=None)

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

_REDACTION_LOCK = threading.Lock()
_REGISTERED_SENSITIVE_KEYS: set[str] = set()
_REDACTION_SNAPSHOT: tuple[str, ...] | None = None


class EnvironmentTier(StrEnum):
    LOCAL_DEV = "local_dev"
    LOCAL_TEST = "local_test"
    GITHUB_CI = "github_ci"
    PREVIEW = "preview"
    STAGING = "staging"
    PRODUCTION = "production"


class RuntimeEnvKey(StrEnum):
    PORT = "PORT"
    ENVIRONMENT = "ENVIRONMENT"
    SERVICE_VERSION = "SERVICE_VERSION"
    GIT_COMMIT_SHA = "GIT_COMMIT_SHA"
    IMAGE_DIGEST = "IMAGE_DIGEST"
    CONFIGURATION_SHA256 = "CONFIGURATION_SHA256"
    RELEASE_ID = "RELEASE_ID"
    GITHUB_ACTIONS = "GITHUB_ACTIONS"
    OTEL_SERVICE_NAME = "OTEL_SERVICE_NAME"
    OTEL_EXPORTER_OTLP_ENDPOINT = "OTEL_EXPORTER_OTLP_ENDPOINT"
    OTEL_EXPORTER_OTLP_HEADERS = "OTEL_EXPORTER_OTLP_HEADERS"
    OTEL_RESOURCE_ATTRIBUTES = "OTEL_RESOURCE_ATTRIBUTES"
    OTEL_SDK_DISABLED = "OTEL_SDK_DISABLED"
    OTEL_TRACES_SAMPLER = "OTEL_TRACES_SAMPLER"
    OTEL_TRACES_SAMPLER_ARG = "OTEL_TRACES_SAMPLER_ARG"
    OTEL_METRIC_EXPORT_INTERVAL = "OTEL_METRIC_EXPORT_INTERVAL"
    DATABASE_URL = "DATABASE_URL"
    REDIS_URL = "REDIS_URL"
    S3_ENDPOINT = "S3_ENDPOINT"
    S3_BUCKET = "S3_BUCKET"
    S3_ACCESS_KEY = "S3_ACCESS_KEY"
    S3_SECRET_KEY = "S3_SECRET_KEY"
    S3_REGION = "S3_REGION"
    S3_PUBLIC_ENDPOINT = "S3_PUBLIC_ENDPOINT"
    S3_USE_PATH_STYLE = "S3_USE_PATH_STYLE"
    LLM_PROVIDER = "LLM_PROVIDER"
    LLM_BASE_URL = "LLM_BASE_URL"
    LLM_API_KEY = "LLM_API_KEY"
    LLM_LARGE_MODEL = "LLM_LARGE_MODEL"
    LLM_SMALL_MODEL = "LLM_SMALL_MODEL"
    LLM_MULTIMODAL_MODEL = "LLM_MULTIMODAL_MODEL"


_LOCAL_DEV_VALUES = frozenset({"dev", "development", "local", "local_dev"})
_LOCAL_TEST_VALUES = frozenset({"test", "testing", "ci", "local_ci", "local_test"})
_PRODUCTION_VALUES = frozenset({"prod", "production"})
_CANARY_SLOT = "canary-preview"
_PREVIEW_RE = re.compile(
    r"\A(?:canary|branch-[a-z0-9][a-z0-9._-]*|pr-[1-9][0-9]*|commit-[0-9a-f]{7,40}|tag-v[0-9]+-[0-9]+-[0-9]+)\Z"
)


def canonicalize_preview_name(cleaned: str) -> str:
    """Normalize a lowercased preview slot alias into canonical hyphenated form."""
    stripped = cleaned.removeprefix("preview/")
    if stripped == "canary_preview":
        return "canary-preview"
    match = _UNDERSCORE_PREVIEW_RE.match(stripped)
    if match is not None:
        rest = match["rest"].replace("_", "-") if match["prefix"] == "tag" else match["rest"]
        return f"{match['prefix']}-{rest}"
    return stripped


def is_preview_alias(value: str) -> bool:
    """Return True when ``value`` names a canonical or shorthand preview slot."""
    cleaned = value.strip().lower()
    if cleaned in ("pr", "canary"):
        return True
    if cleaned.startswith("preview/"):
        stripped = cleaned.removeprefix("preview/")
        if not stripped:
            return False
        alias = canonicalize_preview_name(stripped)
        return alias == _CANARY_SLOT or bool(_PREVIEW_RE.match(alias))
    alias = canonicalize_preview_name(cleaned)
    return alias == _CANARY_SLOT or bool(_PREVIEW_RE.match(alias))


def resolve_tier(value: str | EnvironmentTier, *, github_actions: bool = False) -> EnvironmentTier:
    """Resolve a raw environment string or tier enum into a canonical EnvironmentTier."""
    if isinstance(value, EnvironmentTier):
        return value
    if not isinstance(value, str):
        raise TypeError("environment must be a string or EnvironmentTier")
    cleaned = value.strip().lower()
    normalized = cleaned.replace("-", "_")
    if normalized in _LOCAL_DEV_VALUES:
        return EnvironmentTier.LOCAL_DEV
    if normalized in _LOCAL_TEST_VALUES:
        return EnvironmentTier.GITHUB_CI if github_actions else EnvironmentTier.LOCAL_TEST
    if normalized == EnvironmentTier.GITHUB_CI.value:
        return EnvironmentTier.GITHUB_CI
    if normalized == EnvironmentTier.PREVIEW.value or is_preview_alias(cleaned):
        return EnvironmentTier.PREVIEW
    if normalized == EnvironmentTier.STAGING.value:
        return EnvironmentTier.STAGING
    if normalized in _PRODUCTION_VALUES:
        return EnvironmentTier.PRODUCTION
    raise ValueError(f"unknown environment: {value!r}")


@functools.cache
def shared_env_contract() -> dict[str, Any]:
    """Lazily load ``data/shared_env.yaml`` once."""
    import yaml

    source = _resource_files("infra2_sdk").joinpath("data/shared_env.yaml")
    data = yaml.safe_load(source.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict) or not isinstance(data.get("groups"), dict):
        raise ValueError("shared_env.yaml: 'groups' must be a mapping")
    return data


@functools.cache
def shared_env_map() -> Mapping[str, Mapping[str, str | bool]]:
    """Return read-only mapping of canonical ``shared_env.yaml`` keys to group and sensitivity."""
    items: dict[str, Mapping[str, str | bool]] = {}
    for group_name, entries in shared_env_contract()["groups"].items():
        for entry in entries:
            items[str(entry["name"])] = MappingProxyType(
                {"group": str(group_name), "sensitive": bool(entry.get("sensitive", False))}
            )
    return MappingProxyType(items)


@functools.cache
def sensitive_shared_env_names() -> frozenset[str]:
    """Return the canonical sensitive environment variable names from ``shared_env.yaml``."""
    return frozenset(name for name, meta in shared_env_map().items() if meta["sensitive"])


@functools.cache
def shared_env_group_names(group: str) -> frozenset[str]:
    """Return canonical environment variable names for a ``shared_env.yaml`` group."""
    entries = shared_env_contract()["groups"].get(group) or ()
    return frozenset(str(entry["name"]) for entry in entries)


class ContractModel(BaseModel):
    """Strict, frozen base class for versioned SDK contracts and settings."""

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        populate_by_name=True,
        hide_input_in_errors=True,
    )

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n"

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Self:
        if not isinstance(raw, Mapping):
            raise ValueError(f"{cls.__name__} requires a mapping")
        return cls.model_validate(raw)


class ProbeResult(ContractModel):
    """Unified readiness probe outcome returned by storage and service checks."""

    name: str
    ok: bool
    detail: str = ""
    duration_ms: float = 0.0

    @model_validator(mode="after")
    def _validate_probe(self) -> ProbeResult:
        if not self.name.strip():
            raise ValueError("probe name is required")
        if not math.isfinite(self.duration_ms) or self.duration_ms < 0:
            raise ValueError("duration_ms must be finite and non-negative")
        return self


@functools.cache
def default_user_agent() -> str:
    """Return canonical ``infra2-sdk/<version>`` HTTP User-Agent string."""
    try:
        resolved = _pkg_version("infra2-sdk")
    except PackageNotFoundError:  # pragma: no cover
        resolved = "0.0.0"
    return f"infra2-sdk/{resolved}"


def require_optional(module: str, *, extra: str) -> ModuleType:
    """Import an optional dependency or raise a clear installation hint."""
    try:
        return importlib.import_module(module)
    except ImportError:
        raise RuntimeError(f"{module} is required; install infra2-sdk[{extra}]") from None


def load_dotted_symbol(spec: str, *, require_type: bool = False) -> Any:
    """Import ``module:attr.path`` dynamically and optionally verify it names a class."""
    module_name, sep, attr_path = spec.partition(":")
    if not sep or not module_name or not attr_path:
        raise ValueError(f"target must be 'module:attr', not {spec!r}")
    inserted = "" not in sys.path
    if inserted:
        sys.path.insert(0, "")
    try:
        obj: Any = importlib.import_module(module_name)
    finally:
        if inserted and "" in sys.path:
            sys.path.remove("")
    for part in attr_path.split("."):
        obj = getattr(obj, part)
    if require_type and not isinstance(obj, type):
        raise ValueError(f"{spec} is not a class")
    return obj


def canonical_sha256(payload: Any) -> str:
    """Return lowercase hex SHA-256 of canonical UTF-8 JSON bytes."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    return hashlib.sha256(encoded).hexdigest()


def require_contract_version(value: Any, expected: int, *, label: str) -> int:
    """Reject non-integer (including bool) or mismatched contract_version values."""
    if type(value) is not int:
        raise ValueError("contract_version must be an integer")
    if value != expected:
        raise ValueError(f"unsupported {label} {value}")
    return value


def validate_positive_float(value: float, *, label: str, allow_zero: bool = False) -> float:
    """Validate finite numeric thresholds while rejecting bools and NaN/inf."""
    if isinstance(value, bool) or not math.isfinite(value):
        raise ValueError(f"{label} must be finite")
    if allow_zero:
        if value < 0:
            raise ValueError(f"{label} must be non-negative")
    elif value <= 0:
        raise ValueError(f"{label} must be finite and positive")
    return float(value)


def parse_iso_utc(value: object) -> datetime:
    """Parse an ISO-8601 timezone-aware timestamp or datetime and normalize to UTC."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    else:
        raise ValueError("expected non-empty ISO 8601 string or datetime")
    if parsed.tzinfo is None:
        raise ValueError("timestamp must have a time zone")
    return parsed.astimezone(UTC)


def validate_http_url(value: str, *, label: str, allow_fragment: bool = True) -> None:
    """Validate an HTTP(S) URL including port bounds and no embedded credentials."""
    try:
        ep = urlsplit(value)
        host = ep.hostname
        port = ep.port
    except ValueError:
        raise ValueError(f"{label} must be a valid HTTP URL") from None
    if port is not None and port == 0:
        raise ValueError(f"{label} port must be between 1 and 65535")
    if (
        ep.scheme not in {"http", "https"}
        or not ep.netloc
        or not host
        or any(c.isspace() for c in ep.netloc)
    ):
        raise ValueError(f"{label} must use http:// or https:// with a host")
    if ep.username is not None or ep.password is not None:
        raise ValueError(f"{label} must not contain credentials")
    if not allow_fragment and ep.fragment:
        raise ValueError(f"{label} must not contain a fragment")


def normalize_postgres_dsn(dsn: str) -> str:
    """Normalize ``postgresql+<driver>://`` or ``postgres://`` DSNs into ``postgresql://``."""
    text = dsn.strip()
    if not text:
        raise ValueError("PostgreSQL DSN must not be empty")
    parsed = urlsplit(text)
    scheme = parsed.scheme.lower()
    if "+" in scheme:
        base, driver = scheme.split("+", 1)
        if not driver:
            raise ValueError(f"unsupported PostgreSQL DSN scheme {parsed.scheme!r}")
    else:
        base = scheme
    if base not in {"postgresql", "postgres"}:
        raise ValueError(f"unsupported PostgreSQL DSN scheme {parsed.scheme!r}")
    if any(c.isspace() for c in parsed.netloc):
        raise ValueError("PostgreSQL DSN netloc must not contain whitespace")
    try:
        port = parsed.port
    except ValueError:
        raise ValueError("PostgreSQL DSN port must be between 1 and 65535") from None
    if port is not None and port == 0:
        raise ValueError("PostgreSQL DSN port must be between 1 and 65535")
    has_unix_host = any(
        k.lower() == "host" and v.strip()
        for k, v in (pair.partition("=")[::2] for pair in parsed.query.split("&") if "=" in pair)
    )
    if not parsed.hostname and not has_unix_host:
        raise ValueError("PostgreSQL DSN must include a hostname")
    rebuilt = f"postgresql://{parsed.netloc}{parsed.path}"
    if parsed.query:
        rebuilt += f"?{parsed.query}"
    if parsed.fragment:
        rebuilt += f"#{parsed.fragment}"
    return rebuilt


TRANSIENT_HTTP_STATUSES: frozenset[int] = frozenset({429, 502, 503, 504})


def is_transient_http_transport_error(exc: BaseException) -> bool:
    """Return True when ``exc`` is a transient socket/httpx transport error."""
    if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        return True
    mod = type(exc).__module__
    if mod.startswith(("httpx", "httpcore")):
        if type(exc).__name__.endswith(
            ("TimeoutException", "ConnectError", "TransportError", "RemoteProtocolError")
        ):
            return True
        httpx_mod = sys.modules.get("httpx")
        transport_err = getattr(httpx_mod, "TransportError", None) if httpx_mod else None
        if transport_err is not None and isinstance(exc, transport_err):
            return True
    return False


def _extract_url_secrets(raw_url: str) -> set[str]:
    secrets: set[str] = set()
    try:
        parsed = urlsplit(raw_url.strip())
    except ValueError:
        return secrets
    if parsed.password:
        secrets.update((parsed.password, unquote(parsed.password)))
    if parsed.query:
        raw_pairs = [pair.partition("=")[::2] for pair in parsed.query.split("&") if "=" in pair]
        for rk, rv in raw_pairs:
            if _SENSITIVE_QUERY_RE.search(unquote(rk)) and rv:
                secrets.add(rv)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True):
            if _SENSITIVE_QUERY_RE.search(k) and v:
                secrets.add(v)
    return {s for s in secrets if len(s) >= _EXPLICIT_SECRET_MIN_LEN}


def _extract_header_secrets(raw_headers: str) -> set[str]:
    secrets: set[str] = set()
    for item in raw_headers.split(","):
        if "=" not in item:
            continue
        raw_key, raw_val = item.split("=", 1)
        is_sensitive_name = bool(_SENSITIVE_HEADER_RE.search(raw_key.strip()))
        for cand in (raw_val.strip(), unquote(raw_val.strip())):
            parts = cand.split(None, 1)
            has_auth_scheme = len(parts) == 2 and parts[0].lower() in {"bearer", "basic"}
            if has_auth_scheme:
                tok = parts[1].strip()
                if len(tok) >= _EXPLICIT_SECRET_MIN_LEN:
                    secrets.add(tok)
            if (is_sensitive_name or has_auth_scheme) and len(cand) >= _EXPLICIT_SECRET_MIN_LEN:
                secrets.add(cand)
    return secrets


def _collect_secret_values(
    environ: Mapping[str, str],
    *,
    explicit_keys: Collection[str],
) -> tuple[str, ...]:
    vals: set[str] = set()
    explicit_set = set(explicit_keys) | set(sensitive_shared_env_names())
    for key, raw in environ.items():
        if not isinstance(raw, str):
            continue
        cleaned = raw.strip()
        if not cleaned:
            continue
        is_explicit = key in explicit_set
        if is_explicit:
            if len(cleaned) >= _EXPLICIT_SECRET_MIN_LEN:
                vals.add(cleaned)
            vals.update(_extract_url_secrets(cleaned))
            if key == RuntimeEnvKey.OTEL_EXPORTER_OTLP_HEADERS.value:
                vals.update(_extract_header_secrets(cleaned))
        elif _SECRET_ENV_RE.search(key):
            if len(cleaned) >= _HEURISTIC_SECRET_MIN_LEN:
                vals.add(cleaned)
            vals.update(_extract_url_secrets(cleaned))
    return tuple(sorted(vals, key=len, reverse=True))


def refresh_redaction(
    environ: Mapping[str, str] | None = None,
    *,
    extra_sensitive_keys: Collection[str] = (),
) -> tuple[str, ...]:
    """Rebuild and cache the process secret snapshot from explicit keys + target environment."""
    with _REDACTION_LOCK:
        _REGISTERED_SENSITIVE_KEYS.update(str(k) for k in extra_sensitive_keys if str(k).strip())
        target = os.environ if environ is None else environ
        snapshot = _collect_secret_values(target, explicit_keys=_REGISTERED_SENSITIVE_KEYS)
        global _REDACTION_SNAPSHOT
        _REDACTION_SNAPSHOT = snapshot
        return snapshot


def _get_secret_snapshot() -> tuple[str, ...]:
    global _REDACTION_SNAPSHOT
    with _REDACTION_LOCK:
        if _REDACTION_SNAPSHOT is not None:
            return _REDACTION_SNAPSHOT
        _REDACTION_SNAPSHOT = _collect_secret_values(
            os.environ, explicit_keys=_REGISTERED_SENSITIVE_KEYS
        )
        return _REDACTION_SNAPSHOT


def redact_url(url: str) -> str:
    """Strip URL userinfo and redact sensitive query parameter values without raising."""
    stripped = url.rstrip(".,;:)]}")
    suffix = url[len(stripped) :]
    try:
        parts = urlsplit(stripped)
        host = parts.hostname
        port = parts.port
    except ValueError:
        scrubbed_fb = re.sub(r"://[^/@\s]+@", "://[REDACTED]@", stripped)
        scrubbed_fb = re.sub(
            r"([?&](?:[^=&\s]+)=)([^&#\s]+)",
            lambda m: (
                f"{m.group(1)}REDACTED"
                if _SENSITIVE_QUERY_RE.search(unquote(m.group(1)[1:-1]))
                else m.group(0)
            ),
            scrubbed_fb,
        )
        return _SECRET_VAL_RE.sub("[REDACTED]", scrubbed_fb) + suffix
    netloc = parts.netloc.rsplit("@", 1)[-1] if "@" in parts.netloc else parts.netloc
    if host:
        fmt_host = f"[{host}]" if ":" in host else host
        netloc = f"{fmt_host}:{port}" if port is not None else fmt_host
    query = parts.query
    if query:
        pairs = parse_qsl(query, keep_blank_values=True)
        scrubbed = [(k, "REDACTED" if _SENSITIVE_QUERY_RE.search(k) else v) for k, v in pairs]
        query = urlencode(scrubbed, doseq=True)
    return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment)) + suffix


def _sub_secret_kv(match: re.Match[str]) -> str:
    prefix = match.group(1)
    if match.group(2) is not None:
        return f'{prefix}"[REDACTED]"'
    if match.group(3) is not None:
        return f"{prefix}'[REDACTED]'"
    return f"{prefix}[REDACTED]"


def redact_value(
    value: str | BaseException,
    *,
    extra_secrets: Collection[str] = (),
    environ: Mapping[str, str] | None = None,
) -> str:
    """Scrub URLs, protocol secrets, emails, extra values, and init-cached secret values."""
    text = f"{type(value).__name__}: {value}" if isinstance(value, BaseException) else str(value)
    scrubbed = _INLINE_CRED_URL_RE.sub(lambda m: redact_url(m.group(0)), text)
    scrubbed = _SECRET_VAL_RE.sub("[REDACTED]", scrubbed)
    scrubbed = _SECRET_KV_RE.sub(_sub_secret_kv, scrubbed)
    if environ is not None:
        with _REDACTION_LOCK:
            reg = tuple(_REGISTERED_SENSITIVE_KEYS)
        secret_vals = _collect_secret_values(environ, explicit_keys=reg)
    else:
        secret_vals = _get_secret_snapshot()
    for val in secret_vals:
        scrubbed = scrubbed.replace(val, "[REDACTED]")
    expanded_extra: set[str] = set()
    for raw_sec in extra_secrets:
        if raw_sec:
            expanded_extra.add(raw_sec)
            expanded_extra.update(_extract_url_secrets(raw_sec))
    for secret in sorted(expanded_extra, key=len, reverse=True):
        scrubbed = scrubbed.replace(secret, "[REDACTED]")
    return _EMAIL_RE.sub("[EMAIL]", scrubbed)


def sanitize_headers(headers: Mapping[str, Any]) -> dict[str, Any]:
    """Copy HTTP headers scrubbing credential-bearing headers and sensitive non-header values."""
    out: dict[str, Any] = {}
    for k, v in headers.items():
        key = str(k)
        low = key.lower()
        if low in _SENSITIVE_HEADER_NAMES or _SENSITIVE_HEADER_RE.search(low):
            out[key] = ["[REDACTED]"] if isinstance(v, (list, tuple)) else "[REDACTED]"
        elif isinstance(v, (list, tuple)):
            out[key] = [redact_value(str(item)) for item in v]
        else:
            out[key] = redact_value(str(v))
    return out


@dataclass(frozen=True, slots=True)
class RuntimeEnvironment:
    name: str
    tier: EnvironmentTier


def platform_owned_tiers() -> frozenset[EnvironmentTier]:
    return frozenset({EnvironmentTier.PREVIEW, EnvironmentTier.STAGING, EnvironmentTier.PRODUCTION})


def read_runtime_env(
    key: str | RuntimeEnvKey,
    environ: Mapping[str, str] | None = None,
    *,
    default: str = "",
    required: bool = False,
) -> str:
    """Read one canonical runtime variable from ``environ``."""
    canonical = RuntimeEnvKey(key)
    values = os.environ if environ is None else environ
    raw = values.get(canonical.value)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    if required:
        raise ValueError(f"{canonical.value} is required")
    return default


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


def merged_log_context() -> dict[str, Any]:
    """Return active context combining loaded ``structlog.contextvars`` and SDK context."""
    ctx: dict[str, Any] = {}
    if (sl := sys.modules.get("structlog.contextvars")) is not None:
        getter = getattr(sl, "get_contextvars", None)
        if callable(getter):
            raw = getter()
            if isinstance(raw, Mapping):
                ctx.update(raw)
    ctx.update(LOG_CONTEXT_VAR.get() or {})
    return ctx


def _safe_request_id(raw: Any) -> str | None:
    cleaned = str(raw).strip() if raw is not None else ""
    if cleaned and _REQUEST_ID_SAFE_RE.fullmatch(cleaned):
        return cleaned
    return None


def current_request_id() -> str | None:
    if (rid := REQUEST_ID_VAR.get()) is not None:
        return _safe_request_id(rid)
    return _safe_request_id(merged_log_context().get("request_id"))


@contextmanager
def bind_request_id(request_id: str | None = None) -> Iterator[str]:
    rid = _safe_request_id(request_id) or str(uuid.uuid4())
    tok = REQUEST_ID_VAR.set(rid)
    try:
        yield rid
    finally:
        try:
            REQUEST_ID_VAR.reset(tok)
        except ValueError:
            REQUEST_ID_VAR.set(None)


@contextmanager
def bind_log_context(**fields: Any) -> Iterator[dict[str, Any]]:
    clean = {k: v for k, v in fields.items() if v is not None}
    if not clean:
        yield dict(LOG_CONTEXT_VAR.get() or {})
        return
    prev = dict(LOG_CONTEXT_VAR.get() or {})
    rid_tok: Any | None = None
    if "request_id" in clean:
        safe_rid = _safe_request_id(clean["request_id"]) or str(uuid.uuid4())
        clean["request_id"] = safe_rid
        rid_tok = REQUEST_ID_VAR.set(safe_rid)
    merged = {**prev, **clean}
    tok = LOG_CONTEXT_VAR.set(merged)
    try:
        yield merged
    finally:
        if rid_tok is not None:
            try:
                REQUEST_ID_VAR.reset(rid_tok)
            except ValueError:
                REQUEST_ID_VAR.set(None)
        try:
            LOG_CONTEXT_VAR.reset(tok)
        except ValueError:
            LOG_CONTEXT_VAR.set(prev or None)


def _is_sensitive_log_key(key: str) -> bool:
    if SECRET_LOG_KEY_RE.fullmatch(key):
        return True
    upper = key.upper()
    if upper in sensitive_shared_env_names():
        return True
    with _REDACTION_LOCK:
        return upper in {k.upper() for k in _REGISTERED_SENSITIVE_KEYS}


def _json_safe(val: Any) -> Any:
    if isinstance(val, float) and not math.isfinite(val):
        return str(val)
    if isinstance(val, Mapping):
        return {str(k): _json_safe(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_json_safe(x) for x in val]
    return val


def scrub_log_value(val: Any, key: str | None = None) -> Any:
    if key and _is_sensitive_log_key(key):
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
        out["request_id"] = _safe_request_id(out["request_id"])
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
    _closed: bool = field(default=False, init=False, repr=False)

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

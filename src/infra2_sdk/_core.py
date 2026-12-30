"""Internal primitives shared across infra2_sdk modules (strict DAG root)."""

from __future__ import annotations

import bisect
import collections
import functools
import hashlib
import importlib
import json
import math
import os
import random
import re
import ssl
import sys
import threading
import uuid
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from enum import StrEnum
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version
from importlib.resources import files as _resource_files
from types import MappingProxyType, ModuleType
from typing import Any, Final, Self
from urllib.parse import SplitResult, parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    SerializationInfo,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

_SENSITIVE_WORD_STEMS = (
    r"secret|token|password|passwd|apikey|api[_-]?key|access[_-]?key|"
    r"secret[_-]?key|private[_-]?key|credential|authorization|auth|cookies?|"
    r"set[_-]?cookie|dsn|webhook|webhook[_-]?url|signature|sig|passphrase|bearer|jwt"
)
# The words of a variable name (split at ``_``). A variable holds a secret when it has a secret
# word and its last word does not say that the value is something else (REDIS_KEY_PREFIX,
# KEY_ID, TOKEN_FILE, TOKEN_TTL, AUTH_PROVIDER). Anything else after the secret word keeps it
# secret (DB_PASSWORD, SECRET_KEY_BASE, SECRET_FILE_CONTENT, GOOGLE_CREDENTIALS_JSON,
# SIGNING_KEY_HEX): a missing secret is a leak, an extra one is noise. ``WEBHOOK_URL`` and
# ``DSN_URL`` are secret: the word before ``URL`` is a secret word. ``PWD`` alone is the
# working directory of a shell, so only ``DB_PWD`` and the like are secret.
_SECRET_ENV_WORDS = frozenset(
    {
        "SECRET", "TOKEN", "PASSWORD", "PASSWD", "PASS", "PASSPHRASE", "KEY", "APIKEY",
        "AUTH", "CREDENTIAL", "CREDENTIALS", "COOKIE", "WEBHOOK", "DSN", "BEARER", "JWT",
    }
)  # fmt: skip
_NOT_A_VALUE_WORDS = frozenset(
    {
        "PREFIX", "SUFFIX", "TTL", "ID", "IDS", "FILE", "PATH", "DIR", "NAME", "LENGTH", "LEN",
        "SIZE", "MIN", "MAX", "COUNT", "EXPIRY", "EXPIRES", "EXPIRATION", "HEADER", "HINT",
        "HASH", "URL", "ENDPOINT", "HOST", "PORT", "TIMEOUT", "SECONDS", "MINUTES", "HOURS",
        "DAYS", "RETRIES", "ATTEMPTS", "INTERVAL", "ENABLED", "DISABLED", "MODE", "TYPE", "KIND",
        "ROLE", "VERSION", "FORMAT", "ALGORITHM", "ALG", "PROVIDER", "DOMAIN", "REALM", "SCOPE",
        "LINE", "FIELD", "LABEL", "TITLE", "COMMAND", "CMD", "FLAG", "POLICY", "LIFETIME",
        "ROTATION", "REQUIRED", "DEBUG", "LEVEL", "SECURE", "SAMESITE", "SOCK", "CACHE",
        "BACKEND", "METHOD", "STRATEGY", "SERVER", "CLIENT", "ISSUER", "AUDIENCE", "USER",
        "REGION", "JAR",
    }
)  # fmt: skip
_PRIVATE_KEY_BLOCK_RE = re.compile(
    # A PEM private key, also with its newlines escaped; a block that is cut off goes to the end.
    r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----[\s\S]*?"
    r"(?:-----END (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----|\Z)"
)
_RANDOM_TOKEN_RE = re.compile(
    # A standalone run of the base64 alphabet, 40 to 128 characters (an AWS secret key has 40).
    # A neighbour that is part of a path, a name, a number or a URL (``/ _ . = -``) is no start.
    r"(?<![A-Za-z0-9+/_.=-])[A-Za-z0-9+/]{40,128}={0,2}(?![A-Za-z0-9+/_.=-])"
)
_RANDOM_TOKEN_MIN_ENTROPY = 4.5
_EMAIL_BODY = r"([.%+-]*+)(\w[\w.%+-]*+@[\w.-]+\.[A-Za-z]{2,}\b)"
_EMAIL_RE = re.compile(rf"(?<![\w.%+-]){_EMAIL_BODY}")
_EMAIL_CONT_RE = re.compile(_EMAIL_BODY)
_SECRET_VAL_RE = re.compile(
    # A token prefix starts a word: the character before it is not part of an identifier.
    # A lowercase escape (``\n``, ``\x22``, ``\u003c`` of a JSON encoder) or a percent code
    # (``%22``, ``%C2%A0``) before it is a separator.
    r"(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+"
    r"|(?:(?<![A-Za-z0-9_-])|(?<=(?-i:\\[nrtfv]))|(?<=(?-i:\\x)[0-9A-Fa-f]{2})|(?<=(?-i:\\u)[0-9A-Fa-f]{4})|(?<=%[0-9ABab][0-9A-Fa-f]))(?:"
    r"eyJ[\w-]{8,}\.[\w-]+\.[\w-]*"
    r"|(?:gh[opusr]_|github_pat_|sk[-_]|ops_|op_)[\w-]{8,}"
    r"|AKIA[0-9A-Z]{16}"
    r")",
    re.I,
)
_SECRET_KV_RE = re.compile(
    r"""(["']?(?:api[_-]?key|apikey|access[_-]?token|auth[_-]?token|refresh[_-]?token|secret[_-]?key|private[_-]?key|authorization|cookies?|dsn|token|secret|password|passwd|passphrase|bearer|jwt|webhook[_-]?url|credential|raw_prompt|raw_response|response_body|error_body|prompt|provider_body|provider_response)["']?\s*[=:]\s*)(?:"([^"\\]*(?:\\.[^"\\]*)*)"|'([^'\\]*(?:\\.[^'\\]*)*)'|([^\s,;'"&)}\]]+))""",
    re.I,
)
_INLINE_CRED_URL_RE = re.compile(
    r"(?:https?|postgres(?:ql)?(?:\+[a-z0-9_]+)?|rediss?|amqps?|mysql|mongodb(?:\+srv)?|sftp|ftp|wss?)://[^\s'\"<>()]+",
    re.I,
)
_SENSITIVE_QUERY_RE = re.compile(
    r"(?:^|[_-])(?:api[_-]?key|apikey|awsaccesskeyid|key|token|access[_-]?token|secret|password|passphrase|bearer|jwt|auth|code|sig|signature|credential)s?$",
    re.I,
)
_SENSITIVE_HEADER_NAMES = frozenset({"openai-organization", "openai-project"})
_SENSITIVE_HEADER_RE = re.compile(
    r"(?:secret|token|key|password|passphrase|bearer|jwt|auth|cookie|credential)", re.I
)

SECRET_LOG_KEY_RE = re.compile(
    rf"^(?:.*[_-])?(?:{_SENSITIVE_WORD_STEMS}|database_url|redis_url|set-cookie)$|"
    r"^(?:raw_prompt|raw_response|response_body|error_body|prompt|provider_body|provider_response)$",
    re.I,
)

HEALTH_PATH: Final = "/health"
API_HEALTH_PATH: Final = "/api/health"
PROBE_PATHS: frozenset[str] = frozenset({HEALTH_PATH, API_HEALTH_PATH})
#: The header that carries a request id, in the case that a client sends.
REQUEST_ID_HEADER: Final = "X-Request-ID"
#: The name of an environment variable: upper case, digits and ``_``.
ENV_NAME_RE: Final = re.compile(r"\A[A-Z][A-Z0-9_]*\Z")
_REQUEST_ID_SAFE_RE = re.compile(r"^[A-Za-z0-9._:/@-]{1,128}$")

_EXPLICIT_SECRET_MIN_LEN = 4
_HEURISTIC_SECRET_MIN_LEN = 8

REQUEST_ID_VAR: ContextVar[str | None] = ContextVar("infra2_request_id", default=None)
LOG_CONTEXT_VAR: ContextVar[Mapping[str, Any] | None] = ContextVar("infra2_log_ctx", default=None)

_REDACTION_LOCK = threading.Lock()
_REGISTERED_SENSITIVE_KEYS: set[str] = set()
_REGISTERED_DECLARED_KEYS: set[str] = set()
_REDACTION_SNAPSHOT: _Redaction | None = None


class EnvironmentTier(StrEnum):
    LOCAL_DEV = "local_dev"
    LOCAL_TEST = "local_test"
    SANDBOX = "sandbox"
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
    INFRA_SERVICE_ID = "INFRA_SERVICE_ID"
    GITHUB_ACTIONS = "GITHUB_ACTIONS"
    OTEL_SERVICE_NAME = "OTEL_SERVICE_NAME"
    OTEL_EXPORTER_OTLP_ENDPOINT = "OTEL_EXPORTER_OTLP_ENDPOINT"
    OTEL_EXPORTER_OTLP_HEADERS = "OTEL_EXPORTER_OTLP_HEADERS"
    OTEL_RESOURCE_ATTRIBUTES = "OTEL_RESOURCE_ATTRIBUTES"
    OTEL_SDK_DISABLED = "OTEL_SDK_DISABLED"
    OTEL_TRACES_SAMPLER = "OTEL_TRACES_SAMPLER"
    OTEL_TRACES_SAMPLER_ARG = "OTEL_TRACES_SAMPLER_ARG"
    OTEL_METRIC_EXPORT_INTERVAL = "OTEL_METRIC_EXPORT_INTERVAL"
    NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT = "NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT"
    NEXT_PUBLIC_DEPLOYMENT_ENVIRONMENT = "NEXT_PUBLIC_DEPLOYMENT_ENVIRONMENT"
    NEXT_PUBLIC_GIT_SHA = "NEXT_PUBLIC_GIT_SHA"
    OPENPANEL_CLIENT_ID = "OPENPANEL_CLIENT_ID"
    OPENPANEL_API_URL = "OPENPANEL_API_URL"
    OPENPANEL_ENVIRONMENT = "OPENPANEL_ENVIRONMENT"
    OPENPANEL_SCRIPT_URL = "OPENPANEL_SCRIPT_URL"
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
    PREFECT_API_URL = "PREFECT_API_URL"
    JOBS_QUEUE = "JOBS_QUEUE"
    NOTIFY_URLS = "NOTIFY_URLS"
    APP_PUBLIC_URL = "APP_PUBLIC_URL"
    AUTH_TOKEN_SECRET = "AUTH_TOKEN_SECRET"
    GOOGLE_OAUTH_CLIENT_ID = "GOOGLE_OAUTH_CLIENT_ID"
    GOOGLE_OAUTH_CLIENT_SECRET = "GOOGLE_OAUTH_CLIENT_SECRET"
    GITHUB_OAUTH_CLIENT_ID = "GITHUB_OAUTH_CLIENT_ID"
    GITHUB_OAUTH_CLIENT_SECRET = "GITHUB_OAUTH_CLIENT_SECRET"


_LOCAL_DEV_VALUES = frozenset({"dev", "development", "local", "local_dev"})
_LOCAL_TEST_VALUES = frozenset({"test", "testing", "ci", "local_ci", "local_test"})
_PRODUCTION_VALUES = frozenset({"prod", "production"})
_BRANCH_SLOT_RE = re.compile(r"\Abranch[-_](?:[a-z0-9][a-z0-9._-]*)\Z")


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
    if normalized == EnvironmentTier.SANDBOX.value:
        return EnvironmentTier.SANDBOX
    if normalized == EnvironmentTier.GITHUB_CI.value:
        return EnvironmentTier.GITHUB_CI
    if normalized == EnvironmentTier.PREVIEW.value or _BRANCH_SLOT_RE.match(cleaned) is not None:
        return EnvironmentTier.PREVIEW
    if normalized == EnvironmentTier.STAGING.value:
        return EnvironmentTier.STAGING
    if normalized in _PRODUCTION_VALUES:
        return EnvironmentTier.PRODUCTION
    raise ValueError(f"unknown environment: {value!r}")


DEPLOYED_TIERS: Final[frozenset[EnvironmentTier]] = frozenset(
    {EnvironmentTier.PREVIEW, EnvironmentTier.STAGING, EnvironmentTier.PRODUCTION}
)


_TRUE_WORDS: Final[frozenset[str]] = frozenset({"1", "true", "yes"})
_FALSE_WORDS: Final[frozenset[str]] = frozenset({"0", "false", "no"})


def is_github_actions(value: str | None) -> bool:
    """True for the values of ``GITHUB_ACTIONS`` that mean a GitHub Actions run."""
    return str(value or "").strip().lower() in _TRUE_WORDS


def parse_bool_env(raw: str | None, *, default: bool, label: str) -> bool:
    """A boolean variable: ``1``, ``true`` or ``yes``, ``0``, ``false`` or ``no``, in any case.

    A variable that is unset or blank has the default, as for every other variable of the SDK;
    any other word is a ``ValueError`` that names ``label``."""
    word = (raw or "").strip().lower()
    if not word:
        return default
    if word in _TRUE_WORDS:
        return True
    if word in _FALSE_WORDS:
        return False
    raise ValueError(f"{label} must be a boolean (true/false), got {word!r}")


def environment_name(raw: str, *, github_actions: bool = False) -> str:
    """The one name of an ``ENVIRONMENT`` value, for the logs, the traces and the events.

    A tier alias is its tier (``prod`` is ``production``; ``ci`` is ``github_ci`` in a GitHub
    Actions run, else ``local_test``), a value that names no tier stays as written, and a
    blank value is ``""``. ``resolve_tier`` stays the owner of the tier.
    """
    cleaned = raw.strip()
    if not cleaned:
        return ""
    try:
        tier = resolve_tier(cleaned, github_actions=github_actions)
    except ValueError:
        return cleaned
    return tier.value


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


def _nonempty_env(environ: Mapping[str, str], key: str) -> str:
    raw = environ.get(key)
    return raw.strip() if isinstance(raw, str) else ""


def missing_shared_env_requirements(
    environ: Mapping[str, str],
    *,
    groups: Collection[str] | None = None,
    excluded: Collection[str] = (),
) -> tuple[str, ...]:
    """Return missing co-required variables from ``shared_env.yaml`` for active entries."""
    groups_data = shared_env_contract()["groups"]
    target_groups = groups_data.keys() if groups is None else groups
    excluded_set = set(excluded)
    missing: list[str] = []
    for group_name in target_groups:
        entries = groups_data.get(group_name) or ()
        for entry in entries:
            name = str(entry["name"])
            if name in excluded_set:
                continue
            raw_val = _nonempty_env(environ, name)
            if not raw_val:
                continue
            for req in entry.get("requires") or ():
                req_name = str(req)
                if req_name not in excluded_set and not _nonempty_env(environ, req_name):
                    missing.append(req_name)
            requires_when = entry.get("requires_when") or {}
            if isinstance(requires_when, Mapping):
                for req in requires_when.get(raw_val.lower()) or ():
                    req_name = str(req)
                    if req_name not in excluded_set and not _nonempty_env(environ, req_name):
                        missing.append(req_name)
    return tuple(dict.fromkeys(missing))


def required_shared_env_group_base(group: str) -> tuple[str, ...]:
    """Return canonical base keys referenced by ``requires`` within ``group`` in YAML order."""
    entries = shared_env_contract()["groups"].get(group) or ()
    referenced = {str(req) for entry in entries for req in (entry.get("requires") or ())}
    return tuple(str(entry["name"]) for entry in entries if str(entry["name"]) in referenced)


class ContractModel(BaseModel):
    """Strict, frozen base class for versioned SDK contracts and settings."""

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        populate_by_name=True,
        hide_input_in_errors=True,
    )

    # No return annotation on purpose: an annotation would replace the serialization schema of
    # the model (the OpenAPI output of a FastAPI route) with the schema of the annotation.
    @model_serializer(mode="wrap")
    def _hide_secret_fields(self, handler: SerializerFunctionWrapHandler, info: SerializationInfo):
        """``model_dump`` and ``model_dump_json`` give ``[REDACTED]`` for a field with
        ``repr=False``, unless the serialization context holds ``reveal_secrets=True``."""
        data = handler(self)
        context = info.context
        if isinstance(context, Mapping) and context.get("reveal_secrets") is True:
            return data
        if isinstance(data, dict):
            for name, field in type(self).model_fields.items():
                if field.repr:
                    continue
                for key in {name, field.alias, field.serialization_alias} - {None}:
                    if data.get(key) is not None:
                        data[key] = "[REDACTED]"
        return data

    @model_validator(mode="after")
    def _refuse_a_masked_secret(self) -> Self:
        """A dump hides each secret field, so a load of that dump holds the placeholder. It
        fails here, not later with a credential that is the text ``[REDACTED]``."""
        for name, field in type(self).model_fields.items():
            if not field.repr and getattr(self, name, None) == "[REDACTED]":
                raise ValueError(
                    f"{name} holds the placeholder [REDACTED], the text of a masked dump; "
                    "dump with to_dict(reveal_secrets=True) to load it again"
                )
        return self

    def to_dict(self, *, reveal_secrets: bool = False) -> dict[str, Any]:
        """The fields as JSON values. A field with ``repr=False`` holds a secret: it is
        ``[REDACTED]`` unless ``reveal_secrets`` is True."""
        return self.model_dump(mode="json", context={"reveal_secrets": reveal_secrets})

    def to_json(self, *, reveal_secrets: bool = False) -> str:
        return (
            json.dumps(self.to_dict(reveal_secrets=reveal_secrets), indent=2, sort_keys=True) + "\n"
        )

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


def failing_critical_verdicts(raw_verdicts: Any) -> tuple[str, ...]:
    """Return sorted unique names of verdicts with ``critical is True`` and ``ok is not True``."""
    if isinstance(raw_verdicts, (str, bytes)) or not isinstance(raw_verdicts, Sequence):
        return ()
    failed: set[str] = set()
    for item in raw_verdicts:
        if isinstance(item, Mapping):
            name = item.get("name")
            ok = item.get("ok")
            critical = item.get("critical")
        else:
            name = getattr(item, "name", None)
            ok = getattr(item, "ok", None)
            critical = getattr(item, "critical", None)
        if critical is True and ok is not True and isinstance(name, str) and name.strip():
            failed.add(name.strip())
    return tuple(sorted(failed))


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


def ceil_min_one(value: float) -> int:
    """``value`` rounded up to a whole number, at least 1: a libpq timeout in seconds or ms."""
    return max(1, math.ceil(value))


def checked_port(parts: SplitResult, label: str) -> int | None:
    """The port of a split URL, or None. ValueError when it is not between 1 and 65535."""
    try:
        port = parts.port
    except ValueError:
        raise ValueError(f"{label} port must be between 1 and 65535") from None
    if port == 0:
        raise ValueError(f"{label} port must be between 1 and 65535")
    return port


def validate_http_url(value: str, *, label: str, allow_fragment: bool = True) -> None:
    """Validate an HTTP(S) URL including port bounds and no embedded credentials."""
    try:
        ep = urlsplit(value)
        host = ep.hostname
    except ValueError:
        raise ValueError(f"{label} must be a valid HTTP URL") from None
    checked_port(ep, label)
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
    checked_port(parsed, "PostgreSQL DSN")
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


def merge_postgres_options(dsn: str, *extra_options: str) -> tuple[str, str]:
    """Merge URL ``?options=...`` entries with ``extra_options`` and return the cleaned DSN."""
    parts = urlsplit(dsn)
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    url_opts = [v.strip() for k, v in pairs if k == "options" and v.strip()]
    cleaned_dsn = dsn
    if url_opts:
        kept = [(k, v) for k, v in pairs if k != "options"]
        cleaned_dsn = urlunsplit(parts._replace(query=urlencode(kept)))
    merged = " ".join([*url_opts, *(opt.strip() for opt in extra_options if opt.strip())])
    return cleaned_dsn, merged


TRANSIENT_HTTP_STATUSES: frozenset[int] = frozenset({429, 502, 503, 504})


def _causes(exc: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def is_transient_http_transport_error(exc: BaseException) -> bool:
    """True for a timeout or a connection that failed or broke: a later attempt can pass.

    A certificate that does not verify is not transient, also inside an httpx error. Each
    other ``OSError`` (a missing file, a refused permission) and an httpx error for a bad
    URL, a proxy or the protocol of the request are not transient.
    """
    if any(isinstance(cause, ssl.SSLCertVerificationError) for cause in _causes(exc)):
        return False
    if isinstance(exc, TimeoutError | ConnectionError):
        return True
    httpx_mod = sys.modules.get("httpx")
    if httpx_mod is not None:
        transient = (
            httpx_mod.TimeoutException,
            httpx_mod.NetworkError,
            httpx_mod.RemoteProtocolError,
        )
        if isinstance(exc, transient):
            return True
    return False


def parse_retry_after(headers: Any) -> float | None:
    """Parse an HTTP ``Retry-After`` header (seconds or HTTP-date) into non-negative seconds."""
    if headers is None:
        return None
    if isinstance(headers, Mapping):
        raw = next(
            (str(v or "").strip() for k, v in headers.items() if str(k).lower() == "retry-after"),
            "",
        )
    else:
        raw = str(headers.get("retry-after") or headers.get("Retry-After") or "").strip()
    if not raw:
        return None
    try:
        delay = float(raw)
        return max(0.0, delay) if math.isfinite(delay) else None
    except ValueError:
        try:
            dt = parsedate_to_datetime(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return max(0.0, (dt - datetime.now(UTC)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return None


def compute_backoff_delay(
    attempt: int,
    *,
    backoff_base: float,
    max_backoff: float,
    retry_after: float | None = None,
    jitter: bool = False,
) -> float:
    """Compute bounded exponential backoff (honoring ``retry_after`` when present)."""
    if retry_after is not None:
        return min(max_backoff, max(0.0, retry_after))
    delay = min(max_backoff, backoff_base * (2 ** min(max(0, attempt), 60)))
    if jitter:
        delay *= random.uniform(0.5, 1.0)
    return delay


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


#: A declared value of this length or longer is hidden in log text and exception bodies.
_CONFIG_MIN_LEN = 8
#: One plain word or one number is not hidden: it would hide that word or number in unrelated
#: text (``production``, ``localhost``, ``3600000``).
_PLAIN_VALUE_RE = re.compile(r"[A-Za-z]+|[0-9]+")


@dataclass(frozen=True)
class _Redaction:
    """The values that ``redact_value`` hides, each mapped to the name of its variable.

    A secret value is hidden wherever it appears. A config value is hidden as a whole token
    only: no ASCII letter, digit or ``_`` touches it, and no ``@`` precedes it (the domain of
    an e-mail address is left to the e-mail pass). ``partner.example.com`` is hidden in
    ``api.partner.example.com`` and not in ``partner.example.company``.
    """

    secrets: Mapping[str, str]
    config: Mapping[str, str]
    #: One pattern per secret, the longest first: a secret hides whole before a shorter one
    #: that overlaps it, as the passes of 4.16 did.
    secret_res: tuple[tuple[re.Pattern[str], str], ...]
    config_re: re.Pattern[str] | None


def _by_value(pairs: Iterable[tuple[str, str]]) -> dict[str, str]:
    """Map each value to one name. Two variables with the same value: the name that sorts
    first wins, so a placeholder does not depend on the order of the environment."""
    out: dict[str, str] = {}
    for value, name in pairs:
        if value not in out or name < out[value]:
            out[value] = name
    return out


#: A hidden value or a placeholder that is already there. The passes skip a placeholder, so a
#: value that equals a variable name does not cut ``[REDACTED:<NAME>]``.
PLACEHOLDER_RE = re.compile(r"\[REDACTED(?::[A-Za-z0-9_]+)?\]")


def _alternation(values: Iterable[str], *, bounded: bool = False) -> str:
    """One regex for the values, the longest first, then an existing placeholder (which the
    pass leaves whole, unless a value starts with it)."""
    parts = sorted(values, key=lambda v: (-len(v), v))
    body = "|".join(re.escape(v) for v in parts)
    if bounded:
        body = rf"(?<![A-Za-z0-9_@])(?:{body})(?![A-Za-z0-9_])"
    return rf"{body}|{PLACEHOLDER_RE.pattern}"


def _sub_secrets(secret_res: Iterable[tuple[re.Pattern[str], str | None]], text: str) -> str:
    """Hide one secret after the other, as ``secret_res`` orders them. A name gives
    ``[REDACTED:<NAME>]``; no name (an extra value) gives ``[REDACTED]``."""
    for pattern, name in secret_res:
        mask = "[REDACTED]" if name is None else f"[REDACTED:{name}]"
        text = pattern.sub(
            lambda m, mask=mask: m.group(0) if PLACEHOLDER_RE.fullmatch(m.group(0)) else mask,
            text,
        )
    return text


def _sub_values(pattern: re.Pattern[str] | None, names: Mapping[str, str], text: str) -> str:
    if pattern is None:
        return text

    def replace(match: re.Match[str]) -> str:
        found = match.group(0)
        return found if PLACEHOLDER_RE.fullmatch(found) else f"[REDACTED:{names[found]}]"

    return pattern.sub(replace, text)


def _build_redaction(secrets: Mapping[str, str], config: Mapping[str, str]) -> _Redaction:
    config = {value: name for value, name in config.items() if value not in secrets}
    return _Redaction(
        MappingProxyType(dict(secrets)),
        MappingProxyType(config),
        tuple(
            (re.compile(_alternation([value])), secrets[value])
            for value in sorted(secrets, key=lambda v: (-len(v), v))
        ),
        re.compile(_alternation(config, bounded=True)) if config else None,
    )


@functools.cache
def _identity_names() -> frozenset[str]:
    """The variables that health and telemetry report. Their values are never hidden."""
    return shared_env_group_names("runtime_identity") | {RuntimeEnvKey.OTEL_SERVICE_NAME.value}


def _scrubbed_form(value: str) -> str | None:
    """A URL value as the pattern passes of ``redact_value`` leave it (no userinfo, no secret
    query value), or None. The value pass runs after them and must match that text. The form
    needs a host and the length of a config value: ``https://`` hides nothing and everything."""
    if not _INLINE_CRED_URL_RE.fullmatch(value) or (form := _scrub_patterns(value)) == value:
        return None
    try:
        has_host = bool(urlsplit(form).hostname)
    except ValueError:
        has_host = False
    return form if has_host and len(form) >= _CONFIG_MIN_LEN else None


def is_secret_env_name(name: str) -> bool:
    """Whether the value of the environment variable ``name`` is a secret, by its name."""
    words = name.upper().split("_")
    if words[-1] == "PWD" and len(words) > 1:
        return True
    if words[-2:] == ["SECRET", "ID"] or words[-3:] == ["SECRET", "ID", "URL"]:
        return True
    last = words[-1]
    if last == "URL" and len(words) > 1 and words[-2] in _SECRET_ENV_WORDS:
        return True
    if last in _NOT_A_VALUE_WORDS:
        return False
    if len(words) > 1 and "PWD" in words:
        return True
    return any(word in _SECRET_ENV_WORDS for word in words)


def _collect_redaction_values(
    environ: Mapping[str, str],
    *,
    explicit_keys: Collection[str],
    declared_keys: Collection[str] = (),
) -> tuple[dict[str, str], dict[str, str]]:
    """The secret values and the config values of ``environ``, each mapped to its variable.

    A secret variable is marked sensitive, or its name looks like a secret. A config value
    is the value of any other declared variable with 8 or more characters that is not one
    plain word or one number. The value of an identity variable is never hidden, nor a copy of
    it under another name (``CANARY_SERVICE_NAME`` repeats the service name)."""
    secrets: list[tuple[str, str]] = []
    config: list[tuple[str, str]] = []
    explicit_set = set(explicit_keys) | set(sensitive_shared_env_names())
    config_keys = set(declared_keys) - explicit_set
    identity_values = {
        str(environ[key]).strip() for key in _identity_names() if isinstance(environ.get(key), str)
    }
    for key, raw in environ.items():
        if not isinstance(raw, str):
            continue
        cleaned = raw.strip()
        if not cleaned:
            continue
        found: set[str] = set()
        if key in explicit_set:
            if len(cleaned) >= _EXPLICIT_SECRET_MIN_LEN:
                found.add(cleaned)
            found.update(_extract_url_secrets(cleaned))
            if key == RuntimeEnvKey.OTEL_EXPORTER_OTLP_HEADERS.value:
                found.update(_extract_header_secrets(cleaned))
        elif is_secret_env_name(key):
            if len(cleaned) >= _HEURISTIC_SECRET_MIN_LEN:
                found.add(cleaned)
            found.update(_extract_url_secrets(cleaned))
        elif (
            key in config_keys
            and len(cleaned) >= _CONFIG_MIN_LEN
            and not _PLAIN_VALUE_RE.fullmatch(cleaned)
            and cleaned not in identity_values
        ):
            config.append((cleaned, key))
        for value in found:
            secrets.append((value, key))
        # The form of a URL is no secret: it is a config value of the same variable.
        for value in (cleaned, *found):
            if form := _scrubbed_form(value):
                config.append((form, key))
    return _by_value(secrets), _by_value(config)


def _snapshot_locked() -> _Redaction:
    """The process snapshot. The caller holds ``_REDACTION_LOCK``."""
    global _REDACTION_SNAPSHOT
    if _REDACTION_SNAPSHOT is None:
        _REDACTION_SNAPSHOT = _build_redaction(
            *_collect_redaction_values(
                os.environ,
                explicit_keys=_REGISTERED_SENSITIVE_KEYS,
                declared_keys=_REGISTERED_DECLARED_KEYS,
            )
        )
    return _REDACTION_SNAPSHOT


def refresh_redaction(
    environ: Mapping[str, str] | None = None,
    *,
    extra_sensitive_keys: Collection[str] = (),
    extra_declared_keys: Collection[str] = (),
) -> None:
    """Add the values of the target environment to the cached process snapshot.

    ``extra_sensitive_keys`` are the secret variables, ``extra_declared_keys`` the other
    variables that a manifest declares. The snapshot only grows: a value that an earlier call
    or the process variables gave stays hidden after a later call with another environment.
    """
    global _REDACTION_SNAPSHOT
    with _REDACTION_LOCK:
        _REGISTERED_SENSITIVE_KEYS.update(str(k) for k in extra_sensitive_keys if str(k).strip())
        _REGISTERED_DECLARED_KEYS.update(str(k) for k in extra_declared_keys if str(k).strip())
        earlier = _snapshot_locked()
        secrets, config = _collect_redaction_values(
            os.environ if environ is None else environ,
            explicit_keys=_REGISTERED_SENSITIVE_KEYS,
            declared_keys=_REGISTERED_DECLARED_KEYS,
        )
        _REDACTION_SNAPSHOT = _build_redaction(
            _by_value([*earlier.secrets.items(), *secrets.items()]),
            _by_value([*earlier.config.items(), *config.items()]),
        )


def _url_redaction_spans(
    raw_url: str, base_offset: int
) -> tuple[list[tuple[int, int, str]], tuple[int, int]]:
    """Return raw-text redaction spans for one ``_INLINE_CRED_URL_RE`` match and its URL span."""
    stripped = raw_url.rstrip(".,;:)]}")
    url_span = (base_offset, base_offset + len(stripped))
    spans: list[tuple[int, int, str]] = []
    try:
        parts = urlsplit(stripped)
        _ = parts.port
    except ValueError:
        for match in re.finditer(r"://([^\s/]+)@", stripped):
            spans.append((base_offset + match.start(1), base_offset + match.end(1), "[REDACTED]"))
        hash_pos = stripped.find("#")
        q_limit = hash_pos if hash_pos >= 0 else len(stripped)
        for match in re.finditer(r"([?&](?:[^=&\s]+)=)([^&#\s]+)", stripped[:q_limit]):
            if _SENSITIVE_QUERY_RE.search(unquote(match.group(1)[1:-1])):
                spans.append((base_offset + match.start(2), base_offset + match.end(2), "REDACTED"))
        for match in _SECRET_VAL_RE.finditer(stripped):
            spans.append((base_offset + match.start(), base_offset + match.end(), "[REDACTED]"))
        return spans, url_span

    scheme_sep = stripped.find("://")
    if scheme_sep >= 0:
        netloc_start = scheme_sep + 3
        netloc_end = netloc_start + len(parts.netloc)
        if "@" in parts.netloc:
            at_rel = parts.netloc.rfind("@")
            spans.append((base_offset + netloc_start, base_offset + netloc_start + at_rel + 1, ""))
    else:
        netloc_end = 0

    hash_pos = stripped.find("#", netloc_end)
    q_limit = hash_pos if hash_pos >= 0 else len(stripped)
    q_start = stripped.find("?", netloc_end, q_limit)
    if q_start >= 0:
        q_end = q_limit
        if q_start < q_end:
            cursor = q_start + 1
            for seg in stripped[q_start + 1 : q_end].split("&"):
                eq_pos = seg.find("=")
                if eq_pos >= 0:
                    raw_key = seg[:eq_pos]
                    val_start = cursor + eq_pos + 1
                    val_end = cursor + len(seg)
                    if val_start < val_end and _SENSITIVE_QUERY_RE.search(unquote(raw_key)):
                        spans.append((base_offset + val_start, base_offset + val_end, "REDACTED"))
                cursor += len(seg) + 1
    return spans, url_span


def redact_url(url: str) -> str:
    """Strip URL userinfo and redact sensitive query parameter values without raising."""
    stripped = url.rstrip(".,;:)]}")
    suffix = url[len(stripped) :]
    try:
        parts = urlsplit(stripped)
        _ = parts.port
    except ValueError:
        scrubbed_fb = re.sub(r"://[^\s/]+@", "://[REDACTED]@", stripped)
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
    query = parts.query
    if query:
        pairs = parse_qsl(query, keep_blank_values=True)
        if any(_SENSITIVE_QUERY_RE.search(k) for k, _ in pairs):
            scrubbed = [(k, "REDACTED" if _SENSITIVE_QUERY_RE.search(k) else v) for k, v in pairs]
            query = urlencode(scrubbed, doseq=True)
    return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment)) + suffix


def _is_random_token(token: str) -> bool:
    """True for a random-looking run: upper, lower and digit, at most 2 ``/``, and 4.5 bits
    of entropy per character. A hex string never has them: 22 symbols give 4.46."""
    body = token.rstrip("=")
    if (
        body.count("/") > 2
        or not (any(c.isupper() for c in body) and any(c.islower() for c in body))
        or not any(c.isdigit() for c in body)
    ):
        return False
    counts = collections.Counter(body)
    entropy = -sum(n / len(body) * math.log2(n / len(body)) for n in counts.values())
    return entropy >= _RANDOM_TOKEN_MIN_ENTROPY


def _sub_random_token(match: re.Match[str]) -> str:
    token = match.group(0)
    return "[REDACTED]" if _is_random_token(token) else token


_PatternEntry = tuple[int, int, str, tuple[int, int] | None]


def _enclosing_url_span(
    start: int,
    end: int,
    url_starts: list[int],
    url_spans: list[tuple[int, int]],
) -> tuple[int, int] | None:
    if not url_starts:
        return None
    idx = bisect.bisect_right(url_starts, start) - 1
    if idx >= 0 and end <= url_spans[idx][1]:
        return url_spans[idx]
    return None


def _scrub_pattern_entries(text: str) -> list[_PatternEntry]:
    """Raw-text spans for the four credential pattern passes (excluding random token and email).

    Each entry is ``(start, end, replacement, enclosing_url_span_or_none)``.
    """
    entries: list[_PatternEntry] = []
    url_spans_all: list[tuple[int, int]] = []
    url_starts: list[int] = []
    for match in _PRIVATE_KEY_BLOCK_RE.finditer(text):
        entries.append((match.start(), match.end(), "[REDACTED]", None))
    for match in _INLINE_CRED_URL_RE.finditer(text):
        url_spans, url_span = _url_redaction_spans(match.group(0), match.start())
        url_spans_all.append(url_span)
        url_starts.append(url_span[0])
        for start, end, rep in url_spans:
            entries.append((start, end, rep, url_span))
    for match in _SECRET_VAL_RE.finditer(text):
        s, e = match.start(), match.end()
        entries.append((s, e, "[REDACTED]", _enclosing_url_span(s, e, url_starts, url_spans_all)))
    for match in _SECRET_KV_RE.finditer(text):
        group = 2 if match.group(2) is not None else 3 if match.group(3) is not None else 4
        s, e = match.start(group), match.end(group)
        entries.append((s, e, "[REDACTED]", _enclosing_url_span(s, e, url_starts, url_spans_all)))
    return entries


def _email_spans(text: str) -> list[tuple[int, int]]:
    """Raw-text ``(start, end)`` spans of e-mail addresses in ``text``, including an address
    that starts immediately after an earlier match following ``[.%+-]`` (#533)."""
    spans: list[tuple[int, int]] = []
    pos = 0
    while (match := _EMAIL_RE.search(text, pos)) is not None:
        spans.append((match.start(2), match.end(2)))
        pos = match.end(2)
        while (cont := _EMAIL_CONT_RE.match(text, pos)) is not None:
            spans.append((cont.start(2), cont.end(2)))
            pos = cont.end(2)
    return spans


def _sub_emails(text: str) -> str:
    spans = _email_spans(text)
    if not spans:
        return text
    parts: list[str] = []
    last = 0
    for start, end in spans:
        parts.append(text[last:start])
        parts.append("[EMAIL]")
        last = end
    parts.append(text[last:])
    return "".join(parts)


def _secret_occurrences(text: str, values: Iterable[str]) -> list[tuple[int, int]]:
    occ: list[tuple[int, int]] = []
    for value in values:
        if not value:
            continue
        at = text.find(value)
        while at != -1:
            occ.append((at, at + len(value)))
            at = text.find(value, at + 1)
    return occ


def _merge_pattern_spans(spans: list[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    """Merge strictly overlapping spans (and touching non-empty marks)."""
    merged: list[tuple[int, int, str]] = []
    for start, end, rep in sorted(spans):
        if merged and (start < merged[-1][1] or (start == merged[-1][1] and rep and merged[-1][2])):
            prev_start, prev_end, prev_rep = merged[-1]
            merged[-1] = (
                prev_start,
                max(prev_end, end),
                prev_rep if prev_rep == rep else "[REDACTED]",
            )
        else:
            merged.append((start, end, rep))
    return merged


def _merge_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Merge overlapping ``(start, end)`` intervals into sorted disjoint intervals."""
    if not intervals:
        return []
    merged: list[tuple[int, int]] = []
    for start, end in sorted(intervals):
        if merged and start < merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return merged


def _apply_spans_with_secret_union(
    text: str, entries: list[_PatternEntry], secret_values: Iterable[str]
) -> str:
    """Apply raw-text pattern spans, widening any rule span that splits a secret value.

    Pre-merges secret occurrences into disjoint sorted intervals and sweeps in
    ``O((n + m) log(n + m))`` time.
    """
    if not entries:
        return text
    merged_occ = _merge_intervals(_secret_occurrences(text, secret_values))
    if merged_occ:
        widened: list[tuple[int, int, str]] = []
        j = 0
        n_occ = len(merged_occ)
        for start, end, rep, url_span in sorted(entries):
            while j < n_occ and merged_occ[j][1] <= start:
                j += 1
            new_start, new_end, new_rep = start, end, rep
            k = j
            while k < n_occ and merged_occ[k][0] < new_end:
                v_start, v_end = merged_occ[k]
                # Preserve whole-URL scrubbing when the secret IS the entire URL so
                # ``config_tier=False`` spans can still keep the host/path while
                # ``config_tier=True`` replaces the scrubbed URL via ``_scrubbed_form``.
                if url_span is not None and (v_start, v_end) == url_span:
                    k += 1
                    continue
                if v_start < new_start or v_end > new_end:
                    new_start = min(new_start, v_start)
                    new_end = max(new_end, v_end)
                    new_rep = "[REDACTED]"
                k += 1
            widened.append((new_start, new_end, new_rep))
        merged = _merge_pattern_spans(widened)
    else:
        merged = _merge_pattern_spans([(s, e, r) for s, e, r, _ in entries])
    parts: list[str] = []
    last = 0
    for start, end, rep in merged:
        parts.append(text[last:start])
        parts.append(rep)
        last = end
    parts.append(text[last:])
    return "".join(parts)


def _scrub_patterns(text: str) -> str:
    """The pattern passes: private keys, URL credentials, token prefixes, ``key=value`` secrets.
    The random-token pass is not one of them: it runs last in ``redact_value``, after each value
    that has a name or a mark, and after ``key=value``, whose value it would cut."""
    return _apply_spans_with_secret_union(text, _scrub_pattern_entries(text), ())


def redact_value(
    value: str | BaseException,
    *,
    extra_secrets: Collection[str] = (),
    environ: Mapping[str, str] | None = None,
    config_tier: bool = True,
) -> str:
    """Scrub URLs, protocol secrets, emails, extra values, and the values of declared variables.

    The value of a declared variable prints ``[REDACTED:<NAME>]``, a hit by pattern, by a random
    token or by an extra value ``[REDACTED]``. ``config_tier=False`` hides the secret values
    only: the labels of spans and metrics keep the values of the other declared variables.
    """
    text = f"{type(value).__name__}: {value}" if isinstance(value, BaseException) else str(value)
    with _REDACTION_LOCK:
        snapshot = _snapshot_locked()
        sensitive, declared = set(_REGISTERED_SENSITIVE_KEYS), set(_REGISTERED_DECLARED_KEYS)
    if environ is not None:
        secrets, config = _collect_redaction_values(
            environ, explicit_keys=sensitive, declared_keys=declared
        )
        snapshot = _build_redaction(
            _by_value([*snapshot.secrets.items(), *secrets.items()]),
            _by_value([*snapshot.config.items(), *config.items()]),
        )
    expanded_extra: set[str] = set()
    for raw_sec in extra_secrets:
        if raw_sec:
            expanded_extra.add(raw_sec)
            expanded_extra.update(_extract_url_secrets(raw_sec))
    scrubbed = _apply_spans_with_secret_union(
        text,
        _scrub_pattern_entries(text),
        (*snapshot.secrets.keys(), *expanded_extra),
    )
    scrubbed = _sub_secrets(snapshot.secret_res, scrubbed)
    # One value after the other, the longest first, as for the declared secrets: one regex over
    # all of them takes the leftmost match, and leaves part of a value that overlaps it.
    scrubbed = _sub_secrets(
        [
            (re.compile(_alternation([extra])), None)
            for extra in sorted(expanded_extra, key=lambda v: (-len(v), v))
        ],
        scrubbed,
    )
    if config_tier:
        scrubbed = _sub_values(snapshot.config_re, snapshot.config, scrubbed)
    scrubbed = _RANDOM_TOKEN_RE.sub(_sub_random_token, scrubbed)
    return _sub_emails(scrubbed)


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


def safe_request_id(raw: Any) -> str | None:
    cleaned = str(raw).strip() if raw is not None else ""
    if cleaned and _REQUEST_ID_SAFE_RE.fullmatch(cleaned):
        return cleaned
    return None


def current_request_id() -> str | None:
    if (rid := REQUEST_ID_VAR.get()) is not None:
        return safe_request_id(rid)
    return safe_request_id(merged_log_context().get("request_id"))


@contextmanager
def bind_request_id(request_id: str | None = None) -> Iterator[str]:
    rid = safe_request_id(request_id) or str(uuid.uuid4())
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
        safe_rid = safe_request_id(clean["request_id"]) or str(uuid.uuid4())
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


def is_sensitive_log_key(key: str) -> bool:
    if SECRET_LOG_KEY_RE.fullmatch(key):
        return True
    upper = key.upper()
    if upper in sensitive_shared_env_names():
        return True
    with _REDACTION_LOCK:
        return upper in {k.upper() for k in _REGISTERED_SENSITIVE_KEYS}

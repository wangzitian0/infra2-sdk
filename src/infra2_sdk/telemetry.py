"""Process telemetry from the standard OpenTelemetry variables, log context, and redaction."""

from __future__ import annotations

import html
import json
import logging
import math
import os
import re
import signal
import threading
import urllib.request
import uuid
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager
from typing import Any, Self

from infra2_sdk import _core, _telemetry_runtime
from infra2_sdk.config import EnvironmentManifest

_LOGGER = logging.getLogger(__name__)
_OPENPANEL_PII_KEY_RE = re.compile(
    r"(?:e[-_]?mail|amount|balance|account[-_]?number|acct|iban|card[-_]?number|"
    r"ssn|phone|password|passwd|secret|token|api[-_]?key|access[-_]?key|"
    r"credential|authorization|cookie|database_url|redis_url)",
    re.I,
)
_OPENPANEL_EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
_OPENPANEL_ACCOUNT_DIGITS_RE = re.compile(r"^\d{8,}$")


class Telemetry:
    """The telemetry of a process. As a context manager, it ends a worker cleanly.

    ``with Telemetry.init("worker"):`` sends the buffered telemetry at the end of the
    block. In the main thread, SIGTERM calls ``on_sigterm`` once, ends the block and exits
    with code 143. OpenTelemetry shuts down its providers when the process exits.
    """

    def __init__(self, *, enabled: bool, on_sigterm: Callable[[], Any] | None = None) -> None:
        self._enabled = enabled
        self._on_sigterm = on_sigterm
        self._previous_handler: Any = None
        self._handles_sigterm = False
        self._stopping = False

    @classmethod
    def init(
        cls,
        name: str,
        *,
        manifest: EnvironmentManifest | None = None,
        log_level: int | None = logging.INFO,
        on_sigterm: Callable[[], Any] | None = None,
    ) -> Self:
        """Start the redaction, the JSON logs and the OpenTelemetry export of this process.

        The standard OpenTelemetry variables configure the export. Without an OTLP
        endpoint, nothing is exported. A provider that the application set stays. Use the
        ``opentelemetry`` API for spans and metrics. ``log_level=None`` leaves the logging
        configuration as it is. ``manifest`` names more variables to redact.
        """
        keys = manifest._sensitive_env_names() if manifest is not None else ()
        enabled = _telemetry_runtime.start_process(name, sensitive_keys=keys, log_level=log_level)
        return cls(enabled=enabled, on_sigterm=on_sigterm)

    @property
    def enabled(self) -> bool:
        """True when this process exports telemetry."""
        return self._enabled

    def force_flush(self, timeout_millis: int = 5_000) -> bool:
        """Send the buffered spans, metrics and logs. False when they are not sent in time."""
        return _telemetry_runtime.flush_pipeline(timeout_millis / 1000)

    @staticmethod
    def set_log_context(**fields: Any) -> dict[str, Any]:
        """Set structured context fields onto JSON logs and OTLP logs in the active context."""
        prev = dict(_core.LOG_CONTEXT_VAR.get() or {})
        clean = {k: v for k, v in fields.items() if v is not None}
        if "request_id" in clean:
            safe_rid = _core.safe_request_id(clean["request_id"]) or str(uuid.uuid4())
            clean["request_id"] = safe_rid
            _core.REQUEST_ID_VAR.set(safe_rid)
        merged = {**prev, **clean}
        _core.LOG_CONTEXT_VAR.set(merged)
        return dict(merged)

    @staticmethod
    def get_log_context() -> dict[str, Any]:
        """Return active structured context fields for JSON logs and OTLP logs."""
        return _core.merged_log_context()

    @staticmethod
    def clear_log_context() -> None:
        """Clear SDK structured log context fields from the active execution context."""
        _core.LOG_CONTEXT_VAR.set(None)
        _core.REQUEST_ID_VAR.set(None)

    def __enter__(self) -> Self:
        self._stopping = False
        if threading.current_thread() is threading.main_thread():
            self._previous_handler = signal.signal(signal.SIGTERM, self._handle_sigterm)
            self._handles_sigterm = True
        return self

    def _handle_sigterm(self, signum: int, _frame: Any) -> None:
        if self._stopping:
            return
        self._stopping = True
        if self._on_sigterm is not None:
            self._on_sigterm()
        raise SystemExit(128 + signum)

    def __exit__(self, *_exc: object) -> bool:
        # A second SIGTERM must not stop the flush.
        self._stopping = True
        try:
            self.force_flush()
        finally:
            if self._handles_sigterm:
                signal.signal(signal.SIGTERM, self._previous_handler)
                self._handles_sigterm = False
        return False


def current_request_id() -> str | None:
    """Return the active request ID bound to the current execution context."""
    return _core.current_request_id()


@contextmanager
def bind_log_context(**fields: Any) -> Iterator[dict[str, Any]]:
    """Bind structured context fields onto JSON logs, OTLP logs, and request correlation."""
    with _core.bind_log_context(**fields) as bound:
        yield bound


def redact(value: str | BaseException, *, extra_secrets: Collection[str] = ()) -> str:
    """Redact credentials, URL passwords, tokens, emails, and init-cached secret values."""
    return _core.redact_value(value, extra_secrets=extra_secrets)


def _is_pii_value(value: str) -> bool:
    stripped = value.strip()
    if _OPENPANEL_EMAIL_RE.match(stripped):
        return True
    compact = stripped.replace(" ", "").replace("-", "")
    return bool(_OPENPANEL_ACCOUNT_DIGITS_RE.match(compact))


def _resolve_openpanel_target(
    client_id: str | None,
    api_url: str | None,
    *,
    caller: str,
) -> tuple[str, str] | None:
    resolved_client_id = (
        client_id
        if client_id is not None
        else os.environ.get(_core.RuntimeEnvKey.OPENPANEL_CLIENT_ID.value, "")
    ).strip()
    resolved_api_url = (
        api_url
        if api_url is not None
        else os.environ.get(_core.RuntimeEnvKey.OPENPANEL_API_URL.value, "")
    ).strip()
    if not resolved_client_id or not resolved_api_url:
        return None
    try:
        _core.validate_http_url(resolved_api_url, label="api_url", allow_fragment=False)
    except ValueError as exc:
        _LOGGER.warning("OpenPanel %s ignored invalid api_url: %s", caller, _core.redact_value(exc))
        return None
    return resolved_client_id, resolved_api_url


def _resolve_openpanel_environment(environment: str | None) -> str:
    if environment is not None:
        return environment.strip()
    if op_env := os.environ.get(_core.RuntimeEnvKey.OPENPANEL_ENVIRONMENT.value, "").strip():
        return op_env
    if raw_env := os.environ.get(_core.RuntimeEnvKey.ENVIRONMENT.value, "").strip():
        try:
            return _core.resolve_tier(raw_env).value
        except ValueError:
            return raw_env
    return ""


def _sanitize_event_properties(
    properties: Mapping[str, Any] | None,
    *,
    environment: str,
    default_source: str = "backend",
) -> dict[str, str | int | float | bool]:
    safe: dict[str, str | int | float | bool] = {"source": default_source}
    if environment:
        safe["deployment_environment"] = environment
    if not properties:
        return safe
    for raw_key, value in properties.items():
        key = str(raw_key).strip()
        if not key or value is None or _OPENPANEL_PII_KEY_RE.search(key):
            continue
        if isinstance(value, (bool, int)) or (isinstance(value, float) and math.isfinite(value)):
            safe[key] = value
        elif isinstance(value, str):
            if _is_pii_value(value):
                continue
            safe[key] = _core.redact_value(value)
    return safe


def _post_openpanel_event(
    endpoint: str,
    client_id: str,
    payload: dict[str, Any],
    timeout_seconds: float,
) -> bool:
    try:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            endpoint,
            data=data,
            headers={
                "Content-Type": "application/json",
                "openpanel-client-id": client_id,
                "User-Agent": _core.default_user_agent(),
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:  # noqa: S310
            return 200 <= getattr(resp, "status", 200) < 300
    except Exception as exc:  # noqa: BLE001
        _LOGGER.debug(
            "OpenPanel track_event failed for %r: %s",
            payload.get("payload", {}).get("name"),
            _core.redact_value(exc),
        )
        return False


def track_event(
    name: str,
    properties: Mapping[str, Any] | None = None,
    *,
    profile_id: str | None = None,
    client_id: str | None = None,
    api_url: str | None = None,
    environment: str | None = None,
    timeout_seconds: float = 5.0,
    background: bool = True,
) -> bool:
    """Emit one OpenPanel product-analytics event without blocking or leaking PII.

    Reads ``OPENPANEL_CLIENT_ID``, ``OPENPANEL_API_URL``, and ``OPENPANEL_ENVIRONMENT``
    (falling back to ``ENVIRONMENT``) when keyword arguments are omitted. Returns
    ``False`` as a no-op when unconfigured or when ``api_url`` is not ``http``/``https``.
    """
    cleaned_name = str(name or "").strip()
    target = _resolve_openpanel_target(client_id, api_url, caller="track_event")
    if not cleaned_name or target is None:
        return False
    resolved_client_id, resolved_api_url = target

    try:
        validated_timeout = _core.validate_positive_float(timeout_seconds, label="timeout_seconds")
    except (TypeError, ValueError) as exc:
        _LOGGER.warning("OpenPanel track_event ignored invalid timeout_seconds: %s", exc)
        return False

    resolved_env = _resolve_openpanel_environment(environment)

    inner: dict[str, Any] = {
        "name": cleaned_name,
        "properties": _sanitize_event_properties(properties, environment=resolved_env),
    }
    if profile_id and str(profile_id).strip():
        inner["profileId"] = str(profile_id).strip()

    endpoint = f"{resolved_api_url.rstrip('/')}/track"
    body: dict[str, Any] = {"type": "track", "payload": inner}
    if background:
        threading.Thread(
            target=_post_openpanel_event,
            args=(endpoint, resolved_client_id, body, validated_timeout),
            name="infra2-openpanel-track",
            daemon=True,
        ).start()
        return True
    return _post_openpanel_event(endpoint, resolved_client_id, body, validated_timeout)


def openpanel_script_snippet(
    *,
    client_id: str | None = None,
    api_url: str | None = None,
    script_url: str | None = None,
    environment: str | None = None,
    service: str | None = None,
    global_properties: Mapping[str, Any] | None = None,
    track_screen_views: bool = True,
) -> str:
    """Build the HTML `<script>` snippet that initializes browser OpenPanel `op1.js`.

    Reads `OPENPANEL_CLIENT_ID`, `OPENPANEL_API_URL`, `OPENPANEL_SCRIPT_URL`
    (default `<api_url>/op1.js`), and `OPENPANEL_ENVIRONMENT` (with `ENVIRONMENT`
    fallback) when omitted. Emits `window.op('setGlobalProperties', ...)` separately from
    `window.op('init', ...)` because `op1.js` v1.x ignores `globalProperties` in `init`.
    Returns `""` when unconfigured or when `api_url`/`script_url` is invalid.
    """
    target = _resolve_openpanel_target(client_id, api_url, caller="snippet")
    if target is None:
        return ""
    resolved_client_id, resolved_api_url = target

    resolved_script_url = (
        script_url
        if script_url is not None
        else os.environ.get(_core.RuntimeEnvKey.OPENPANEL_SCRIPT_URL.value, "")
    ).strip() or f"{resolved_api_url.rstrip('/')}/op1.js"

    try:
        _core.validate_http_url(resolved_script_url, label="script_url", allow_fragment=False)
    except ValueError as exc:
        _LOGGER.warning(
            "OpenPanel snippet ignored invalid script_url: %s",
            _core.redact_value(exc),
        )
        return ""

    resolved_env = _resolve_openpanel_environment(environment)
    props_in = dict(global_properties or {})
    if service is not None and service.strip():
        props_in["service"] = service.strip()
    merged_props = _sanitize_event_properties(
        props_in,
        environment=resolved_env,
        default_source="frontend",
    )

    init_json = json.dumps(
        {
            "clientId": resolved_client_id,
            "apiUrl": resolved_api_url,
            "trackScreenViews": bool(track_screen_views),
        }
    ).replace("<", "\\u003c")
    props_json = json.dumps(merged_props).replace("<", "\\u003c")
    return (
        "<script>"
        "window.op=window.op||function(){(window.op.q=window.op.q||[]).push([].slice.call(arguments));};"
        f"window.op('init',{init_json});"
        f"window.op('setGlobalProperties',{props_json});"
        "</script>"
        f'<script async defer src="{html.escape(resolved_script_url, quote=True)}"></script>'
    )


def browser_otel_script_snippet(
    *,
    endpoint: str | None = None,
    service: str | None = None,
    environment: str | None = None,
    git_sha: str | None = None,
) -> str:
    """Build the HTML `<script>` snippet that emits a browser page-load OTLP/HTTP trace span.

    Reads ``NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT``, ``NEXT_PUBLIC_DEPLOYMENT_ENVIRONMENT``
    (fallback ``ENVIRONMENT``), ``OTEL_SERVICE_NAME``, and ``NEXT_PUBLIC_GIT_SHA`` (fallback
    ``GIT_COMMIT_SHA``) when omitted. Returns ``""`` when unconfigured or invalid.
    """
    raw_endpoint = (
        endpoint
        if endpoint is not None
        else os.environ.get(_core.RuntimeEnvKey.NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT.value, "")
    ).strip()
    if not raw_endpoint:
        return ""
    try:
        _core.validate_http_url(raw_endpoint, label="browser_otel_endpoint", allow_fragment=False)
    except ValueError as exc:
        _LOGGER.warning(
            "Browser OTel snippet ignored invalid endpoint: %s",
            _core.redact_value(exc),
        )
        return ""

    clean_endpoint = raw_endpoint.rstrip("/")
    traces_url = (
        clean_endpoint if clean_endpoint.endswith("/v1/traces") else f"{clean_endpoint}/v1/traces"
    )
    resolved_service = (
        service
        if service is not None
        else os.environ.get(_core.RuntimeEnvKey.OTEL_SERVICE_NAME.value, "")
    ).strip() or "browser-app"
    resolved_env = (
        environment
        if environment is not None
        else os.environ.get(_core.RuntimeEnvKey.NEXT_PUBLIC_DEPLOYMENT_ENVIRONMENT.value, "")
    ).strip() or _resolve_openpanel_environment(None)
    resolved_sha = (
        git_sha
        if git_sha is not None
        else os.environ.get(_core.RuntimeEnvKey.NEXT_PUBLIC_GIT_SHA.value, "")
        or os.environ.get(_core.RuntimeEnvKey.GIT_COMMIT_SHA.value, "")
    ).strip()

    attrs = [
        {"key": "service.name", "value": {"stringValue": resolved_service}},
        {"key": "deployment.environment.name", "value": {"stringValue": resolved_env}},
        {"key": "telemetry.sdk.name", "value": {"stringValue": "infra2-browser-otel"}},
    ]
    if resolved_sha and resolved_sha.lower() != "unknown":
        attrs.append({"key": "git.commit.sha", "value": {"stringValue": resolved_sha}})

    url_json = json.dumps(traces_url).replace("<", "\\u003c")
    attrs_json = json.dumps(attrs).replace("<", "\\u003c")
    return (
        "<script>"
        "(function(){"
        "function hex(n){"
        "var b=new Uint8Array(n/2);"
        "if(window.crypto&&window.crypto.getRandomValues){window.crypto.getRandomValues(b);}"
        "else{for(var i=0;i<b.length;i++)b[i]=Math.floor(Math.random()*256);}"
        "return Array.prototype.map.call(b,function(x){"
        "return ('0'+x.toString(16)).slice(-2);}).join('');"
        "}"
        "var now=String(Date.now()*1000000);"
        "var body=JSON.stringify({resourceSpans:[{resource:{attributes:"
        f"{attrs_json}"
        "},scopeSpans:[{scope:{name:'infra2.browser'},spans:[{traceId:hex(32),spanId:hex(16),"
        "name:'browser.page_load',kind:1,startTimeUnixNano:now,endTimeUnixNano:now,"
        "attributes:[{key:'url.path',value:{stringValue:"
        "String(window.location&&window.location.pathname||'/')}}]}]}]}]});"
        f"fetch({url_json},{{method:'POST',headers:{{'Content-Type':'application/json'}},"
        "body:body,keepalive:true}).catch(function(){});"
        "})();"
        "</script>"
    )


def __dir__() -> list[str]:
    return sorted(__all__)


__all__ = (
    "Telemetry",
    "bind_log_context",
    "browser_otel_script_snippet",
    "current_request_id",
    "openpanel_script_snippet",
    "redact",
    "track_event",
)

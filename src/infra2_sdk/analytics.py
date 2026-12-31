"""Pure-stdlib product analytics client (OpenPanel ``/track``) with bounded background queue."""

from __future__ import annotations

import atexit
import contextlib
import json
import logging
import math
import os
import re
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from collections.abc import Collection, Mapping
from typing import Any

from infra2_sdk import _core

_LOGGER = logging.getLogger(__name__)
_OPENPANEL_PII_KEY_RE = re.compile(
    r"(?:e[-_]?mail|password|passwd|secret|token|api[-_]?key|access[-_]?key|"
    r"credential|authorization|cookie|database_url|redis_url)",
    re.I,
)
_OPENPANEL_EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")

_QUEUE_MAXSIZE = 1024
_FAILURE_WARN_INTERVAL_SECONDS = 300.0
_COND = threading.Condition()
_QUEUE: deque[tuple[str, str, dict[str, Any], float, str]] = deque()
_IN_FLIGHT = 0
_WORKER_STARTED = False
_ATEXIT_REGISTERED = False
_WARN_LOCK = threading.Lock()
_LAST_FAILURE_WARN_AT: float | None = None


def _is_pii_value(value: str) -> bool:
    return bool(_OPENPANEL_EMAIL_RE.match(value.strip()))


def _compile_sensitive_keys_re(sensitive_keys: Collection[str]) -> re.Pattern[str] | None:
    cleaned = [k.strip() for k in sensitive_keys if isinstance(k, str) and k.strip()]
    if not cleaned:
        return None
    return re.compile("(?:" + "|".join(re.escape(k) for k in cleaned) + ")", re.I)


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
    return _core.environment_name(
        os.environ.get(_core.RuntimeEnvKey.ENVIRONMENT.value, ""),
        github_actions=_core.is_github_actions(
            os.environ.get(_core.RuntimeEnvKey.GITHUB_ACTIONS.value)
        ),
    )


def _sanitize_profile_id(profile_id: str | None) -> str | None:
    if not profile_id:
        return None
    cleaned = str(profile_id).strip()
    if not cleaned or _is_pii_value(cleaned):
        return None
    if _core.redact_value(cleaned, config_tier=False) != cleaned:
        return None
    return cleaned


def _sanitize_event_properties(
    properties: Mapping[str, Any] | None,
    *,
    environment: str,
    default_source: str = "backend",
    sensitive_keys: Collection[str] = (),
) -> dict[str, str | int | float | bool]:
    safe: dict[str, str | int | float | bool] = {"source": default_source}
    if environment:
        safe["deployment_environment"] = environment
    if not properties:
        return safe
    extra_sensitive_re = _compile_sensitive_keys_re(sensitive_keys)
    for raw_key, value in properties.items():
        key = str(raw_key).strip()
        if (
            not key
            or value is None
            or _OPENPANEL_PII_KEY_RE.search(key)
            or (extra_sensitive_re is not None and extra_sensitive_re.search(key))
            or _core.is_sensitive_log_key(key)
        ):
            continue
        if isinstance(value, (bool, int)) or (isinstance(value, float) and math.isfinite(value)):
            safe[key] = value
        elif isinstance(value, str):
            if _is_pii_value(value):
                continue
            safe[key] = _core.redact_value(value, config_tier=False)
    return safe


def _warn_delivery_failure(reason: str) -> None:
    """Log one WARNING per interval without event data when delivery fails."""
    global _LAST_FAILURE_WARN_AT
    with _WARN_LOCK:
        now = time.monotonic()
        should_warn = (
            _LAST_FAILURE_WARN_AT is None
            or now < _LAST_FAILURE_WARN_AT
            or (now - _LAST_FAILURE_WARN_AT) >= _FAILURE_WARN_INTERVAL_SECONDS
        )
        if should_warn:
            _LAST_FAILURE_WARN_AT = now
    if should_warn:
        _LOGGER.warning("OpenPanel event delivery failed (%s)", reason)


def _post_openpanel_event(
    endpoint: str,
    client_id: str,
    payload: dict[str, Any],
    timeout_seconds: float,
    client_secret: str = "",
) -> bool:
    try:
        data = json.dumps(payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "openpanel-client-id": client_id,
            "User-Agent": _core.default_user_agent(),
        }
        if client_secret:
            headers["openpanel-client-secret"] = client_secret
        req = urllib.request.Request(
            endpoint,
            data=data,
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:  # noqa: S310
            status = getattr(resp, "status", 200)
            if 200 <= status < 300:
                return True
            _warn_delivery_failure(f"HTTP {status}")
            _LOGGER.debug("OpenPanel track_event failed with HTTP %s", status)
            return False
    except urllib.error.HTTPError as exc:
        with contextlib.suppress(Exception):
            exc.close()
        _warn_delivery_failure(f"HTTP {exc.code}")
        _LOGGER.debug("OpenPanel track_event failed with HTTP %s", exc.code)
        return False
    except Exception as exc:  # noqa: BLE001
        if isinstance(exc, urllib.error.URLError) and exc.reason is not None:
            err_type = f"URLError ({type(exc.reason).__name__})"
        else:
            err_type = type(exc).__name__
        _warn_delivery_failure(err_type)
        _LOGGER.debug("OpenPanel track_event failed: %s", _core.redact_value(exc))
        return False


def _worker_loop() -> None:
    global _IN_FLIGHT
    while True:
        with _COND:
            while not _QUEUE:
                _COND.wait()
            item = _QUEUE.popleft()
            _IN_FLIGHT += 1
        try:
            _post_openpanel_event(*item)
        finally:
            with _COND:
                _IN_FLIGHT -= 1
                if not _QUEUE and _IN_FLIGHT == 0:
                    _COND.notify_all()


def _ensure_worker_locked() -> None:
    """Start the bounded analytics worker thread and register exit flush lazily on first use."""
    global _ATEXIT_REGISTERED, _WORKER_STARTED
    if not _WORKER_STARTED:
        threading.Thread(target=_worker_loop, name="infra2-openpanel-worker", daemon=True).start()
        _WORKER_STARTED = True
    if not _ATEXIT_REGISTERED:
        atexit.register(_flush_analytics)
        _ATEXIT_REGISTERED = True


def _flush_analytics() -> None:
    """Block up to 5 s until queued background events are sent: at exit and at shutdown."""
    deadline = time.monotonic() + 5.0
    with _COND:
        while (_QUEUE or _IN_FLIGHT > 0) and (remaining := deadline - time.monotonic()) > 0:
            _COND.wait(timeout=remaining)


def track_event(
    name: str,
    properties: Mapping[str, Any] | None = None,
    *,
    profile_id: str | None = None,
    client_id: str | None = None,
    client_secret: str | None = None,
    api_url: str | None = None,
    environment: str | None = None,
    sensitive_keys: Collection[str] = (),
    timeout_seconds: float = 5.0,
    background: bool = True,
) -> bool:
    """Emit one OpenPanel product-analytics event without blocking or leaking secrets/emails.

    Reads ``OPENPANEL_CLIENT_ID``, ``OPENPANEL_CLIENT_SECRET``, ``OPENPANEL_API_URL``, and
    ``OPENPANEL_ENVIRONMENT`` (falling back to ``ENVIRONMENT``) when keyword arguments are omitted.
    Sends ``openpanel-client-secret`` only when non-empty. Pass ``sensitive_keys`` to drop
    additional application-specific property names (case-insensitive substring match,
    regex-escaped). Returns ``False`` as a no-op when unconfigured or when ``api_url`` is not
    ``http``/``https``.
    """
    cleaned_name = str(name or "").strip()
    target = _resolve_openpanel_target(client_id, api_url, caller="track_event")
    if not cleaned_name or target is None:
        return False
    resolved_client_id, resolved_api_url = target
    resolved_client_secret = (
        client_secret
        if client_secret is not None
        else os.environ.get(_core.RuntimeEnvKey.OPENPANEL_CLIENT_SECRET.value, "")
    ).strip()

    try:
        validated_timeout = _core.validate_positive_float(timeout_seconds, label="timeout_seconds")
    except (TypeError, ValueError) as exc:
        _LOGGER.warning("OpenPanel track_event ignored invalid timeout_seconds: %s", exc)
        return False

    resolved_env = _resolve_openpanel_environment(environment)

    inner: dict[str, Any] = {
        "name": cleaned_name,
        "properties": _sanitize_event_properties(
            properties,
            environment=resolved_env,
            sensitive_keys=sensitive_keys,
        ),
    }
    if safe_pid := _sanitize_profile_id(profile_id):
        inner["profileId"] = safe_pid

    endpoint = f"{resolved_api_url.rstrip('/')}/track"
    body: dict[str, Any] = {"type": "track", "payload": inner}
    if background:
        with _COND:
            if len(_QUEUE) >= _QUEUE_MAXSIZE:
                _QUEUE.popleft()
                _LOGGER.debug(
                    "OpenPanel analytics queue full (%d); dropped oldest event", _QUEUE_MAXSIZE
                )
            _QUEUE.append(
                (endpoint, resolved_client_id, body, validated_timeout, resolved_client_secret)
            )
            _ensure_worker_locked()
            _COND.notify()
        return True
    return _post_openpanel_event(
        endpoint, resolved_client_id, body, validated_timeout, resolved_client_secret
    )


def __dir__() -> list[str]:
    return sorted(__all__)


__all__ = ("track_event",)

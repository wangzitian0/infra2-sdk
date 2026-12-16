"""Outbound httpx client factories with correlation propagation, retries, and rate limiting."""

from __future__ import annotations

import asyncio
import inspect
import math
import threading
import time
from collections import deque
from collections.abc import Callable, Collection, Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

from opentelemetry import propagate

from infra2_sdk._core import (
    TRANSIENT_HTTP_STATUSES,
    default_user_agent,
    is_transient_http_transport_error,
    require_optional,
    validate_positive_float,
)
from infra2_sdk.telemetry import current_request_id

_IDEMPOTENT_METHODS: frozenset[str] = frozenset({"GET", "HEAD", "PUT", "DELETE", "OPTIONS"})


def _inject_correlation_headers(headers: Any) -> None:
    if "X-Request-ID" not in headers and (rid := current_request_id()):
        headers["X-Request-ID"] = rid
    propagate.inject(headers)


def _header_retry_after(headers: Any) -> str:
    if headers is None:
        return ""
    if isinstance(headers, Mapping):
        for key, value in headers.items():
            if str(key).lower() == "retry-after":
                return str(value or "").strip()
        return ""
    return str(headers.get("retry-after") or headers.get("Retry-After") or "").strip()


def _retry_delay(
    headers: Any,
    attempt: int,
    *,
    backoff_base: float,
    max_backoff: float,
) -> float:
    raw = _header_retry_after(headers)
    if raw:
        try:
            delay_val = float(raw)
            if math.isfinite(delay_val):
                return min(max_backoff, max(0.0, delay_val))
        except ValueError:
            try:
                dt = parsedate_to_datetime(raw)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=UTC)
                return min(max_backoff, max(0.0, (dt - datetime.now(UTC)).total_seconds()))
            except (TypeError, ValueError, OverflowError):
                pass
    return min(max_backoff, backoff_base * (2 ** min(attempt, 60)))


def _effective_attempts(
    httpx: Any,
    request: Any,
    max_attempts: int,
    retry_non_idempotent: bool,
) -> int:
    if max_attempts <= 1:
        return 1
    if not isinstance(request.stream, httpx.ByteStream):
        return 1
    if retry_non_idempotent or request.method.strip().upper() in _IDEMPOTENT_METHODS:
        return max_attempts
    return 1


def _validate_retry_options(
    *,
    max_attempts: int,
    backoff_base: float,
    max_backoff: float,
    around_attempt: Callable[[int, Callable[[], Any]], Any] | None = None,
    should_retry_response: Callable[[Any], bool] | None = None,
    sleep: Callable[[float], Any] | None = None,
) -> None:
    if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")
    if isinstance(backoff_base, bool) or not math.isfinite(backoff_base) or backoff_base < 0:
        raise ValueError("backoff_base must be non-negative")
    if isinstance(max_backoff, bool) or not math.isfinite(max_backoff) or max_backoff < 0:
        raise ValueError("max_backoff must be non-negative")
    for label, hook in (
        ("around_attempt", around_attempt),
        ("should_retry_response", should_retry_response),
        ("sleep", sleep),
    ):
        if hook is not None and not callable(hook):
            raise TypeError(f"{label} must be callable")


def _build_retry_transport(
    httpx: Any,
    inner: Any,
    *,
    async_client: bool,
    max_attempts: int,
    retry_statuses: Collection[int],
    backoff_base: float,
    max_backoff: float,
    retry_non_idempotent: bool,
    around_attempt: Callable[[int, Callable[[], Any]], Any] | None = None,
    should_retry_response: Callable[[Any], bool] | None = None,
    sleep: Callable[[float], Any] | None = None,
) -> Any:
    statuses = frozenset(int(code) for code in retry_statuses)
    needs_read = around_attempt is not None or should_retry_response is not None

    def _exc_delay(exc: Exception, attempt: int, attempts: int) -> float | None:
        if not is_transient_http_transport_error(exc) or attempt + 1 >= attempts:
            return None
        return _retry_delay(None, attempt, backoff_base=backoff_base, max_backoff=max_backoff)

    def _resp_delay(resp: Any, attempt: int, attempts: int) -> float | None:
        if attempt + 1 >= attempts:
            return None
        should_retry = int(resp.status_code) in statuses or (
            should_retry_response is not None and bool(should_retry_response(resp))
        )
        if not should_retry:
            return None
        return _retry_delay(
            resp.headers, attempt, backoff_base=backoff_base, max_backoff=max_backoff
        )

    if async_client:

        class _AsyncRetryTransport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: Any) -> Any:
                attempts = _effective_attempts(httpx, request, max_attempts, retry_non_idempotent)
                sleep_fn = sleep or asyncio.sleep
                for attempt in range(attempts):

                    async def _send_once() -> Any:
                        resp = await inner.handle_async_request(request)
                        if needs_read:
                            try:
                                await resp.aread()
                            except Exception:
                                await resp.aclose()
                                raise
                        return resp

                    try:
                        resp = (
                            await around_attempt(attempt + 1, _send_once)
                            if around_attempt is not None
                            else await _send_once()
                        )
                    except Exception as exc:
                        if (wait := _exc_delay(exc, attempt, attempts)) is None:
                            raise
                        await sleep_fn(wait)
                        continue
                    if (wait := _resp_delay(resp, attempt, attempts)) is None:
                        return resp
                    await resp.aclose()
                    await sleep_fn(wait)
                raise AssertionError("unreachable")  # pragma: no cover

            async def aclose(self) -> None:
                await inner.aclose()

        return _AsyncRetryTransport()

    class _SyncRetryTransport(httpx.BaseTransport):
        def handle_request(self, request: Any) -> Any:
            attempts = _effective_attempts(httpx, request, max_attempts, retry_non_idempotent)
            sleep_fn = sleep or time.sleep
            for attempt in range(attempts):

                def _send_once() -> Any:
                    resp = inner.handle_request(request)
                    if needs_read:
                        try:
                            resp.read()
                        except Exception:
                            resp.close()
                            raise
                    return resp

                try:
                    resp = (
                        around_attempt(attempt + 1, _send_once)
                        if around_attempt is not None
                        else _send_once()
                    )
                except Exception as exc:
                    if (wait := _exc_delay(exc, attempt, attempts)) is None:
                        raise
                    sleep_fn(wait)
                    continue
                if (wait := _resp_delay(resp, attempt, attempts)) is None:
                    return resp
                resp.close()
                sleep_fn(wait)
            raise AssertionError("unreachable")  # pragma: no cover

        def close(self) -> None:
            inner.close()

    return _SyncRetryTransport()


def _build_httpx_client(
    *,
    async_client: bool,
    timeout: float,
    connect_timeout: float | None,
    max_connections: int,
    max_keepalive_connections: int,
    base_url: str,
    headers: Mapping[str, str] | None,
    user_agent: str,
    verify: Any,
    follow_redirects: bool,
    propagate_trace: bool,
    max_attempts: int,
    retry_statuses: Collection[int],
    backoff_base: float,
    max_backoff: float,
    retry_non_idempotent: bool,
    around_attempt: Callable[[int, Callable[[], Any]], Any] | None = None,
    should_retry_response: Callable[[Any], bool] | None = None,
    sleep: Callable[[float], Any] | None = None,
    transport: Any | None,
    **client_kwargs: Any,
) -> Any:
    timeout = validate_positive_float(timeout, label="timeout")
    eff_connect = (
        min(5.0, float(timeout))
        if connect_timeout is None
        else validate_positive_float(connect_timeout, label="connect_timeout")
    )
    if isinstance(max_connections, bool) or max_connections < 1:
        raise ValueError("max_connections must be at least 1")
    if (
        isinstance(max_keepalive_connections, bool)
        or max_keepalive_connections < 0
        or max_keepalive_connections > max_connections
    ):
        raise ValueError("max_keepalive_connections must be between 0 and max_connections")
    _validate_retry_options(
        max_attempts=max_attempts,
        backoff_base=backoff_base,
        max_backoff=max_backoff,
        around_attempt=around_attempt,
        should_retry_response=should_retry_response,
        sleep=sleep,
    )

    httpx = require_optional("httpx", extra="http")
    limits = httpx.Limits(
        max_connections=max_connections,
        max_keepalive_connections=max_keepalive_connections,
    )
    timeout_cfg = httpx.Timeout(timeout, connect=eff_connect)
    client_cls = httpx.AsyncClient if async_client else httpx.Client

    extra = dict(client_kwargs)
    caller_hooks = extra.pop("event_hooks", None)
    merged_hooks: dict[str, list[Any]] = {}
    if isinstance(caller_hooks, Mapping):
        for event_name, handlers in caller_hooks.items():
            merged_hooks[event_name] = list(handlers)
    if propagate_trace:
        if async_client:

            async def _hook(request: Any) -> None:
                _inject_correlation_headers(request.headers)
        else:

            def _hook(request: Any) -> None:
                _inject_correlation_headers(request.headers)

        merged_hooks["request"] = [_hook, *merged_hooks.get("request", [])]

    merged_headers = httpx.Headers(headers or {})
    if "user-agent" not in merged_headers:
        merged_headers["User-Agent"] = user_agent or default_user_agent()
    client_kw: dict[str, Any] = {
        "timeout": timeout_cfg,
        "limits": limits,
        "verify": verify,
        "headers": merged_headers,
        "follow_redirects": follow_redirects,
    }
    if base_url:
        client_kw["base_url"] = base_url
    if merged_hooks:
        client_kw["event_hooks"] = merged_hooks
    if transport is not None:
        client_kw["transport"] = transport
    client_kw.update(extra)

    client = client_cls(**client_kw)
    if max_attempts > 1 or around_attempt is not None or should_retry_response is not None:

        def _wrap(tr: Any) -> Any:
            return _build_retry_transport(
                httpx,
                tr,
                async_client=async_client,
                max_attempts=max_attempts,
                retry_statuses=retry_statuses,
                backoff_base=backoff_base,
                max_backoff=max_backoff,
                retry_non_idempotent=retry_non_idempotent,
                around_attempt=around_attempt,
                should_retry_response=should_retry_response,
                sleep=sleep,
            )

        if getattr(client, "_transport", None) is not None:
            client._transport = _wrap(client._transport)
        mounts = getattr(client, "_mounts", None)
        if isinstance(mounts, dict):
            for pattern, tr in list(mounts.items()):
                if tr is not None:
                    mounts[pattern] = _wrap(tr)
    return client


def create_http_client(
    *,
    timeout: float = 10.0,
    connect_timeout: float | None = None,
    max_connections: int = 100,
    max_keepalive_connections: int = 20,
    base_url: str = "",
    headers: Mapping[str, str] | None = None,
    user_agent: str = "",
    verify: Any = True,
    follow_redirects: bool = False,
    propagate_trace: bool = False,
    max_attempts: int = 1,
    retry_statuses: Collection[int] = TRANSIENT_HTTP_STATUSES,
    backoff_base: float = 0.5,
    max_backoff: float = 30.0,
    retry_non_idempotent: bool = False,
    around_attempt: Callable[[int, Callable[[], Any]], Any] | None = None,
    should_retry_response: Callable[[Any], bool] | None = None,
    sleep: Callable[[float], None] | None = None,
    transport: Any | None = None,
    **client_kwargs: Any,
) -> Any:
    """Create a configured ``httpx.Client`` with optional retry and correlation propagation."""
    return _build_httpx_client(
        async_client=False,
        timeout=timeout,
        connect_timeout=connect_timeout,
        max_connections=max_connections,
        max_keepalive_connections=max_keepalive_connections,
        base_url=base_url,
        headers=headers,
        user_agent=user_agent,
        verify=verify,
        follow_redirects=follow_redirects,
        propagate_trace=propagate_trace,
        max_attempts=max_attempts,
        retry_statuses=retry_statuses,
        backoff_base=backoff_base,
        max_backoff=max_backoff,
        retry_non_idempotent=retry_non_idempotent,
        around_attempt=around_attempt,
        should_retry_response=should_retry_response,
        sleep=sleep,
        transport=transport,
        **client_kwargs,
    )


def create_async_http_client(
    *,
    timeout: float = 10.0,
    connect_timeout: float | None = None,
    max_connections: int = 100,
    max_keepalive_connections: int = 20,
    base_url: str = "",
    headers: Mapping[str, str] | None = None,
    user_agent: str = "",
    verify: Any = True,
    follow_redirects: bool = False,
    propagate_trace: bool = False,
    max_attempts: int = 1,
    retry_statuses: Collection[int] = TRANSIENT_HTTP_STATUSES,
    backoff_base: float = 0.5,
    max_backoff: float = 30.0,
    retry_non_idempotent: bool = False,
    around_attempt: Callable[[int, Callable[[], Any]], Any] | None = None,
    should_retry_response: Callable[[Any], bool] | None = None,
    sleep: Callable[[float], Any] | None = None,
    transport: Any | None = None,
    **client_kwargs: Any,
) -> Any:
    """Create a configured ``httpx.AsyncClient`` with optional retry and correlation."""
    return _build_httpx_client(
        async_client=True,
        timeout=timeout,
        connect_timeout=connect_timeout,
        max_connections=max_connections,
        max_keepalive_connections=max_keepalive_connections,
        base_url=base_url,
        headers=headers,
        user_agent=user_agent,
        verify=verify,
        follow_redirects=follow_redirects,
        propagate_trace=propagate_trace,
        max_attempts=max_attempts,
        retry_statuses=retry_statuses,
        backoff_base=backoff_base,
        max_backoff=max_backoff,
        retry_non_idempotent=retry_non_idempotent,
        around_attempt=around_attempt,
        should_retry_response=should_retry_response,
        sleep=sleep,
        transport=transport,
        **client_kwargs,
    )


async def _request_with_retry_async(
    req_fn: Any,
    method_fn: Any,
    upper_method: str,
    url: str,
    *,
    attempts: int,
    statuses: frozenset[int],
    backoff_base: float,
    max_backoff: float,
    around_attempt: Callable[[int, Callable[[], Any]], Any] | None,
    should_retry_response: Callable[[Any], Any] | None,
    sleep_fn: Callable[[float], Any],
    request_kwargs: Mapping[str, Any],
) -> Any:
    for attempt_idx in range(attempts):

        async def _send_once() -> Any:
            call = (
                req_fn(upper_method, url, **request_kwargs)
                if callable(req_fn)
                else method_fn(url, **request_kwargs)
            )
            return await call if inspect.isawaitable(call) else call

        try:
            raw_resp = (
                around_attempt(attempt_idx + 1, _send_once)
                if around_attempt is not None
                else _send_once()
            )
            resp = await raw_resp if inspect.isawaitable(raw_resp) else raw_resp
        except Exception as exc:
            if not is_transient_http_transport_error(exc) or attempt_idx + 1 >= attempts:
                raise
            delay = _retry_delay(
                None, attempt_idx, backoff_base=backoff_base, max_backoff=max_backoff
            )
            slept = sleep_fn(delay)
            if inspect.isawaitable(slept):
                await slept
            continue

        status = getattr(resp, "status_code", None)
        pred_result = should_retry_response(resp) if should_retry_response is not None else False
        if inspect.isawaitable(pred_result):
            pred_result = await pred_result
        should_retry = (status is not None and int(status) in statuses) or bool(pred_result)
        if not should_retry or attempt_idx + 1 >= attempts:
            return resp
        aclose_fn = getattr(resp, "aclose", None)
        if callable(aclose_fn):
            closed = aclose_fn()
            if inspect.isawaitable(closed):
                await closed
        else:
            close_fn = getattr(resp, "close", None)
            if callable(close_fn):
                close_fn()
        delay = _retry_delay(
            getattr(resp, "headers", None),
            attempt_idx,
            backoff_base=backoff_base,
            max_backoff=max_backoff,
        )
        slept = sleep_fn(delay)
        if inspect.isawaitable(slept):
            await slept
    raise AssertionError("unreachable")  # pragma: no cover


def request_with_retry(
    client: Any,
    method: str,
    url: str,
    *,
    max_attempts: int = 3,
    retry_statuses: Collection[int] = TRANSIENT_HTTP_STATUSES,
    backoff_base: float = 0.5,
    max_backoff: float = 30.0,
    retry_non_idempotent: bool = False,
    around_attempt: Callable[[int, Callable[[], Any]], Any] | None = None,
    should_retry_response: Callable[[Any], bool] | None = None,
    sleep: Callable[[float], Any] | None = None,
    **request_kwargs: Any,
) -> Any:
    """Send one HTTP request through ``client`` (sync or async) with per-request retry and hooks."""
    if not isinstance(method, str) or not method.strip():
        raise ValueError("method must be non-empty")
    _validate_retry_options(
        max_attempts=max_attempts,
        backoff_base=backoff_base,
        max_backoff=max_backoff,
        around_attempt=around_attempt,
        should_retry_response=should_retry_response,
        sleep=sleep,
    )
    upper_method = method.strip().upper()
    attempts = max_attempts if (retry_non_idempotent or upper_method in _IDEMPOTENT_METHODS) else 1
    statuses = frozenset(int(code) for code in retry_statuses)
    req_fn = getattr(client, "request", None)
    method_fn = getattr(client, upper_method.lower(), None)
    if not callable(req_fn) and not callable(method_fn):
        raise TypeError("client must expose .request(...) or a matching HTTP method callable")

    httpx = require_optional("httpx", extra="http")
    is_async = isinstance(client, httpx.AsyncClient) or inspect.iscoroutinefunction(
        req_fn if callable(req_fn) else method_fn
    )
    if is_async:
        return _request_with_retry_async(
            req_fn,
            method_fn,
            upper_method,
            url,
            attempts=attempts,
            statuses=statuses,
            backoff_base=backoff_base,
            max_backoff=max_backoff,
            around_attempt=around_attempt,
            should_retry_response=should_retry_response,
            sleep_fn=sleep or asyncio.sleep,
            request_kwargs=request_kwargs,
        )

    sleep_fn = sleep or time.sleep
    for attempt_idx in range(attempts):

        def _send_once() -> Any:
            if callable(req_fn):
                return req_fn(upper_method, url, **request_kwargs)
            return method_fn(url, **request_kwargs)

        try:
            resp = (
                around_attempt(attempt_idx + 1, _send_once)
                if around_attempt is not None
                else _send_once()
            )
        except Exception as exc:
            if not is_transient_http_transport_error(exc) or attempt_idx + 1 >= attempts:
                raise
            delay = _retry_delay(
                None, attempt_idx, backoff_base=backoff_base, max_backoff=max_backoff
            )
            sleep_fn(delay)
            continue

        status = getattr(resp, "status_code", None)
        should_retry = (status is not None and int(status) in statuses) or (
            should_retry_response is not None and bool(should_retry_response(resp))
        )
        if not should_retry or attempt_idx + 1 >= attempts:
            return resp
        close_fn = getattr(resp, "close", None)
        if callable(close_fn):
            close_fn()
        sleep_fn(
            _retry_delay(
                getattr(resp, "headers", None),
                attempt_idx,
                backoff_base=backoff_base,
                max_backoff=max_backoff,
            )
        )
    raise AssertionError("unreachable")  # pragma: no cover


class RateLimitWindow:
    """Thread-safe sliding-window request or token budget tracker."""

    def __init__(
        self,
        max_requests: int,
        window_seconds: float,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if isinstance(max_requests, bool) or not isinstance(max_requests, int) or max_requests <= 0:
            raise ValueError("max_requests must be finite and positive")
        self.limit = max_requests
        self.window_seconds = validate_positive_float(window_seconds, label="window_seconds")
        self._clock = clock
        self._events: deque[tuple[float, int]] = deque()
        self._used = 0
        self._lock = threading.Lock()

    def _evict(self, now: float) -> None:
        cutoff = now - self.window_seconds
        while self._events and self._events[0][0] <= cutoff:
            _, cost = self._events.popleft()
            self._used -= cost

    def acquire(self, cost: int = 1) -> tuple[bool, float]:
        """Consume ``cost`` units when within budget; return ``(allowed, retry_after_seconds)``."""
        if isinstance(cost, bool) or not isinstance(cost, int) or cost <= 0 or cost > self.limit:
            raise ValueError("cost must be an integer between 1 and limit")
        with self._lock:
            now = self._clock()
            self._evict(now)
            if self._used + cost <= self.limit:
                self._events.append((now, cost))
                self._used += cost
                return True, 0.0
            freed = 0
            wait_until = now + self.window_seconds
            for ts, entry_cost in self._events:
                freed += entry_cost
                if self._used - freed + cost <= self.limit:
                    wait_until = ts + self.window_seconds
                    break
            return False, max(0.0, wait_until - now)


def __dir__() -> list[str]:
    return sorted(__all__)


__all__ = (
    "RateLimitWindow",
    "create_async_http_client",
    "create_http_client",
    "request_with_retry",
)

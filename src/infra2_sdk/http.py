"""Outbound httpx client factories with correlation propagation, retries, and rate limiting."""

from __future__ import annotations

import asyncio as _asyncio
import math as _math
import threading as _threading
import time as _time
from collections import deque as _deque
from collections.abc import Callable as _Callable
from collections.abc import Collection as _Collection
from collections.abc import Mapping as _Mapping
from datetime import UTC as _UTC
from datetime import datetime as _datetime
from email.utils import parsedate_to_datetime as _parsedate_to_datetime
from typing import Any as _Any

from opentelemetry import propagate as _otel_propagate

from infra2_sdk._core import (
    TRANSIENT_HTTP_STATUSES as _DEFAULT_RETRY_STATUSES,
)
from infra2_sdk._core import (
    default_user_agent as _default_user_agent,
)
from infra2_sdk._core import (
    is_transient_http_transport_error as _is_transient_transport_error,
)
from infra2_sdk._core import (
    require_optional as _require_optional,
)
from infra2_sdk.telemetry import current_request_id as _current_request_id

_IDEMPOTENT_METHODS: frozenset[str] = frozenset({"GET", "HEAD", "PUT", "DELETE", "OPTIONS"})


def _inject_correlation_headers(headers: _Any) -> None:
    if "X-Request-ID" not in headers and (rid := _current_request_id()):
        headers["X-Request-ID"] = rid
    _otel_propagate.inject(headers)


def _retry_delay(
    headers: _Any,
    attempt: int,
    *,
    backoff_base: float,
    max_backoff: float,
) -> float:
    raw = (
        str(headers.get("retry-after") or headers.get("Retry-After") or "").strip()
        if headers is not None
        else ""
    )
    if raw:
        try:
            delay_val = float(raw)
            if _math.isfinite(delay_val):
                return min(max_backoff, max(0.0, delay_val))
        except ValueError:
            try:
                dt = _parsedate_to_datetime(raw)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=_UTC)
                return min(max_backoff, max(0.0, (dt - _datetime.now(_UTC)).total_seconds()))
            except (TypeError, ValueError, OverflowError):
                pass
    return min(max_backoff, backoff_base * (2 ** min(attempt, 60)))


def _effective_attempts(
    httpx: _Any,
    request: _Any,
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


def _build_retry_transport(
    httpx: _Any,
    inner: _Any,
    *,
    async_client: bool,
    max_attempts: int,
    retry_statuses: _Collection[int],
    backoff_base: float,
    max_backoff: float,
    retry_non_idempotent: bool,
) -> _Any:
    statuses = frozenset(int(code) for code in retry_statuses)

    if async_client:

        class _AsyncRetryTransport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: _Any) -> _Any:
                attempts = _effective_attempts(httpx, request, max_attempts, retry_non_idempotent)
                for attempt in range(attempts):
                    try:
                        resp = await inner.handle_async_request(request)
                    except Exception as exc:
                        if not _is_transient_transport_error(exc) or attempt + 1 >= attempts:
                            raise
                        await _asyncio.sleep(
                            _retry_delay(
                                None, attempt, backoff_base=backoff_base, max_backoff=max_backoff
                            )
                        )
                        continue
                    if int(resp.status_code) not in statuses or attempt + 1 >= attempts:
                        return resp
                    wait = _retry_delay(
                        resp.headers,
                        attempt,
                        backoff_base=backoff_base,
                        max_backoff=max_backoff,
                    )
                    await resp.aclose()
                    await _asyncio.sleep(wait)
                raise AssertionError("unreachable")  # pragma: no cover

            async def aclose(self) -> None:
                await inner.aclose()

        return _AsyncRetryTransport()

    class _SyncRetryTransport(httpx.BaseTransport):
        def handle_request(self, request: _Any) -> _Any:
            attempts = _effective_attempts(httpx, request, max_attempts, retry_non_idempotent)
            for attempt in range(attempts):
                try:
                    resp = inner.handle_request(request)
                except Exception as exc:
                    if not _is_transient_transport_error(exc) or attempt + 1 >= attempts:
                        raise
                    _time.sleep(
                        _retry_delay(
                            None, attempt, backoff_base=backoff_base, max_backoff=max_backoff
                        )
                    )
                    continue
                if int(resp.status_code) not in statuses or attempt + 1 >= attempts:
                    return resp
                wait = _retry_delay(
                    resp.headers,
                    attempt,
                    backoff_base=backoff_base,
                    max_backoff=max_backoff,
                )
                resp.close()
                _time.sleep(wait)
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
    headers: _Mapping[str, str] | None,
    user_agent: str,
    verify: _Any,
    follow_redirects: bool,
    propagate_trace: bool,
    max_attempts: int,
    retry_statuses: _Collection[int],
    backoff_base: float,
    max_backoff: float,
    retry_non_idempotent: bool,
    transport: _Any | None,
) -> _Any:
    if isinstance(timeout, bool) or not _math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be finite and positive")
    eff_connect = min(5.0, float(timeout)) if connect_timeout is None else float(connect_timeout)
    if isinstance(connect_timeout, bool) or not _math.isfinite(eff_connect) or eff_connect <= 0:
        raise ValueError("connect_timeout must be finite and positive")
    if isinstance(max_connections, bool) or max_connections < 1:
        raise ValueError("max_connections must be at least 1")
    if (
        isinstance(max_keepalive_connections, bool)
        or max_keepalive_connections < 0
        or max_keepalive_connections > max_connections
    ):
        raise ValueError("max_keepalive_connections must be between 0 and max_connections")
    if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")
    if isinstance(backoff_base, bool) or not _math.isfinite(backoff_base) or backoff_base < 0:
        raise ValueError("backoff_base must be non-negative")
    if isinstance(max_backoff, bool) or not _math.isfinite(max_backoff) or max_backoff < 0:
        raise ValueError("max_backoff must be non-negative")

    httpx = _require_optional("httpx", extra="http")
    limits = httpx.Limits(
        max_connections=max_connections,
        max_keepalive_connections=max_keepalive_connections,
    )
    timeout_cfg = httpx.Timeout(float(timeout), connect=eff_connect)
    client_cls = httpx.AsyncClient if async_client else httpx.Client

    event_hooks: dict[str, list[_Any]] | None = None
    if propagate_trace:
        if async_client:

            async def _hook(request: _Any) -> None:
                _inject_correlation_headers(request.headers)
        else:

            def _hook(request: _Any) -> None:
                _inject_correlation_headers(request.headers)

        event_hooks = {"request": [_hook]}

    merged_headers = httpx.Headers(headers or {})
    if "user-agent" not in merged_headers:
        merged_headers["User-Agent"] = user_agent or _default_user_agent()
    client_kw: dict[str, _Any] = {
        "timeout": timeout_cfg,
        "limits": limits,
        "verify": verify,
        "headers": merged_headers,
        "follow_redirects": follow_redirects,
    }
    if base_url:
        client_kw["base_url"] = base_url
    if event_hooks is not None:
        client_kw["event_hooks"] = event_hooks
    if max_attempts > 1:
        base_transport = (
            transport
            if transport is not None
            else (
                httpx.AsyncHTTPTransport(verify=verify, limits=limits)
                if async_client
                else httpx.HTTPTransport(verify=verify, limits=limits)
            )
        )
        client_kw["transport"] = _build_retry_transport(
            httpx,
            base_transport,
            async_client=async_client,
            max_attempts=max_attempts,
            retry_statuses=retry_statuses,
            backoff_base=backoff_base,
            max_backoff=max_backoff,
            retry_non_idempotent=retry_non_idempotent,
        )
    elif transport is not None:
        client_kw["transport"] = transport
    return client_cls(**client_kw)


def create_http_client(
    *,
    timeout: float = 10.0,
    connect_timeout: float | None = None,
    max_connections: int = 100,
    max_keepalive_connections: int = 20,
    base_url: str = "",
    headers: _Mapping[str, str] | None = None,
    user_agent: str = "",
    verify: _Any = True,
    follow_redirects: bool = False,
    propagate_trace: bool = True,
    max_attempts: int = 1,
    retry_statuses: _Collection[int] = _DEFAULT_RETRY_STATUSES,
    backoff_base: float = 0.5,
    max_backoff: float = 30.0,
    retry_non_idempotent: bool = False,
    transport: _Any | None = None,
) -> _Any:
    """Create a configured ``httpx.Client`` with correlation and optional retry transport."""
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
        transport=transport,
    )


def create_async_http_client(
    *,
    timeout: float = 10.0,
    connect_timeout: float | None = None,
    max_connections: int = 100,
    max_keepalive_connections: int = 20,
    base_url: str = "",
    headers: _Mapping[str, str] | None = None,
    user_agent: str = "",
    verify: _Any = True,
    follow_redirects: bool = False,
    propagate_trace: bool = True,
    max_attempts: int = 1,
    retry_statuses: _Collection[int] = _DEFAULT_RETRY_STATUSES,
    backoff_base: float = 0.5,
    max_backoff: float = 30.0,
    retry_non_idempotent: bool = False,
    transport: _Any | None = None,
) -> _Any:
    """Create a configured ``httpx.AsyncClient`` with correlation and optional retry transport."""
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
        transport=transport,
    )


class RateLimitWindow:
    """Thread-safe sliding-window request or token budget tracker."""

    def __init__(
        self,
        max_requests: int,
        window_seconds: float,
        *,
        clock: _Callable[[], float] = _time.monotonic,
    ) -> None:
        if (
            isinstance(max_requests, bool)
            or not isinstance(max_requests, int)
            or isinstance(window_seconds, bool)
            or max_requests <= 0
            or not _math.isfinite(window_seconds)
            or window_seconds <= 0
        ):
            raise ValueError("max_requests and window_seconds must be finite and positive")
        self.limit = max_requests
        self.window_seconds = float(window_seconds)
        self._clock = clock
        self._events: _deque[tuple[float, int]] = _deque()
        self._used = 0
        self._lock = _threading.Lock()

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
)

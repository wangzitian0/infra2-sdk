"""Outbound httpx client factories with correlation propagation, retries, and rate limiting."""

from __future__ import annotations

import asyncio
import inspect
import ipaddress
import math
import threading
import time
import urllib.request
from collections import OrderedDict, deque
from collections.abc import Callable, Collection, Mapping
from typing import Any

from opentelemetry import propagate

from infra2_sdk._core import (
    REQUEST_ID_HEADER,
    TRANSIENT_HTTP_STATUSES,
    compute_backoff_delay,
    default_user_agent,
    is_transient_http_transport_error,
    parse_retry_after,
    require_optional,
    validate_positive_float,
)
from infra2_sdk.telemetry import current_request_id

_IDEMPOTENT_METHODS: frozenset[str] = frozenset({"GET", "HEAD", "PUT", "DELETE", "OPTIONS"})


def _inject_correlation_headers(headers: Any) -> None:
    if REQUEST_ID_HEADER not in headers and (rid := current_request_id()):
        headers[REQUEST_ID_HEADER] = rid
    propagate.inject(headers)


def _retry_delay(
    headers: Any,
    attempt: int,
    *,
    backoff_base: float,
    max_backoff: float,
) -> float:
    return compute_backoff_delay(
        attempt,
        backoff_base=backoff_base,
        max_backoff=max_backoff,
        retry_after=parse_retry_after(headers),
    )


class _RetryPolicy:
    """Shared retry predicate and backoff state for transports and ``request_with_retry``."""

    def __init__(
        self,
        *,
        statuses: frozenset[int],
        backoff_base: float,
        max_backoff: float,
        around_attempt: Callable[[int, Callable[[], Any]], Any] | None = None,
        should_retry_response: Callable[[Any], Any] | None = None,
    ) -> None:
        self.statuses = statuses
        self.backoff_base = backoff_base
        self.max_backoff = max_backoff
        self.around_attempt = around_attempt
        self.should_retry_response = should_retry_response

    def error_delay(self, exc: BaseException, attempt: int, attempts: int) -> float | None:
        if not is_transient_http_transport_error(exc) or attempt + 1 >= attempts:
            return None
        return _retry_delay(
            None, attempt, backoff_base=self.backoff_base, max_backoff=self.max_backoff
        )

    def response_delay(
        self,
        resp: Any,
        attempt: int,
        attempts: int,
        *,
        pred_result: bool = False,
    ) -> float | None:
        if attempt + 1 >= attempts:
            return None
        status = getattr(resp, "status_code", None)
        should_retry = (status is not None and int(status) in self.statuses) or pred_result
        if not should_retry:
            return None
        return _retry_delay(
            getattr(resp, "headers", None),
            attempt,
            backoff_base=self.backoff_base,
            max_backoff=self.max_backoff,
        )

    def invoke_sync(self, send_once: Callable[[], Any], attempt: int) -> Any:
        if self.around_attempt is None:
            return send_once()
        return self.around_attempt(attempt + 1, send_once)

    async def invoke_async(self, send_once: Callable[[], Any], attempt: int) -> Any:
        raw = (
            self.around_attempt(attempt + 1, send_once)
            if self.around_attempt is not None
            else send_once()
        )
        return await raw if inspect.isawaitable(raw) else raw

    async def eval_predicate_async(self, resp: Any) -> bool:
        if self.should_retry_response is None:
            return False
        res = self.should_retry_response(resp)
        return bool(await res if inspect.isawaitable(res) else res)


def _env_proxy_urls() -> dict[str, str | None]:
    """Read HTTP(S)/NO_PROXY environment variables into httpx mount keys."""
    proxies = urllib.request.getproxies()
    mounts: dict[str, str | None] = {}
    for scheme in ("http", "https", "all"):
        if target := proxies.get(scheme):
            mounts[f"{scheme}://"] = target if "://" in target else f"http://{target}"
    for host in (h.strip() for h in proxies.get("no", "").split(",")):
        if host == "*":
            return {}
        if not host:
            continue
        if "://" in host:
            mounts[host] = None
        else:
            try:
                addr = ipaddress.ip_address(host.split("/", 1)[0])
                mounts[f"all://[{host}]" if addr.version == 6 else f"all://{host}"] = None
            except ValueError:
                mounts[f"all://{host}" if host.lower() == "localhost" else f"all://*{host}"] = None
    return mounts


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


def _client_retries(client: Any) -> bool:
    """Whether the client sends through a retry transport of ``_build_retry_transport``."""
    transports = [getattr(client, "_transport", None)]
    if isinstance(mounts := getattr(client, "_mounts", None), Mapping):
        transports.extend(mounts.values())
    return any(getattr(tr, "_infra2_retries", False) is True for tr in transports)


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
    retry_non_idempotent: bool,
    policy: _RetryPolicy,
    sleep: Callable[[float], Any] | None = None,
) -> Any:
    needs_read = policy.around_attempt is not None or policy.should_retry_response is not None

    if async_client:

        class _AsyncRetryTransport(httpx.AsyncBaseTransport):
            _infra2_retries = max_attempts > 1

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
                        resp = await policy.invoke_async(_send_once, attempt)
                    except Exception as exc:
                        if (wait := policy.error_delay(exc, attempt, attempts)) is None:
                            raise
                        await sleep_fn(wait)
                        continue
                    pred = await policy.eval_predicate_async(resp)
                    wait = policy.response_delay(resp, attempt, attempts, pred_result=pred)
                    if wait is None:
                        return resp
                    await resp.aclose()
                    await sleep_fn(wait)
                raise AssertionError("unreachable")  # pragma: no cover

            async def aclose(self) -> None:
                await inner.aclose()

        return _AsyncRetryTransport()

    class _SyncRetryTransport(httpx.BaseTransport):
        _infra2_retries = max_attempts > 1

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
                    resp = policy.invoke_sync(_send_once, attempt)
                except Exception as exc:
                    if (wait := policy.error_delay(exc, attempt, attempts)) is None:
                        raise
                    sleep_fn(wait)
                    continue
                pred = (
                    bool(policy.should_retry_response(resp))
                    if policy.should_retry_response is not None
                    else False
                )
                wait = policy.response_delay(resp, attempt, attempts, pred_result=pred)
                if wait is None:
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

    if max_attempts > 1 or around_attempt is not None or should_retry_response is not None:
        policy = _RetryPolicy(
            statuses=frozenset(int(code) for code in retry_statuses),
            backoff_base=backoff_base,
            max_backoff=max_backoff,
            around_attempt=around_attempt,
            should_retry_response=should_retry_response,
        )

        def _wrap(tr: Any) -> Any:
            return _build_retry_transport(
                httpx,
                tr,
                async_client=async_client,
                max_attempts=max_attempts,
                retry_non_idempotent=retry_non_idempotent,
                policy=policy,
                sleep=sleep,
            )

        transport_cls = httpx.AsyncHTTPTransport if async_client else httpx.HTTPTransport
        trust_env = bool(extra.get("trust_env", True))
        transport_kw = {
            "verify": verify,
            "cert": extra.get("cert"),
            "trust_env": trust_env,
            "http1": extra.get("http1", True),
            "http2": extra.get("http2", False),
            "limits": limits,
        }
        base_transport = transport if transport is not None else transport_cls(**transport_kw)
        client_kw["transport"] = _wrap(base_transport)

        proxy = extra.pop("proxy", None)
        caller_mounts = extra.pop("mounts", None)
        raw_mounts: dict[str, Any] = {}
        if proxy is not None:
            proxy_obj = httpx.Proxy(url=proxy) if isinstance(proxy, (str, httpx.URL)) else proxy
            raw_mounts["all://"] = transport_cls(**transport_kw, proxy=proxy_obj)
        elif trust_env and transport is None:
            for key, proxy_url in _env_proxy_urls().items():
                raw_mounts[key] = (
                    None
                    if proxy_url is None
                    else transport_cls(**transport_kw, proxy=httpx.Proxy(url=proxy_url))
                )
        if isinstance(caller_mounts, Mapping):
            raw_mounts.update(caller_mounts)
        if raw_mounts:
            client_kw["mounts"] = {
                pattern: (_wrap(tr) if tr is not None else None)
                for pattern, tr in raw_mounts.items()
            }

    client_kw.update(extra)
    return client_cls(**client_kw)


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


def _call_client(
    req_fn: Any,
    method_fn: Any,
    upper_method: str,
    url: str,
    request_kwargs: Mapping[str, Any],
) -> Any:
    if callable(req_fn):
        return req_fn(upper_method, url, **request_kwargs)
    return method_fn(url, **request_kwargs)


async def _close_response_async(resp: Any) -> None:
    aclose_fn = getattr(resp, "aclose", None)
    if callable(aclose_fn):
        closed = aclose_fn()
        if inspect.isawaitable(closed):
            await closed
        return
    close_fn = getattr(resp, "close", None)
    if callable(close_fn):
        close_fn()


async def _request_with_retry_async(
    req_fn: Any,
    method_fn: Any,
    upper_method: str,
    url: str,
    *,
    attempts: int,
    policy: _RetryPolicy,
    sleep_fn: Callable[[float], Any],
    request_kwargs: Mapping[str, Any],
) -> Any:
    async def _send_once() -> Any:
        call = _call_client(req_fn, method_fn, upper_method, url, request_kwargs)
        return await call if inspect.isawaitable(call) else call

    for attempt_idx in range(attempts):
        try:
            resp = await policy.invoke_async(_send_once, attempt_idx)
        except Exception as exc:
            if (delay := policy.error_delay(exc, attempt_idx, attempts)) is None:
                raise
            slept = sleep_fn(delay)
            if inspect.isawaitable(slept):
                await slept
            continue
        pred = await policy.eval_predicate_async(resp)
        if (delay := policy.response_delay(resp, attempt_idx, attempts, pred_result=pred)) is None:
            return resp
        await _close_response_async(resp)
        slept = sleep_fn(delay)
        if inspect.isawaitable(slept):
            await slept
    raise AssertionError("unreachable")  # pragma: no cover


def _request_with_retry_sync(
    req_fn: Any,
    method_fn: Any,
    upper_method: str,
    url: str,
    *,
    attempts: int,
    policy: _RetryPolicy,
    sleep_fn: Callable[[float], Any],
    request_kwargs: Mapping[str, Any],
) -> Any:
    def _send_once() -> Any:
        return _call_client(req_fn, method_fn, upper_method, url, request_kwargs)

    for attempt_idx in range(attempts):
        try:
            resp = policy.invoke_sync(_send_once, attempt_idx)
        except Exception as exc:
            if (delay := policy.error_delay(exc, attempt_idx, attempts)) is None:
                raise
            sleep_fn(delay)
            continue
        pred = (
            bool(policy.should_retry_response(resp))
            if policy.should_retry_response is not None
            else False
        )
        if (delay := policy.response_delay(resp, attempt_idx, attempts, pred_result=pred)) is None:
            return resp
        close_fn = getattr(resp, "close", None)
        if callable(close_fn):
            close_fn()
        sleep_fn(delay)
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
    if _client_retries(client):
        # The transport already tries again: a second loop here would multiply the requests.
        attempts = 1
    req_fn = getattr(client, "request", None)
    method_fn = getattr(client, upper_method.lower(), None)
    if not callable(req_fn) and not callable(method_fn):
        raise TypeError("client must expose .request(...) or a matching HTTP method callable")

    policy = _RetryPolicy(
        statuses=frozenset(int(code) for code in retry_statuses),
        backoff_base=backoff_base,
        max_backoff=max_backoff,
        around_attempt=around_attempt,
        should_retry_response=should_retry_response,
    )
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
            policy=policy,
            sleep_fn=sleep or asyncio.sleep,
            request_kwargs=request_kwargs,
        )
    return _request_with_retry_sync(
        req_fn,
        method_fn,
        upper_method,
        url,
        attempts=attempts,
        policy=policy,
        sleep_fn=sleep or time.sleep,
        request_kwargs=request_kwargs,
    )


def _validate_limit(max_requests: int) -> int:
    if isinstance(max_requests, bool) or not isinstance(max_requests, int) or max_requests <= 0:
        raise ValueError("max_requests must be finite and positive")
    return max_requests


def _validate_cost(cost: int, limit: int) -> int:
    if isinstance(cost, bool) or not isinstance(cost, int) or cost <= 0 or cost > limit:
        raise ValueError("cost must be an integer between 1 and limit")
    return cost


class RateLimitWindow:
    """Thread-safe sliding-window request or token budget tracker."""

    def __init__(
        self,
        max_requests: int,
        window_seconds: float,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.limit = _validate_limit(max_requests)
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
        _validate_cost(cost, self.limit)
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


def _rate_from_window(limits: Any, max_requests: int, window_seconds: float) -> Any:
    if not window_seconds.is_integer():
        raise ValueError("Redis mode requires a whole-second window_seconds")
    seconds = int(window_seconds)
    for unit_seconds, unit_name in ((86400, "day"), (3600, "hour"), (60, "minute"), (1, "second")):
        if seconds % unit_seconds == 0:
            return limits.parse(f"{max_requests}/{seconds // unit_seconds}{unit_name}")
    raise AssertionError("unreachable")  # pragma: no cover


class KeyedRateLimiter:
    """Bounded per-key sliding-window rate limiter in memory or on Redis.

    Memory mode (default, ``redis_client=None``) uses a thread-safe LRU-bounded
    ``OrderedDict`` of :class:`RateLimitWindow` instances with no optional dependencies.
    Redis mode lazily imports ``limits`` (``infra2-sdk[auth]``) and shares budgets across
    processes through ``redis_client.connection_pool``.
    """

    def __init__(
        self,
        max_requests: int | None = None,
        window_seconds: float | None = None,
        *,
        limit: str | None = None,
        max_keys: int = 10_000,
        clock: Callable[[], float] | None = None,
        redis_client: Any | None = None,
        key_prefix: str = "limit",
    ) -> None:
        if isinstance(max_keys, bool) or not isinstance(max_keys, int) or max_keys <= 0:
            raise ValueError("max_keys must be a positive integer")
        self._max_keys = max_keys
        self._lock = threading.Lock()
        self._windows: OrderedDict[str, RateLimitWindow] | None = None
        self._limiter: Any | None = None
        self._rate: Any | None = None
        self._window_seconds: float = 0.0
        self._clock: Callable[[], float] = time.monotonic if clock is None else clock

        if redis_client is None:
            if limit is not None:
                raise ValueError(
                    "limit requires redis_client; pass max_requests and window_seconds "
                    "for memory mode"
                )
            if max_requests is None or window_seconds is None:
                raise ValueError("memory mode requires max_requests and window_seconds")
            self._max_requests = _validate_limit(max_requests)
            self._window_seconds = validate_positive_float(window_seconds, label="window_seconds")
            self._windows = OrderedDict()
            return

        if clock is not None:
            raise ValueError("clock is only supported in memory mode")
        limits = require_optional("limits", extra="auth")
        windows = require_optional("limits.aio.strategies", extra="auth")
        counters = require_optional("limits.aio.storage", extra="auth")
        if limit is not None:
            if max_requests is not None or window_seconds is not None:
                raise ValueError("pass either limit or max_requests/window_seconds, not both")
            rates = limits.parse_many(limit)
            if len(rates) != 1:
                raise ValueError(f"a limit is one rate, such as 10/5minutes, not {limit!r}")
            self._rate = rates[0]
            self._max_requests = _validate_limit(int(self._rate.amount))
        else:
            if max_requests is None or window_seconds is None:
                raise ValueError("pass limit or both max_requests and window_seconds")
            self._max_requests = _validate_limit(max_requests)
            validated_window = validate_positive_float(window_seconds, label="window_seconds")
            self._window_seconds = validated_window
            self._rate = _rate_from_window(limits, self._max_requests, validated_window)

        storage = counters.RedisStorage(
            "async+redis://",
            implementation="redispy",
            connection_pool=redis_client.connection_pool,
            key_prefix=key_prefix,
        )
        self._limiter = windows.MovingWindowRateLimiter(storage)

    def hit(self, key: str, *, cost: int = 1) -> tuple[bool, float]:
        """Consume ``cost`` units for ``key`` in memory; return ``(allowed, retry_after)``."""
        if self._windows is None:
            raise RuntimeError("use async_hit() for Redis-backed KeyedRateLimiter")
        _validate_cost(cost, self._max_requests)
        with self._lock:
            window = self._windows.get(key)
            if window is not None:
                self._windows.move_to_end(key)
            else:
                while len(self._windows) >= self._max_keys:
                    self._windows.popitem(last=False)
                window = RateLimitWindow(
                    self._max_requests, self._window_seconds, clock=self._clock
                )
                self._windows[key] = window
            return window.acquire(cost=cost)

    def allow(self, key: str, *, cost: int = 1) -> bool:
        """Consume ``cost`` units for ``key`` in memory and return whether it was allowed."""
        allowed, _ = self.hit(key, cost=cost)
        return allowed

    def clear(self, key: str) -> None:
        """Drop the tracked budget for ``key`` in memory."""
        if self._windows is None:
            raise RuntimeError("use async_clear() for Redis-backed KeyedRateLimiter")
        with self._lock:
            self._windows.pop(key, None)

    async def async_hit(self, key: str, *, cost: int = 1) -> tuple[bool, float]:
        """Consume ``cost`` units for ``key`` (Redis or memory); return ``(allowed, wait)``."""
        if self._limiter is None:
            return self.hit(key, cost=cost)
        _validate_cost(cost, self._max_requests)
        if await self._limiter.hit(self._rate, key, cost=cost):
            return True, 0.0
        window = await self._limiter.get_window_stats(self._rate, key)
        return False, max(0.0, window.reset_time - time.time())

    async def async_clear(self, key: str) -> None:
        """Drop the tracked budget for ``key`` (Redis or memory)."""
        if self._limiter is None:
            self.clear(key)
            return
        await self._limiter.clear(self._rate, key)


def __dir__() -> list[str]:
    return sorted(__all__)


__all__ = (
    "KeyedRateLimiter",
    "RateLimitWindow",
    "create_async_http_client",
    "create_http_client",
    "request_with_retry",
)

"""Black-box tests for `infra2_sdk.http`: httpx client factories, retry transport, rate limits."""

from __future__ import annotations

import asyncio
import os
import ssl
import sys
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import fakeredis
import httpx
import pytest
import redis.asyncio
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from infra2_sdk.http import (
    KeyedRateLimiter,
    RateLimitWindow,
    create_async_http_client,
    create_http_client,
    request_with_retry,
)
from infra2_sdk.service import init_service


async def test_http_client_factories_correlation_and_retry_transports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:8888")
    with create_http_client(
        timeout=4.5,
        connect_timeout=1.5,
        max_connections=42,
        max_keepalive_connections=7,
        base_url="https://api.example.test",
        headers={"user-agent": "custom-ua/1.0"},
    ) as client:
        assert client.headers["user-agent"] == "custom-ua/1.0"
        assert client.timeout.read == 4.5
        assert client.timeout.connect == 1.5
        assert client.follow_redirects is False
        assert len(client._mounts) >= 1

    with pytest.raises(ValueError, match="timeout"):
        create_http_client(timeout=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="connect_timeout"):
        create_http_client(connect_timeout=-1.0)
    with pytest.raises(ValueError, match="max_connections"):
        create_http_client(max_connections=0)
    with pytest.raises(ValueError, match="max_keepalive_connections"):
        create_http_client(max_connections=5, max_keepalive_connections=10)
    with pytest.raises(ValueError, match="max_attempts"):
        create_http_client(max_attempts=0)
    with pytest.raises(ValueError, match="backoff_base"):
        create_http_client(backoff_base=-0.1)

    # Default propagate_trace=False does NOT inject traceparent or x-request-id.
    default_captured: list[httpx.Headers] = []
    with create_http_client(
        timeout=3.0,
        transport=httpx.MockTransport(
            lambda req: (default_captured.append(req.headers), httpx.Response(200, request=req))[1]
        ),
    ) as default_client:
        assert default_client.event_hooks["request"] == []
        default_client.get("https://thirdparty.example.test/ping")
        assert "traceparent" not in default_captured[0]
        assert "x-request-id" not in default_captured[0]

    async with create_async_http_client(timeout=3.0) as no_trace_client:
        assert no_trace_client.headers["user-agent"].startswith("infra2-sdk/")
        assert no_trace_client.event_hooks["request"] == []

    # Inject W3C traceparent + X-Request-ID inside an active span when propagate_trace=True.
    captured_headers: list[httpx.Headers] = []
    span_exporter = InMemorySpanExporter()
    tp = TracerProvider()
    tp.add_span_processor(SimpleSpanProcessor(span_exporter))
    tracer = tp.get_tracer("http-trace-test")

    def _trace_handler(req: httpx.Request) -> httpx.Response:
        captured_headers.append(req.headers)
        return httpx.Response(200, request=req)

    with create_http_client(
        timeout=2.0,
        propagate_trace=True,
        transport=httpx.MockTransport(_trace_handler),
    ) as wired:
        app = FastAPI()
        init_service(app, "corr-api", log_level=None)

        @app.get("/call")
        def _call():
            with tracer.start_as_current_span("outbound"):
                return {"code": wired.get("https://peer.example.test/ping").status_code}

        with TestClient(app) as tc:
            assert tc.get("/call", headers={"X-Request-ID": "corr-999"}).status_code == 200
        assert captured_headers[0]["x-request-id"] == "corr-999"
        assert "traceparent" in captured_headers[0]

    # Async propagation also injects correlation headers inside an active span.
    captured_headers.clear()
    async with create_async_http_client(
        timeout=2.0,
        propagate_trace=True,
        transport=httpx.MockTransport(_trace_handler),
    ) as async_wired:
        with tracer.start_as_current_span("async-outbound"):
            await async_wired.get("https://peer.example.test/async-ping")
        assert "traceparent" in captured_headers[0]
    tp.shutdown()

    # Sync retry transport honors numeric Retry-After, NaN fallback, and transport errors.
    attempts = {"count": 0}

    def _sync_handler(req: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise httpx.ConnectTimeout("timed out", request=req)
        if attempts["count"] == 2:
            return httpx.Response(429, headers={"Retry-After": "nan"}, request=req)
        return httpx.Response(200, json={"ok": True}, request=req)

    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    with create_http_client(
        max_attempts=4,
        backoff_base=0.1,
        max_backoff=0.5,
        transport=httpx.MockTransport(_sync_handler),
    ) as retrying_sync:
        resp = retrying_sync.get("https://example.test/items")
        assert resp.status_code == 200 and attempts["count"] == 3 and sleeps == [0.1, 0.2]

    # Async retry transport honors HTTP-date Retry-After, transport errors, and POST guard.
    async_attempts = {"count": 0}
    future_date = (datetime.now(UTC) + timedelta(seconds=2)).strftime("%a, %d %b %Y %H:%M:%S GMT")

    def _async_handler(req: httpx.Request) -> httpx.Response:
        async_attempts["count"] += 1
        if async_attempts["count"] == 1:
            raise httpx.ConnectError("refused", request=req)
        if async_attempts["count"] == 2:
            return httpx.Response(429, headers={"Retry-After": future_date}, request=req)
        return httpx.Response(200, json={"async": True}, request=req)

    async_sleeps: list[float] = []

    async def _fake_async_sleep(delay: float) -> None:
        async_sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", _fake_async_sleep)
    async with create_async_http_client(
        max_attempts=4,
        backoff_base=0.1,
        max_backoff=0.4,
        transport=httpx.MockTransport(_async_handler),
    ) as retrying_async:
        aresp = await retrying_async.get("https://example.test/async-items")
        assert aresp.status_code == 200 and async_attempts["count"] == 3
        assert async_sleeps[0] == pytest.approx(0.1)
        assert async_sleeps[1] == pytest.approx(0.4)

    post_calls = {"n": 0}

    def _post_handler(req: httpx.Request) -> httpx.Response:
        post_calls["n"] += 1
        return httpx.Response(503, request=req)

    async with create_async_http_client(
        max_attempts=3,
        backoff_base=0.0,
        retry_non_idempotent=False,
        transport=httpx.MockTransport(_post_handler),
    ) as post_no_retry:
        assert (
            await post_no_retry.post("https://example.test/do", json={"x": 1})
        ).status_code == 503
        assert post_calls["n"] == 1

    async with create_async_http_client(
        max_attempts=2,
        backoff_base=0.0,
        retry_non_idempotent=True,
        transport=httpx.MockTransport(_post_handler),
    ) as post_retry:
        assert (await post_retry.post("https://example.test/do", json={"x": 1})).status_code == 503
        assert post_calls["n"] == 3

    assert callable(asyncio.sleep)


def test_rate_limit_window() -> None:
    with pytest.raises(ValueError):
        RateLimitWindow(max_requests=True, window_seconds=1.0)  # type: ignore[arg-type]

    now = {"t": 100.0}
    win = RateLimitWindow(max_requests=2, window_seconds=10.0, clock=lambda: now["t"])
    assert win.acquire() == (True, 0.0)
    assert win.acquire() == (True, 0.0)
    allowed, retry = win.acquire()
    assert allowed is False and retry == pytest.approx(10.0)
    now["t"] = 111.0
    assert win.acquire()[0] is True
    with pytest.raises(ValueError, match="cost"):
        win.acquire(cost=5)


async def test_keyed_rate_limiter_memory_mode_without_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Block optional packages completely to prove memory mode needs no extra.
    monkeypatch.setitem(sys.modules, "httpx", None)
    monkeypatch.setitem(sys.modules, "limits", None)
    monkeypatch.setitem(sys.modules, "limits.aio.storage", None)
    monkeypatch.setitem(sys.modules, "limits.aio.strategies", None)

    now = {"t": 50.0}
    lim = KeyedRateLimiter(max_requests=3, window_seconds=10.0, max_keys=2, clock=lambda: now["t"])

    # Two keys do not share a budget; cost > 1 consumes that much budget.
    assert lim.hit("alice", cost=2) == (True, 0.0)
    assert lim.allow("alice", cost=1) is True
    allowed, retry = lim.hit("alice")
    assert allowed is False and retry == pytest.approx(10.0)
    assert lim.hit("bob", cost=2) == (True, 0.0)

    # Touching alice makes her most-recently-used; adding carol evicts bob (oldest/LRU).
    assert lim.hit("alice")[0] is False
    assert lim.hit("carol", cost=1) == (True, 0.0)
    # Alice is still in the cache and exhausted; inserting bob again proves bob was evicted.
    assert lim.hit("alice")[0] is False
    assert lim.hit("bob", cost=3) == (True, 0.0)

    # Invalid cost does not evict existing keys or consume budget.
    with pytest.raises(ValueError, match="cost"):
        lim.hit("dave", cost=4)
    with pytest.raises(ValueError, match="cost"):
        lim.hit("dave", cost=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="cost"):
        lim.hit("dave", cost=0)
    assert lim.hit("bob")[0] is False

    # Advancing the custom clock expires windows deterministically without sleeping.
    now["t"] = 61.0
    assert await lim.async_hit("bob", cost=3) == (True, 0.0)
    assert (await lim.async_hit("bob"))[0] is False
    await lim.async_clear("bob")
    assert lim.hit("bob", cost=3) == (True, 0.0)

    # Memory mode validation checks.
    with pytest.raises(ValueError, match="max_keys"):
        KeyedRateLimiter(max_requests=1, window_seconds=1.0, max_keys=0)
    with pytest.raises(ValueError, match="max_keys"):
        KeyedRateLimiter(max_requests=1, window_seconds=1.0, max_keys=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="redis_client"):
        KeyedRateLimiter(limit="3/minute")
    with pytest.raises(ValueError, match="max_requests and window_seconds"):
        KeyedRateLimiter(max_requests=3)


async def test_keyed_rate_limiter_redis_mode_shares_budget_across_instances() -> None:
    real_redis = os.environ.get("AUTH_TEST_REDIS_URL", "")
    prefix = f"test-krl-{uuid.uuid4().hex}:limit"
    if real_redis:
        client_a = redis.asyncio.Redis.from_url(real_redis)
        client_b = redis.asyncio.Redis.from_url(real_redis)
    else:
        server = fakeredis.FakeServer()
        client_a = fakeredis.FakeAsyncRedis(server=server)
        client_b = fakeredis.FakeAsyncRedis(server=server)

    try:
        lim_a = KeyedRateLimiter(limit="3/minute", redis_client=client_a, key_prefix=prefix)
        lim_b = KeyedRateLimiter(
            max_requests=3, window_seconds=60.0, redis_client=client_b, key_prefix=prefix
        )

        # Sync methods fail loudly on Redis-backed limiters.
        with pytest.raises(RuntimeError, match="async_hit"):
            lim_a.hit("k1")
        with pytest.raises(RuntimeError, match="async_hit"):
            lim_a.allow("k1")
        with pytest.raises(RuntimeError, match="async_clear"):
            lim_a.clear("k1")

        # Two instances share the same budget for one key; cost > 1 leaves exact remaining budget.
        assert await lim_a.async_hit("user:1", cost=2) == (True, 0.0)
        allowed, retry = await lim_b.async_hit("user:1", cost=2)
        assert allowed is False and 0.0 < retry <= 60.0
        assert await lim_b.async_hit("user:1", cost=1) == (True, 0.0)
        allowed, retry = await lim_a.async_hit("user:1", cost=1)
        assert allowed is False and 0.0 < retry <= 60.0
        # A different key keeps its own budget.
        assert await lim_b.async_hit("user:2", cost=3) == (True, 0.0)
        # Clearing from instance A resets the shared budget seen by instance B.
        await lim_a.async_clear("user:1")
        assert await lim_b.async_hit("user:1", cost=3) == (True, 0.0)

        # Redis mode validation checks.
        with pytest.raises(ValueError):
            KeyedRateLimiter(limit="0/minute", redis_client=client_a)
        with pytest.raises(ValueError, match="cost"):
            await lim_a.async_hit("user:1", cost=4)
        with pytest.raises(ValueError, match="cost"):
            await lim_a.async_hit("user:1", cost=0)
        with pytest.raises(ValueError, match="clock"):
            KeyedRateLimiter(limit="3/minute", redis_client=client_a, clock=time.monotonic)
        with pytest.raises(ValueError, match="not both"):
            KeyedRateLimiter(
                max_requests=3, window_seconds=60.0, limit="3/minute", redis_client=client_a
            )
        with pytest.raises(ValueError, match="one rate"):
            KeyedRateLimiter(limit="3/minute;10/hour", redis_client=client_a)
        with pytest.raises(ValueError, match="whole-second"):
            KeyedRateLimiter(max_requests=3, window_seconds=1.5, redis_client=client_a)
    finally:
        if real_redis:
            keys = [k async for k in client_a.scan_iter(f"{prefix}*")]
            if keys:
                await client_a.delete(*keys)
        await client_a.aclose()
        await client_b.aclose()


async def test_http_client_proxy_with_retries_and_kwargs_passthrough(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proxy_hits: list[str] = []

    class _RetryProxyHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            proxy_hits.append(self.path)
            code = 503 if len(proxy_hits) in {1, 3} else 200
            body = b'{"ok":true}'
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: object) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _RetryProxyHandler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{srv.server_port}")
    monkeypatch.setenv("NO_PROXY", "")

    custom_hook_seen: list[str] = []
    try:
        with create_http_client(
            timeout=2.0,
            max_attempts=3,
            backoff_base=0.01,
            params={"q": "1"},
            cookies={"c": "v"},
            event_hooks={"request": [lambda req: custom_hook_seen.append(str(req.url))]},
        ) as sync_client:
            assert len(sync_client._mounts) >= 1
            resp = sync_client.get("http://proxied.example.test/check")
            assert resp.status_code == 200
            assert "q=1" in str(resp.request.url)

        async def _async_custom_hook(req: httpx.Request) -> None:
            custom_hook_seen.append(str(req.url))

        async with create_async_http_client(
            timeout=2.0,
            max_attempts=3,
            backoff_base=0.01,
            params={"q": "2"},
            event_hooks={"request": [_async_custom_hook]},
        ) as async_client:
            assert len(async_client._mounts) >= 1
            aresp = await async_client.get("http://proxied.example.test/async-check")
            assert aresp.status_code == 200
            assert "q=2" in str(aresp.request.url)

        assert len(proxy_hits) == 4
        assert len(custom_hook_seen) >= 2
    finally:
        srv.shutdown()
        srv.server_close()


def _raised_from(error: Exception, cause: BaseException) -> Exception:
    error.__cause__ = cause
    return error


@pytest.mark.parametrize(
    ("error", "attempts"),
    [
        (httpx.ConnectTimeout("t"), 3),
        (httpx.ConnectError("refused"), 3),
        (httpx.ReadError("reset"), 3),
        (httpx.RemoteProtocolError("closed"), 3),
        (ConnectionResetError("reset"), 3),
        (_raised_from(httpx.ConnectError("tls"), ssl.SSLCertVerificationError("bad cert")), 1),
        (httpx.UnsupportedProtocol("ftp"), 1),
        (httpx.ProxyError("proxy"), 1),
        (PermissionError("denied"), 1),
    ],
)
def test_only_a_transient_transport_error_is_tried_again(error: Exception, attempts: int) -> None:
    calls: list[int] = []

    def _fail(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        raise error

    with (
        create_http_client(
            transport=httpx.MockTransport(_fail), max_attempts=3, backoff_base=0.0
        ) as client,
        pytest.raises(type(error)),
    ):
        client.get("https://api.example.test/x")
    assert len(calls) == attempts


async def test_request_with_retry_sends_one_attempt_through_a_client_that_retries() -> None:
    sent: list[str] = []

    def _unavailable(request: httpx.Request) -> httpx.Response:
        sent.append(request.method)
        return httpx.Response(503, request=request)

    url = "https://api.example.test/x"
    with create_http_client(
        transport=httpx.MockTransport(_unavailable), max_attempts=3, backoff_base=0.0
    ) as client:
        assert (
            request_with_retry(client, "GET", url, max_attempts=3, backoff_base=0.0).status_code
            == 503
        )
    assert len(sent) == 3

    sent.clear()
    async with create_async_http_client(
        transport=httpx.MockTransport(_unavailable), max_attempts=3, backoff_base=0.0
    ) as aclient:
        aresp = await request_with_retry(aclient, "GET", url, max_attempts=3, backoff_base=0.0)
        assert aresp.status_code == 503
    assert len(sent) == 3

    # A client that does not retry still gets the retries of the function.
    sent.clear()
    with create_http_client(transport=httpx.MockTransport(_unavailable)) as plain:
        assert (
            request_with_retry(plain, "GET", url, max_attempts=3, backoff_base=0.0).status_code
            == 503
        )
    assert len(sent) == 3


async def test_request_with_retry_sync_async_and_validation() -> None:
    """request_with_retry handles sync/async retries, Retry-After clamping, and trace default."""
    with create_http_client(timeout=2.0) as default_sync:
        assert default_sync.event_hooks["request"] == []

    calls = {"sync": 0}

    def _sync_transport(req: httpx.Request) -> httpx.Response:
        calls["sync"] += 1
        if calls["sync"] == 1:
            return httpx.Response(503, content=b'{"retry": true}', request=req)
        return httpx.Response(200, content=b'{"ok": true}', request=req)

    sleeps: list[float] = []
    with create_http_client(transport=httpx.MockTransport(_sync_transport)) as client:
        resp = request_with_retry(
            client,
            "POST",
            "https://api.example.test/jobs",
            max_attempts=3,
            backoff_base=0.5,
            max_backoff=1.0,
            retry_non_idempotent=True,
            sleep=sleeps.append,
        )
        assert resp.status_code == 200 and resp.json() == {"ok": True}
    assert calls["sync"] == 2
    assert sleeps == [0.5]

    # Async request_with_retry honors Retry-After clamped to max_backoff and async sleep.
    async_calls = {"n": 0}
    async_sleeps: list[float] = []

    def _async_transport(req: httpx.Request) -> httpx.Response:
        async_calls["n"] += 1
        if async_calls["n"] == 1:
            return httpx.Response(503, headers={"Retry-After": "99"}, request=req)
        return httpx.Response(200, content=b"done", request=req)

    async def _fake_async_sleep(delay: float) -> None:
        async_sleeps.append(delay)

    async with create_async_http_client(transport=httpx.MockTransport(_async_transport)) as aclient:
        aresp = await request_with_retry(
            aclient,
            "GET",
            "https://api.example.test/async",
            max_attempts=2,
            backoff_base=0.1,
            max_backoff=2.5,
            sleep=_fake_async_sleep,
        )
        assert aresp.status_code == 200 and aresp.content == b"done"
    assert async_sleeps == [2.5]

    with create_http_client() as c, pytest.raises(ValueError, match="max_attempts"):
        request_with_retry(c, "GET", "https://api.example.test", max_attempts=0)


async def test_live_redis_keyed_rate_limiter() -> None:
    """Exercise KeyedRateLimiter shared budget and clear against a live Redis server."""
    from infra2_sdk.storage import Redis

    url = os.environ.get("REDIS_TEST_URL", "").strip()
    if not url:
        pytest.skip("REDIS_TEST_URL is not set")

    prefix = f"sdk-live-rl-{uuid.uuid4().hex[:8]}"
    r1 = Redis(url=url)
    r2 = Redis(url=url)
    c1 = r1.async_client()
    c2 = r2.async_client()
    try:
        lim1 = KeyedRateLimiter(
            max_requests=2, window_seconds=5.0, redis_client=c1, key_prefix=prefix
        )
        lim2 = KeyedRateLimiter(
            max_requests=2, window_seconds=5.0, redis_client=c2, key_prefix=prefix
        )
        assert await lim1.async_hit("user-1") == (True, 0.0)
        assert await lim2.async_hit("user-1") == (True, 0.0)
        assert await c1.keys(f"{prefix}*")
        allowed, retry_after = await lim1.async_hit("user-1")
        assert allowed is False and retry_after > 0.0
        await lim2.async_clear("user-1")
        assert await lim1.async_hit("user-1") == (True, 0.0)
    finally:
        try:
            keys = await c1.keys(f"{prefix}*")
            if keys:
                await c1.delete(*keys)
        finally:
            await c1.aclose()
            await c2.aclose()
            r1.close()
            r2.close()

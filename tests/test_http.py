"""Black-box tests for `infra2_sdk.http`: httpx client factories, retry transport, rate limits."""

from __future__ import annotations

import asyncio
import ssl
import threading
import time
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from infra2_sdk.http import (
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

    # A client that does not retry still gets the retries of the function, also when it has
    # an `around_attempt` hook and no more than one attempt.
    for options in ({}, {"around_attempt": lambda attempt, send: send()}):
        sent.clear()
        with create_http_client(transport=httpx.MockTransport(_unavailable), **options) as plain:
            assert (
                request_with_retry(plain, "GET", url, max_attempts=3, backoff_base=0.0).status_code
                == 503
            )
        assert len(sent) == 3, options


async def test_request_with_retry_sync_async_hooks_and_validation() -> None:
    """request_with_retry handles sync/async retries, hooks, body read, and trace default."""
    with create_http_client(timeout=2.0) as default_sync:
        assert default_sync.event_hooks["request"] == []

    # Transport pre-reads response body so should_retry_response sees content without ReadError.
    seen_bodies: list[bytes] = []
    calls = {"sync": 0}

    def _sync_transport(req: httpx.Request) -> httpx.Response:
        calls["sync"] += 1
        if calls["sync"] == 1:
            return httpx.Response(200, content=b'{"retry": true}', request=req)
        return httpx.Response(200, content=b'{"ok": true}', request=req)

    hooks_log: list[int] = []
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
            around_attempt=lambda attempt, fn: (hooks_log.append(attempt), fn())[1],
            should_retry_response=lambda r: (
                seen_bodies.append(r.content) is None and b'"retry": true' in r.content
            ),
        )
        assert resp.status_code == 200 and resp.json() == {"ok": True}
    assert hooks_log == [1, 2] and seen_bodies == [b'{"retry": true}', b'{"ok": true}']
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

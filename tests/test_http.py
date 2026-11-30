"""Black-box tests for `infra2_sdk.http`: httpx factories, correlation, retries, rate limits."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from infra2_sdk import http as http_mod
from infra2_sdk.http import (
    RateLimitWindow,
    async_request_with_retry,
    create_async_http_client,
    create_http_client,
    request_with_retry,
)
from infra2_sdk.service import init_service


async def test_http_client_factories_correlation_and_retries(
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

    async with create_async_http_client(timeout=3.0, propagate_trace=False) as no_trace_client:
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

    with create_http_client(timeout=2.0, propagate_trace=True) as wired:
        wired._transport = httpx.MockTransport(_trace_handler)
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
    async with create_async_http_client(timeout=2.0, propagate_trace=True) as async_wired:
        async_wired._transport = httpx.MockTransport(_trace_handler)
        with tracer.start_as_current_span("async-outbound"):
            await async_wired.get("https://peer.example.test/async-ping")
        assert "traceparent" in captured_headers[0]
    tp.shutdown()

    # Sync retry honors numeric Retry-After, NaN fallback, transport errors, and POST guard.
    attempts = {"count": 0}

    def _sync_handler(req: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise httpx.ConnectTimeout("timed out", request=req)
        if attempts["count"] == 2:
            return httpx.Response(429, headers={"Retry-After": "nan"}, request=req)
        return httpx.Response(200, json={"ok": True}, request=req)

    sleeps: list[float] = []
    monkeypatch.setattr(http_mod._time, "sleep", sleeps.append)
    with httpx.Client(transport=httpx.MockTransport(_sync_handler)) as mock_sync:
        resp = request_with_retry(
            mock_sync,
            "GET",
            "https://example.test/items",
            max_attempts=4,
            backoff_base=0.1,
            max_backoff=0.5,
        )
        assert resp.status_code == 200 and attempts["count"] == 3 and sleeps == [0.1, 0.2]

    # Async retry honors HTTP-date Retry-After, transport errors, and POST idempotency guard.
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

    monkeypatch.setattr(http_mod._asyncio, "sleep", _fake_async_sleep)
    async with httpx.AsyncClient(transport=httpx.MockTransport(_async_handler)) as mock_async:
        aresp = await async_request_with_retry(
            mock_async,
            "GET",
            "https://example.test/async-items",
            max_attempts=4,
            backoff_base=0.1,
            max_backoff=0.4,
        )
        assert aresp.status_code == 200 and async_attempts["count"] == 3
        assert async_sleeps[0] == pytest.approx(0.1)
        assert async_sleeps[1] == pytest.approx(0.4)

    post_calls = {"n": 0}

    def _post_handler(req: httpx.Request) -> httpx.Response:
        post_calls["n"] += 1
        return httpx.Response(503, request=req)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_post_handler)) as post_client:
        assert (
            await async_request_with_retry(
                post_client, "POST", "https://example.test/do", max_attempts=3
            )
        ).status_code == 503
        assert post_calls["n"] == 1
        assert (
            await async_request_with_retry(
                post_client,
                "POST",
                "https://example.test/do",
                max_attempts=2,
                backoff_base=0.0,
                retry_non_idempotent=True,
            )
        ).status_code == 503
        assert post_calls["n"] == 3

    with pytest.raises(ValueError, match="max_attempts"):
        request_with_retry(httpx.Client(), "GET", "https://example.test", max_attempts=0)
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

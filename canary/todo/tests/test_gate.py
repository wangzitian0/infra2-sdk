"""The gate of the Canary against a stub of its own routes (`gate.py`, #324)."""

from __future__ import annotations

import json
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gate  # noqa: E402


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


@contextmanager
def _slot(
    health: dict | None = None, *, health_status: int = 200, summary_status: int = 302
) -> Iterator[str]:
    body = {
        "ok": True,
        "status": "healthy",
        "service": "platform/todo",
        "version": "v4.15.4",
        "git_sha": "abc1234",
        "canary": {"ok": True, "checked_at": _now()},
        **(health or {}),
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/api/health":
                self._send(health_status, json.dumps(body).encode())
            else:
                self._send(404, b"{}")

        def do_POST(self) -> None:  # noqa: N802
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            headers = (
                {"Location": "https://sso.example/login"}
                if summary_status in gate.SSO_STATUSES
                else {}
            )
            self._send(summary_status, b"{}", headers)

        def _send(self, status: int, payload: bytes, headers: dict | None = None) -> None:
            self.send_response(status)
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()


def test_a_healthy_slot_passes_each_gate() -> None:
    with _slot() as url:
        assert gate.check(url, service="platform/todo") == []
        assert gate.check(url, service="platform/todo", sso=True, expected_version="v4.15.4") == []
        assert gate.check(url, expected_version="abc1234") == []
        problems = gate.check(url, expected_version="local")
        assert problems and "are not 'local'" in problems[0], "a release gate needs a version"
        assert gate.main([url, "--service", "platform/todo", "--sso"]) == 0


@pytest.mark.parametrize(
    ("health", "kwargs", "problem"),
    [
        ({"ok": False, "status": "unhealthy"}, {}, "GET /api/health: ok=False"),
        ({"canary": {"ok": False, "checked_at": _now()}}, {}, "canary="),
        ({"canary": {"ok": True, "checked_at": "2020-01-01T00:00:00Z"}}, {}, "verdict is"),
        ({"canary": {"ok": True}}, {}, "verdict is None"),
        ({"canary": {"ok": True, "checked_at": "2099-01-01T00:00:00Z"}}, {}, "verdict is -"),
        ({}, {"service": "platform/other"}, "service is 'platform/todo'"),
        ({}, {"expected_version": "v9.9.9"}, "are not 'v9.9.9'"),
    ],
)
def test_each_failed_check_is_named(health: dict, kwargs: dict, problem: str) -> None:
    with _slot(health) as url:
        problems = gate.check(url, **kwargs)
    assert any(problem in p for p in problems), problems


def test_an_open_llm_route_or_a_failed_health_route_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gate, "PAUSE_SECONDS", 0.0)
    with _slot(summary_status=200) as url:
        assert gate.check(url, sso=True) == ["POST /api/todos/summary without a login: HTTP 200"]
        assert gate.check(url) == [], "without --sso the route is not checked (a local stack)"
    with _slot(health_status=503) as url:
        assert gate.check(url) == ["GET /api/health: HTTP 503"]
        assert gate.main([url]) == 1


def test_a_503_after_a_start_is_tried_again(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gate, "PAUSE_SECONDS", 0.0)
    answers = iter(
        [
            (503, "{}"),
            (
                200,
                json.dumps(
                    {"ok": True, "status": "healthy", "canary": {"ok": True, "checked_at": _now()}}
                ),
            ),
        ]
    )
    monkeypatch.setattr(gate, "_with_tries", lambda url, **_: next(answers))
    assert gate.check("http://slot") == []


def test_no_answer_is_tried_again_then_named(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gate, "PAUSE_SECONDS", 0.0)
    tries: list[str] = []

    def refuse(url: str, **_: object) -> tuple[int, str]:
        tries.append(url)
        raise OSError("connection refused")

    monkeypatch.setattr(gate, "_request", refuse)
    with pytest.raises(OSError, match="no HTTP answer after 3 tries"):
        gate.check("http://127.0.0.1:9")
    assert len(tries) == gate.TRIES
    assert gate.main(["http://127.0.0.1:9"]) == 1

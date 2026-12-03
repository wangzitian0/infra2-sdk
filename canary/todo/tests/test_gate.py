"""The gate of the Canary against a stub of its own routes (`gate.py`, #324)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from infra2_sdk.delivery import CheckRow, RuntimeHooksManifest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gate  # noqa: E402

REPO = Path(__file__).resolve().parents[3]
ROWS: dict[str, CheckRow] = {
    c.id: c
    for c in RuntimeHooksManifest.from_file(REPO / "canary/todo/runtime-hooks.manifest.json").checks
}


def _run_row(row_id: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """One row of the hooks manifest as the platform runs it: its argv from the repository root."""
    return subprocess.run(
        list(ROWS[row_id].argv),
        cwd=REPO,
        env={"PATH": os.environ["PATH"], **env},
        capture_output=True,
        text=True,
        timeout=ROWS[row_id].timeout_seconds,
    )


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
        "sdk_version": "4.15.4",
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
        assert gate.check(url, expected_version="local") == [
            "--expected-version 'local' is not a release tag vX.Y.Z"
        ], "a release gate needs a release"
        assert gate.check(url, expected_version="abc1234") == [
            "--expected-version 'abc1234' is not a release tag vX.Y.Z"
        ], "a commit names no infra2-sdk release"
        assert gate.check(url, expected_version="") == [
            "--expected-version '' is not a release tag vX.Y.Z"
        ], "an empty release is not a release"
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
        ({}, {"expected_version": "v9.9.9"}, "version is 'v4.15.4', not 'v9.9.9'"),
        ({"sdk_version": "4.15.3"}, {"expected_version": "v4.15.4"}, "sdk_version is '4.15.3'"),
        ({"sdk_version": None}, {"expected_version": "v4.15.4"}, "sdk_version is None"),
    ],
)
def test_each_failed_check_is_named(health: dict, kwargs: dict, problem: str) -> None:
    with _slot(health) as url:
        problems = gate.check(url, **kwargs)
    assert any(problem in p for p in problems), problems


def test_an_open_llm_route_or_a_failed_health_route_fails() -> None:
    with _slot(summary_status=200) as url:
        assert gate.check(url, sso=True) == ["POST /api/todos/summary without a login: HTTP 200"]
        assert gate.check(url) == [], "without --sso the route is not checked (a local stack)"
    with _slot(health_status=503) as url:
        assert gate.check(url) == ["GET /api/health: HTTP 503"]
        assert gate.main([url]) == 1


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


@pytest.mark.parametrize("row_id", ["staging_gate", "prod_gate"])
def test_a_release_gate_row_stops_without_app_version_ref(row_id: str) -> None:
    proc = _run_row(row_id, {"APP_URL": "http://127.0.0.1:9"})
    assert proc.returncode != 0
    assert "APP_VERSION_REF is not set" in proc.stderr, proc.stderr


def test_the_smoke_row_reads_api_health_also_after_a_slash() -> None:
    with _slot() as url:
        for target in (url, f"{url}/"):
            proc = _run_row("smoke", {"TARGET_URL": target, "APP_URL": "http://127.0.0.1:9"})
            assert proc.returncode == 0, (target, proc.stdout, proc.stderr)
            assert json.loads(proc.stdout.splitlines()[-1])["health_url"] == f"{url}/api/health"

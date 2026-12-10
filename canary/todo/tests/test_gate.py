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
# Each row that checks a running service runs Canary code, which needs the service key.
SERVICE_ROWS = tuple(r.id for r in ROWS.values() if "running_service" in r.needs)
# The service key that the platform sets in the App and in the hook (`INFRA_SERVICE_ID`).
KEY = "todo_v4_15/app"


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
        "service": KEY,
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
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
    ).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()


def test_a_healthy_slot_passes_each_gate() -> None:
    with _slot() as url:
        assert gate.check(url, service=KEY) == []
        assert gate.check(url, service=KEY, sso=True, expected_version="v4.15.4") == []
        assert gate.check(url, service=KEY, expected_version="local") == [
            "--expected-version 'local' is not a release tag vX.Y.Z"
        ], "a release gate needs a release"
        assert gate.check(url, service=KEY, expected_version="abc1234") == [
            "--expected-version 'abc1234' is not a release tag vX.Y.Z"
        ], "a commit names no infra2-sdk release"
        assert gate.check(url, service=KEY, expected_version="") == [
            "--expected-version '' is not a release tag vX.Y.Z"
        ], "an empty release is not a release"
        assert gate.main([url, "--service", KEY, "--sso"]) == 0


@pytest.mark.parametrize(
    ("health", "kwargs", "problem"),
    [
        ({"ok": False, "status": "unhealthy"}, {}, "GET /api/health: ok=False"),
        ({"canary": {"ok": False, "checked_at": _now()}}, {}, "canary="),
        ({"canary": {"ok": True, "checked_at": "2020-01-01T00:00:00Z"}}, {}, "verdict is"),
        ({"canary": {"ok": True}}, {}, "verdict is None"),
        ({"canary": {"ok": True, "checked_at": "2099-01-01T00:00:00Z"}}, {}, "verdict is -"),
        ({}, {"service": "todo_v4_14/app"}, "service is 'todo_v4_15/app', not 'todo_v4_14/app'"),
        ({}, {"service": ""}, "service is 'todo_v4_15/app', not ''"),
        ({}, {"expected_version": "v9.9.9"}, "version is 'v4.15.4', not 'v9.9.9'"),
        ({"sdk_version": "4.15.3"}, {"expected_version": "v4.15.4"}, "sdk_version is '4.15.3'"),
        ({"sdk_version": None}, {"expected_version": "v4.15.4"}, "sdk_version is None"),
    ],
)
def test_each_failed_check_is_named(health: dict, kwargs: dict, problem: str) -> None:
    with _slot(health) as url:
        problems = gate.check(url, **{"service": KEY, **kwargs})
    assert any(problem in p for p in problems), problems


def test_an_open_llm_route_or_a_failed_health_route_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gate, "PAUSE_SECONDS", 0.0)
    with _slot(summary_status=200) as url:
        assert gate.check(url, service=KEY, sso=True) == [
            "POST /api/todos/summary without a login: HTTP 200"
        ]
        assert gate.check(url, service=KEY) == [], "without --sso the route is not checked"
    with _slot(health_status=503) as url:
        assert gate.check(url, service=KEY) == ["GET /api/health: HTTP 503"]
        assert gate.main([url, "--service", KEY]) == 1


def test_transient_503_on_health_recovers_within_retry_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gate, "PAUSE_SECONDS", 0.0)
    responses = iter(
        [
            (503, "{}"),
            (
                200,
                json.dumps(
                    {
                        "ok": True,
                        "status": "healthy",
                        "service": KEY,
                        "canary": {"ok": True, "checked_at": _now()},
                    }
                ),
            ),
        ]
    )
    seen: list[str] = []

    def _fake_request(url: str, **_: object) -> tuple[int, str]:
        seen.append(url)
        return next(responses)

    monkeypatch.setattr(gate, "_request", _fake_request)
    assert gate.check("https://todo.example.test", service=KEY) == []
    assert len(seen) == 2


@pytest.mark.parametrize("status_code", [404, 500])
def test_non_retryable_health_status_fails_on_first_try(
    monkeypatch: pytest.MonkeyPatch, status_code: int
) -> None:
    monkeypatch.setattr(gate, "PAUSE_SECONDS", 0.0)
    seen: list[str] = []

    def _fake_request(url: str, **_: object) -> tuple[int, str]:
        seen.append(url)
        return status_code, "{}"

    monkeypatch.setattr(gate, "_request", _fake_request)
    assert gate.check("https://todo.example.test", service=KEY) == [
        f"GET /api/health: HTTP {status_code}"
    ]
    assert len(seen) == 1


def test_no_answer_is_tried_again_then_named(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gate, "PAUSE_SECONDS", 0.0)
    tries: list[str] = []

    def refuse(url: str, **_: object) -> tuple[int, str]:
        tries.append(url)
        raise OSError("connection refused")

    monkeypatch.setattr(gate, "_request", refuse)
    with pytest.raises(OSError, match="no HTTP answer after 3 tries"):
        gate.check("http://127.0.0.1:9", service=KEY)
    assert len(tries) == gate.TRIES
    assert gate.main(["http://127.0.0.1:9", "--service", KEY]) == 1


@pytest.mark.parametrize("row_id", ["staging_gate", "prod_gate"])
def test_a_release_gate_row_stops_without_app_version_ref(row_id: str) -> None:
    proc = _run_row(row_id, {"APP_URL": "http://127.0.0.1:9", "INFRA_SERVICE_ID": KEY})
    assert proc.returncode != 0
    assert "APP_VERSION_REF is not set" in proc.stderr, proc.stderr


def test_the_gate_needs_a_service_key() -> None:
    with _slot() as url, pytest.raises(SystemExit) as stop:
        gate.main([url])
    assert stop.value.code == 2, "argparse refuses a gate without --service"


def test_the_rows_of_a_running_service_are_the_smoke_and_the_four_gates() -> None:
    assert sorted(SERVICE_ROWS) == sorted(
        ["smoke", "preview_gate", "staging_gate", "prod_gate", "scheduled_audit"]
    )


@pytest.mark.parametrize("row_id", SERVICE_ROWS)
def test_a_row_of_a_running_service_stops_without_infra_service_id(row_id: str) -> None:
    # The runner gives a row only the names that it lists (`hook_env`).
    assert "INFRA_SERVICE_ID" in ROWS[row_id].required_env, row_id
    with _slot() as url:
        proc = _run_row(row_id, {"APP_URL": url, "APP_VERSION_REF": "v4.15.4"})
    assert proc.returncode != 0
    assert "INFRA_SERVICE_ID" in proc.stderr, proc.stderr


def test_a_gate_row_checks_the_service_key_of_the_hook() -> None:
    with _slot() as url:
        passed = _run_row("preview_gate", {"APP_URL": url, "INFRA_SERVICE_ID": KEY})
        assert passed.returncode == 0, (passed.stdout, passed.stderr)
        other = _run_row("preview_gate", {"APP_URL": url, "INFRA_SERVICE_ID": "todo_v4_14/app"})
    assert other.returncode == 1
    assert "service is 'todo_v4_15/app', not 'todo_v4_14/app'" in other.stderr, other.stderr


def test_the_smoke_row_reads_api_health_also_after_a_slash() -> None:
    with _slot() as url:
        for target in (url, f"{url}/"):
            env = {"TARGET_URL": target, "APP_URL": "http://127.0.0.1:9", "INFRA_SERVICE_ID": KEY}
            proc = _run_row("smoke", env)
            assert proc.returncode == 0, (target, proc.stdout, proc.stderr)
            assert json.loads(proc.stdout.splitlines()[-1])["health_url"] == f"{url}/api/health"


def test_cold_start_polling_waits_until_checked_at_populates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gate, "PAUSE_SECONDS", 0.01)
    calls = 0

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            nonlocal calls
            calls += 1
            body = {
                "ok": True,
                "status": "healthy",
                "service": KEY,
                "canary": {"ok": True, **({"checked_at": _now()} if calls >= 2 else {})},
            }
            payload = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
    ).start()
    try:
        problems = gate.check(
            f"http://127.0.0.1:{server.server_address[1]}",
            service=KEY,
            cold_start_seconds=1.0,
        )
    finally:
        server.shutdown()
    assert problems == []
    assert calls >= 2

"""The gate of the Canary against a stub of its own routes (`gate.py`, #324)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from infra2_sdk.delivery import CheckRow, RuntimeHooksManifest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gate  # noqa: E402

REPO = Path(__file__).resolve().parents[3]
MANIFEST = REPO / "canary/todo/runtime-hooks.manifest.json"
ROWS: dict[str, CheckRow] = {c.id: c for c in RuntimeHooksManifest.from_file(MANIFEST).checks}
# The rows that the file writes. The other rows are the default checks of the SDK (`inherit`).
OWN_ROWS = tuple(c["id"] for c in json.loads(MANIFEST.read_text(encoding="utf-8"))["checks"])
# The rows that check a running service, and the ones among them that run `gate.py`, which needs
# the service key. The row `sso` runs the SDK check `delivery surface`.
SERVICE_ROWS = tuple(i for i in OWN_ROWS if "running_service" in ROWS[i].needs)
GATE_ROWS = tuple(i for i in SERVICE_ROWS if "INFRA_SERVICE_ID" in ROWS[i].required_env)
# `POST /api/todos/summary` without a login: an SSO answer, never 200.
SSO_STATUSES = frozenset({301, 302, 303, 307, 308, 401, 403})
# The service key that the platform sets in the App and in the hook (`INFRA_SERVICE_ID`).
KEY = "todo_v4_16/app"


def _run_row(
    row_id: str, env: dict[str, str], *, deadline: str | None = None
) -> subprocess.CompletedProcess[str]:
    """One row of the hooks manifest as the platform runs it: its argv from the repository root.

    `deadline` replaces the 10 s of `--timeout-seconds` of a row, so that a failing row ends soon.
    """
    argv = list(ROWS[row_id].argv)
    if deadline is not None:
        assert "--timeout-seconds 10 " in argv[-1], argv
        argv[-1] = argv[-1].replace("--timeout-seconds 10 ", f"--timeout-seconds {deadline} ")
    return subprocess.run(
        argv,
        cwd=REPO,
        # The interpreter of this test first: a row runs `python3`, which must have the SDK also
        # when pytest runs from a virtual environment that is not active (no `uv run`).
        env={
            "PATH": os.pathsep.join((str(Path(sys.executable).parent), os.environ["PATH"])),
            **env,
        },
        capture_output=True,
        text=True,
        timeout=ROWS[row_id].timeout_seconds,
    )


@contextmanager
def _slot(
    health: dict | None = None,
    *,
    health_status: int = 200,
    summary_status: int = 302,
    register_status: int = 302,
) -> Iterator[str]:
    # The body of the SDK health route, with the service key that the App adds.
    body = {
        "status": "healthy",
        "checks": {name: {"ok": True, "detail": "ok"} for name in ("postgres", "redis", "s3")},
        "reasons": [],
        "service": "platform-todo",
        "infra_service_id": KEY,
        "version": "v4.16.9",
        "git_sha": "abc1234",
        "sdk_version": "4.16.9",
        **(health or {}),
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path in ("/api/health", "/health"):
                self._send(health_status, json.dumps(body).encode())
            else:
                self._send(404, b"{}")

        def do_POST(self) -> None:  # noqa: N802
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            status = register_status if self.path == "/api/users/register" else summary_status
            headers = {"Location": "https://sso.example/login"} if status in SSO_STATUSES else {}
            self._send(status, b"{}", headers)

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
        assert gate.check(url, service=KEY, expected_version="v4.16.9") == []
        assert gate.check(url, service=KEY, expected_version="local") == [
            "--expected-version 'local' is not a release tag vX.Y.Z"
        ], "a release gate needs a release"
        assert gate.check(url, service=KEY, expected_version="abc1234") == [
            "--expected-version 'abc1234' is not a release tag vX.Y.Z"
        ], "a commit names no infra2-sdk release"
        assert gate.check(url, service=KEY, expected_version="") == [
            "--expected-version '' is not a release tag vX.Y.Z"
        ], "an empty release is not a release"
        assert gate.main([url, "--service", KEY]) == 0


@pytest.mark.parametrize(
    ("health", "kwargs", "problem"),
    [
        (
            {
                "status": "degraded",
                "checks": {"redis": {"ok": False, "detail": "failed"}},
                "reasons": ["redis: failed"],
            },
            {},
            "status='degraded' reasons=['redis: failed']",
        ),
        ({"status": None}, {}, "status=None"),
        ({}, {"service": "todo_v4_15/app"}, "infra_service_id is 'todo_v4_16/app', not"),
        ({}, {"service": ""}, "infra_service_id is 'todo_v4_16/app', not ''"),
        # `service` of the SDK body is the telemetry name: the gate does not read it as the key.
        ({"infra_service_id": None, "service": KEY}, {}, "infra_service_id is None"),
        ({}, {"expected_version": "v9.9.9"}, "version is 'v4.16.9', not 'v9.9.9'"),
        ({"sdk_version": "4.16.8"}, {"expected_version": "v4.16.9"}, "sdk_version is '4.16.8'"),
        ({"sdk_version": None}, {"expected_version": "v4.16.9"}, "sdk_version is None"),
    ],
)
def test_each_failed_check_is_named(health: dict, kwargs: dict, problem: str) -> None:
    with _slot(health) as url:
        problems = gate.check(url, **{"service": KEY, **kwargs})
    assert any(problem in p for p in problems), problems


def test_a_failed_health_route_fails() -> None:
    for status_code in (404, 500, 503):
        with _slot(health_status=status_code) as url:
            assert gate.check(url, service=KEY) == [f"GET /api/health: HTTP {status_code}"]
            assert gate.main([url, "--service", KEY]) == 1


def test_the_gate_reads_the_slot_once_and_does_not_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """The wait belongs to the check `health` of the SDK: a degraded or a refused slot fails the
    gate on the first read."""
    seen: list[str] = []

    def _degraded(url: str, **_: object) -> tuple[int, str]:
        seen.append(url)
        return 200, json.dumps({"status": "degraded", "infra_service_id": KEY, "reasons": []})

    monkeypatch.setattr(gate, "_request", _degraded)
    assert gate.check("http://slot", service=KEY) == [
        "GET /api/health: status='degraded' reasons=[]"
    ]
    assert seen == ["http://slot/api/health"]

    seen.clear()

    def _refused(url: str, **_: object) -> tuple[int, str]:
        seen.append(url)
        raise OSError("connection refused")

    monkeypatch.setattr(gate, "_request", _refused)
    assert gate.main(["http://127.0.0.1:9", "--service", KEY]) == 1
    assert seen == ["http://127.0.0.1:9/api/health"]

    seen.clear()

    def _unavailable(url: str, **_: object) -> tuple[int, str]:
        seen.append(url)
        return 503, "{}"

    monkeypatch.setattr(gate, "_request", _unavailable)
    assert gate.check("http://slot", service=KEY) == ["GET /api/health: HTTP 503"]
    assert seen == ["http://slot/api/health"]


@pytest.mark.parametrize("body", ["not json", "[1, 2]"])
def test_a_body_that_is_not_a_json_object_fails(monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    monkeypatch.setattr(gate, "_request", lambda _url, **_k: (200, body))
    problems = gate.check("http://slot", service=KEY)
    assert len(problems) == 1 and "the body is not" in problems[0], problems


def test_the_sso_row_is_the_sdk_check_of_the_login_wall() -> None:
    """The gate does not read the route: `delivery surface --expect-status` does, and tries again
    until its deadline, which a single request of the gate did not."""
    row = ROWS["sso"]
    assert row.resolve_cells() == ("staging.post", "prod.post", "scheduled_audit")
    assert "infra2_sdk.delivery surface" in row.argv[-1]
    assert row.required_env == ("APP_URL",)
    # An open route is POSTed again until the deadline of the check: few attempts, and the row
    # outlives its own deadline.
    deadline = int(row.argv[-1].split("--timeout-seconds ")[1].split()[0])
    interval = int(row.argv[-1].split("--interval-seconds ")[1].split()[0])
    assert deadline // interval <= 3, (deadline, interval)
    assert row.timeout_seconds > deadline
    expected = dict(a.split("=") for a in row.argv[-1].split("'") if a.startswith("POST:"))
    assert set(expected) == {"POST:/api/users/register", "POST:/api/todos/summary"}, row.argv
    for codes in expected.values():
        assert {int(c) for c in codes.split(",")} == SSO_STATUSES
    # No gate row reads it a second time.
    assert all("--sso" not in " ".join(ROWS[i].argv) for i in GATE_ROWS)


def test_the_sso_row_passes_a_login_wall_and_fails_an_open_route() -> None:
    with _slot(summary_status=302) as url:
        passed = _run_row("sso", {"APP_URL": url})
    assert passed.returncode == 0, (passed.stdout, passed.stderr)
    for status_code in (200, 500):
        with _slot(summary_status=status_code) as url:
            failed = _run_row("sso", {"APP_URL": url}, deadline="1")
        assert failed.returncode != 0, status_code
        assert f"POST /api/todos/summary returned HTTP {status_code}" in (
            failed.stdout + failed.stderr
        ), (failed.stdout, failed.stderr)
    # No wall in front: the App takes a registration, and answers 400 to an empty one.
    with _slot(summary_status=401, register_status=400) as url:
        failed = _run_row("sso", {"APP_URL": url}, deadline="1")
    assert failed.returncode != 0
    assert "POST /api/users/register returned HTTP 400" in failed.stdout + failed.stderr


@pytest.mark.parametrize("row_id", ["staging_gate", "prod_gate"])
def test_a_release_gate_row_stops_without_app_version_ref(row_id: str) -> None:
    proc = _run_row(row_id, {"APP_URL": "http://127.0.0.1:9", "INFRA_SERVICE_ID": KEY})
    assert proc.returncode != 0
    assert "APP_VERSION_REF is not set" in proc.stderr, proc.stderr


def test_the_gate_needs_a_service_key() -> None:
    with _slot() as url, pytest.raises(SystemExit) as stop:
        gate.main([url])
    assert stop.value.code == 2, "argparse refuses a gate without --service"


def test_the_rows_of_a_running_service_are_the_default_checks_and_the_four_gates() -> None:
    assert GATE_ROWS == ("preview_gate", "staging_gate", "prod_gate", "scheduled_audit")
    assert (*GATE_ROWS, "sso") == SERVICE_ROWS
    # The Canary writes no smoke: the two default checks of the SDK come with the one line.
    assert [i for i in ROWS if i not in OWN_ROWS] == ["smoke", "health"]
    assert all("infra2_sdk.delivery poll" in " ".join(ROWS[i].argv) for i in ("smoke", "health"))


@pytest.mark.parametrize("row_id", GATE_ROWS)
def test_a_row_of_a_running_service_stops_without_infra_service_id(row_id: str) -> None:
    # The runner gives a row only the names that it lists (`hook_env`).
    assert "INFRA_SERVICE_ID" in ROWS[row_id].required_env, row_id
    with _slot() as url:
        proc = _run_row(row_id, {"APP_URL": url, "APP_VERSION_REF": "v4.16.9"})
    assert proc.returncode != 0
    assert "INFRA_SERVICE_ID" in proc.stderr, proc.stderr


def test_a_gate_row_checks_the_service_key_of_the_hook() -> None:
    with _slot() as url:
        passed = _run_row("preview_gate", {"APP_URL": url, "INFRA_SERVICE_ID": KEY})
        assert passed.returncode == 0, (passed.stdout, passed.stderr)
        other = _run_row("preview_gate", {"APP_URL": url, "INFRA_SERVICE_ID": "todo_v4_15/app"})
    assert other.returncode == 1
    assert "infra_service_id is 'todo_v4_16/app', not 'todo_v4_15/app'" in other.stderr, (
        other.stderr
    )


def test_each_cell_of_a_gate_runs_the_default_health_poll_of_the_sdk_first() -> None:
    """The gate does not wait: the check `health` that the manifest inherits does, in each cell of
    a gate and before it."""
    order = list(ROWS)
    health_cells = set(ROWS["health"].resolve_cells())
    for row_id in SERVICE_ROWS:
        assert set(ROWS[row_id].resolve_cells()) <= health_cells, row_id
        assert order.index("health") < order.index(row_id), row_id
        assert "--cold-start-seconds" not in " ".join(ROWS[row_id].argv), row_id

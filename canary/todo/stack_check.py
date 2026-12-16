"""The Canary Todo on its own stack: the integration check of the App (#324).

`python -m infra2_sdk.delivery run ci.pre --manifest canary/todo/runtime-hooks.manifest.json`
runs it as the check `stack` (or run `python3 canary/todo/stack_check.py` directly).
From the repository root:

1. Set `INFRA_SERVICE_ID` to the `service` of the hooks manifest, as infra2 sets the service
   key in each App container and hook environment. The App and the gates read it.
   Start `canary/todo/compose.yaml` with `docker compose` or `podman compose`: PostgreSQL,
   Redis, an S3 store, an OTLP stub, an LLM stub, the migrations (`db-init`) and the App. With
   `SKIP_COMPOSE_BUILD=1` and a built `infra2-canary-todo:local` image, it does not build;
   else it builds the wheel (`uv build --wheel`) and the image from it.
2. Check the App: the status verdict and the health routes with the service key, Todo CRUD,
   the LLM summary and its SSE stream, the worker, `alembic check`, `delivery check-schema`,
   the OTLP export.
3. Run the checks after a deploy against the stack, as in a preview: the command line of
   `smoke`, a default check of the SDK (the platform runs it; `delivery run` refuses an
   operation cell), and `delivery run preview.post --app-url ...` (the default check `health`,
   then `preview_gate`).
4. Stop Redis (`/api/canary/status` gives 503; `/health` stays 200 degraded), then start it.
The stack is removed at the end, also after a failure.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path

from infra2_sdk.delivery import CELL_POLICIES, CellPolicy, CheckRow, RuntimeHooksManifest

APP = "http://127.0.0.1:8000"
LLM_STUB = "http://127.0.0.1:8081"
OTLP_STUB = "http://127.0.0.1:4318"
IMAGE = "infra2-canary-todo:local"
MANIFEST = "canary/todo/runtime-hooks.manifest.json"
# The release that the stack serves: `SERVICE_VERSION` of the App in `compose.yaml`.
STACK_RELEASE = "local-standalone"
DB_URL = "postgresql://todo:local-test-postgres@postgres:5432/todo"


def _runtime() -> tuple[str, list[str]]:
    docker = shutil.which("docker")
    if (
        docker
        and subprocess.run([docker, "info"], capture_output=True, check=False).returncode == 0
    ):
        return docker, [docker, "compose", "-f", "canary/todo/compose.yaml"]
    podman = shutil.which("podman")
    if podman:
        return podman, [podman, "compose", "-f", "canary/todo/compose.yaml"]
    raise SystemExit("stack: neither a running docker daemon nor podman is available")


def _call(
    method: str, path: str, payload: object = None, headers: dict | None = None
) -> tuple[int, object]:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(f"{APP}{path}", data=data, method=method)
    req.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            text = resp.read().decode("utf-8")
            return resp.status, (json.loads(text) if text.startswith(("{", "[")) else text)
    except urllib.error.HTTPError as err:
        return err.code, err.read().decode("utf-8", "replace")


def _status(path: str) -> int:
    try:
        return _call("GET", path)[0]
    except OSError:
        return 0


def _wait(what: str, ready: Callable[[], bool], tries: int, pause: float) -> None:
    for _ in range(tries):
        if ready():
            return
        time.sleep(pause)
    raise SystemExit(f"stack: {what}")


def _json_get(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=5) as resp:
        return json.loads(resp.read().decode())


def check_app(compose: list[str]) -> None:
    status: dict = {}

    def verdict_ready() -> bool:
        try:
            code, body = _call("GET", "/api/canary/status")
        except OSError:
            return False
        if code == 200 and isinstance(body, dict):
            status.update(body)
            return True
        return False

    try:
        _wait("the App did not answer /api/canary/status with HTTP 200", verdict_ready, 120, 0.5)
    except SystemExit:
        subprocess.run([*compose, "ps"], check=False)
        subprocess.run(
            [*compose, "logs", "--tail", "40", "todo", "s3-init", "otlp-stub"], check=False
        )
        raise
    checks = {name: c["status"] for name, c in status["checks"].items()}
    expected = {
        "postgres": "pass",
        "redis": "pass",
        "s3": "pass",
        "signoz": "unconfigured",
        "openpanel": "pass",
        "authentik": "unconfigured",
    }
    assert status.get("ok") is True and checks == expected, (status.get("ok"), checks)
    service = os.environ["INFRA_SERVICE_ID"]
    assert status.get("service") == service, (status.get("service"), service)
    caps = status.get("capabilities") or {}
    assert caps.get("schema_enum") == "canary_todo_capability"
    assert caps.get("openpanel_configured") is True, caps
    assert caps.get("openpanel_api_url_set") is True, caps
    assert caps.get("openpanel_script_url_set") is True, caps
    print(f"stack: status verdict ok, {checks}")

    ui_code, ui_html = _call("GET", "/")
    assert (
        ui_code == 200
        and "local-canary-client" in str(ui_html)
        and "/openpanel/op1.js" in str(ui_html)
        and "setGlobalProperties" in str(ui_html)
        and '"globalProperties"' not in str(ui_html)
        and "browser.page_load" in str(ui_html)
        and "http://otlp-stub:4318/v1/traces" in str(ui_html)
    ), (
        ui_code,
        str(ui_html)[:300],
    )

    # `/health` of the SDK reports the telemetry name (`init_service`); `/api/health` of the
    # App reports the service key.
    code, sdk_health = _call("GET", "/health")
    assert code == 200 and sdk_health["status"] == "healthy", (code, sdk_health)  # type: ignore[index]
    code, body = _call("GET", "/api/health")
    assert code == 200, (code, body)
    assert body["ok"] is True and body["status"] == "healthy" and body["canary"]["ok"] is True, body  # type: ignore[index]
    assert body["service"] == service, body  # type: ignore[index]
    print(f"stack: /health ok; /api/health ok with service {service}")

    code, created = _call("POST", "/api/todos", {"title": "stack-crud", "capability": "redis"})
    assert code == 201 and created["capability"] == "redis", (code, created)  # type: ignore[index]
    tid = created["id"]  # type: ignore[index]
    code, listed = _call("GET", "/api/todos")
    assert code == 200 and any(row["id"] == tid for row in listed), (code, listed)  # type: ignore[union-attr]
    code, patched = _call("PATCH", f"/api/todos/{tid}", {"completed": True})
    assert code == 200 and patched["completed"] is True, (code, patched)  # type: ignore[index]
    code, deleted = _call("DELETE", f"/api/todos/{tid}")
    assert code == 200 and deleted["deleted_id"] == tid, (code, deleted)  # type: ignore[index]
    code, summary = _call("POST", "/api/todos/summary", {"limit": 5, "stream": False})
    assert code == 200 and summary["status"] == "pass", (code, summary)  # type: ignore[index]
    assert summary["decoding_version"] == "todo.summary.v1", summary  # type: ignore[index]
    assert (summary.get("summary") or {}).get("headline") == "Stub summary ok", summary  # type: ignore[union-attr]
    code, sse = _call("POST", "/api/todos/summary", {"limit": 5, "stream": True})
    assert code == 200 and all(f"event: {e}" in str(sse) for e in ("meta", "delta", "done")), sse
    stats = _json_get(f"{LLM_STUB}/stats")
    assert stats.get("chat", 0) >= 1 and stats.get("stream", 0) >= 1, stats
    code, me = _call(
        "GET",
        "/api/auth/me",
        headers={"X-authentik-username": "canary", "X-authentik-groups": "ops"},
    )
    assert code == 200 and me["authenticated"] is True and me["username"] == "canary", (code, me)  # type: ignore[index]
    print(f"stack: CRUD, LLM summary, SSE and auth ok (deleted id={tid})")

    worker = subprocess.run(
        [
            *compose,
            "exec",
            "-T",
            "-e",
            "OTEL_SERVICE_NAME=platform-todo-worker",
            "todo",
            "python",
            "/app/worker.py",
            "--once",
            "--validate-env",
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    records = [json.loads(line) for line in worker.stdout.splitlines() if line.strip()]
    result = records[-1]
    assert result.get("ok") is True and result.get("status_code") == 200, result
    assert result.get("service") == "platform-todo" and result.get("health_url", "").endswith(
        "/health"
    ), result
    assert any(
        r.get("logger") == "platform-todo-worker"
        and r.get("service.name") == "platform-todo-worker"
        for r in records[:-1]
    ), records[:-1]
    print("stack: worker ok")

    # Resident worker loop handles SIGTERM cleanly inside the container and exits 0.
    resident = subprocess.run(
        [
            *compose,
            "exec",
            "-T",
            "-e",
            "OTEL_SERVICE_NAME=platform-todo-worker",
            "todo",
            "sh",
            "-c",
            'python /app/worker.py --interval 1 & pid=$!; sleep 2; kill -TERM "$pid"; wait "$pid"',
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    resident_records = [json.loads(line) for line in resident.stdout.splitlines() if line.strip()]
    assert any(r.get("ok") is True for r in resident_records), resident.stdout
    print("stack: resident worker SIGTERM ok")

    # The migrations make what METADATA declares, and the database is at head: class A.
    subprocess.run(
        [*compose, "exec", "-T", "todo", "alembic", "-c", "/app/alembic.ini", "check"],
        check=True,
        timeout=60,
    )
    schema = subprocess.run(
        [
            *compose,
            "exec",
            "-T",
            "todo",
            "python",
            "-m",
            "infra2_sdk.delivery",
            "check-schema",
            # The `schema_check` of the hooks manifest names the metadata and the Alembic
            # config: the same source that infra2 reads before a deploy.
            "--manifest",
            "/app/runtime-hooks.manifest.json",
            "--db-url",
            DB_URL,
            "--label",
            "canary/todo",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    report = json.loads(schema.stdout.splitlines()[-1])
    assert report["rollback_class"] == "A", report
    assert report["migrations_managed"] is True and report["migrations_pending"] is False, report
    print("stack: alembic check and delivery check-schema ok (class A)")

    def otlp_ready() -> bool:
        try:
            s = _json_get(f"{OTLP_STUB}/stats")
        except OSError:
            return False
        return (
            s.get("traces", 0) > 0
            and s.get("metrics", 0) > 0
            and s.get("logs", 0) > 0
            and s.get("openpanel_events", 0) >= 1
            and "canary_todo_created" in (s.get("openpanel_names") or [])
            and "canary_probe_completed" not in (s.get("openpanel_names") or [])
        )

    _wait(
        "the OTLP/OpenPanel stub did not receive traces, metrics, logs and OpenPanel events",
        otlp_ready,
        60,
        0.5,
    )
    print(f"stack: OTLP & OpenPanel export ok {_json_get(f'{OTLP_STUB}/stats')}")


def check_smoke() -> None:
    """The `smoke` row as the platform runs it in each `*.operation` cell: its command line
    from the repository root, with `APP_URL` and the release that the stack serves
    (`APP_VERSION_REF`). The manifest inherits the row from the SDK (`inherit`). `delivery run`
    refuses these cells."""
    manifest = RuntimeHooksManifest.from_file(MANIFEST)
    smoke: CheckRow = next(c for c in manifest.checks if c.id == "smoke")
    assert smoke.resolve_cells() == ("staging.operation", "prod.operation"), smoke.resolve_cells()
    env = os.environ | {"APP_URL": APP, "APP_VERSION_REF": STACK_RELEASE}
    subprocess.run(list(smoke.argv), check=True, timeout=smoke.timeout_seconds, env=env)
    print(f"stack: smoke ok (budget {smoke.timeout_seconds:g} s)")


def check_gates() -> None:
    """The gates of the App run as in a preview, through the pipeline of the SDK.

    The time limit comes from the SDK standard, as `delivery run` computes it: the sum of the
    timeouts of the gate rows (`CheckRow`), at most the budget of the cell (`CellPolicy`).
    """
    manifest = RuntimeHooksManifest.from_file(MANIFEST)
    gates: list[CheckRow] = [c for c in manifest.checks if "preview.post" in c.resolve_cells()]
    assert gates, f"{MANIFEST} has no gate for preview.post"
    cell: CellPolicy = CELL_POLICIES["preview.post"]
    budget = min(sum(g.timeout_seconds for g in gates), cell.budget_seconds)
    subprocess.run(
        [
            sys.executable,
            "-m",
            "infra2_sdk.delivery",
            "run",
            "preview.post",
            "--manifest",
            MANIFEST,
            "--app-url",
            APP,
        ],
        check=True,
        timeout=budget + 30,
    )
    ids = ", ".join(g.id for g in gates)
    print(f"stack: delivery run preview.post ok ({ids}; budget {budget:g} s)")


def check_fault(compose: list[str]) -> None:
    """Redis stops: /api/canary/status gives 503, /health stays 200 degraded, then recover."""
    subprocess.run([*compose, "stop", "redis"], check=True, capture_output=True, timeout=60)
    _wait(
        "no 503 on /api/canary/status with Redis stopped",
        lambda: _status("/api/canary/status") == 503,
        30,
        1.0,
    )

    def _health_degraded() -> bool:
        h_code, h_body = _call("GET", "/health")
        return (
            h_code == 200
            and isinstance(h_body, dict)
            and h_body.get("status") == "degraded"
            and h_body.get("checks", {}).get("redis", {}).get("ok") is False
            and h_body.get("checks", {}).get("redis", {}).get("detail") == "failed"
        )

    _wait(
        "/health did not report degraded with redis failed after Redis stopped",
        _health_degraded,
        15,
        0.5,
    )
    subprocess.run([*compose, "start", "redis"], check=True, capture_output=True, timeout=60)

    def _health_recovered() -> bool:
        h_code, h_body = _call("GET", "/health")
        return (
            h_code == 200
            and isinstance(h_body, dict)
            and h_body.get("status") == "healthy"
            and h_body.get("checks", {}).get("redis", {}).get("ok") is True
        )

    _wait(
        "/health did not return to healthy after Redis started",
        _health_recovered,
        30,
        1.0,
    )
    # The SDK poll and surface probes prove /api/health recovery too.
    subprocess.run(
        [
            sys.executable,
            "-m",
            "infra2_sdk.delivery",
            "poll",
            "--url",
            f"{APP}/api/health",
            "--timeout-seconds",
            "15",
            "--interval-seconds",
            "1",
        ],
        check=True,
        timeout=30,
    )
    subprocess.run(
        [
            sys.executable,
            "-m",
            "infra2_sdk.delivery",
            "surface",
            "--url",
            APP,
            "--timeout-seconds",
            "15",
            "--interval-seconds",
            "1",
            "--json",
        ],
        check=True,
        timeout=30,
    )
    print("stack: Redis stop gives /api/canary/status 503 and /health 200 degraded; start recovers")


def main() -> int:
    # The stack plays the platform: compose gives the key to the App container, and
    # `delivery run preview.post` gives it to the gate rows.
    os.environ["INFRA_SERVICE_ID"] = RuntimeHooksManifest.from_file(MANIFEST).service
    runtime, compose = _runtime()
    # A run that the pipeline killed at its timeout (SIGKILL) left its stack: remove it first,
    # so the ports are free. The `finally` below covers each run that ends in Python.
    subprocess.run([*compose, "down", "--volumes"], capture_output=True, check=False, timeout=300)
    try:
        built = subprocess.run(
            [runtime, "image", "inspect", IMAGE], capture_output=True, check=False
        )
        if os.environ.get("SKIP_COMPOSE_BUILD") == "1" and built.returncode == 0:
            subprocess.run([*compose, "up", "--no-build", "-d"], check=True, timeout=300)
        else:
            # The image installs the wheel in dist/: build it from this tree first.
            shutil.rmtree("dist", ignore_errors=True)
            subprocess.run(["uv", "build", "--wheel", "--out-dir", "dist"], check=True, timeout=300)
            subprocess.run([*compose, "up", "--build", "-d"], check=True, timeout=900)
        check_app(compose)
        check_smoke()
        check_gates()
        check_fault(compose)
    finally:
        subprocess.run(
            [*compose, "down", "--volumes"], capture_output=True, check=False, timeout=300
        )
    print("stack: passed")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(line_buffering=True)  # progress lines survive a kill
    if not Path(MANIFEST).is_file():
        raise SystemExit("stack: run from the repository root")
    sys.exit(main())

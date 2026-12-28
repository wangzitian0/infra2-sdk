"""The Canary Todo on its own stack: the integration check of the App (#324).

`python -m infra2_sdk.delivery run ci.pre --manifest canary/todo/runtime-hooks.manifest.json`
runs it as the check `stack` (or run `python3 canary/todo/stack_check.py` directly).
From the repository root:

1. Set `INFRA_SERVICE_ID` to the `service` of the hooks manifest, as infra2 sets the service
   key in each App container and hook environment. The App and the gates read it.
   Start `canary/todo/compose.yaml` with `docker compose` or `podman compose`: the stand-ins
   of the testkit (PostgreSQL, Redis, S3, an OpenTelemetry Collector, OpenPanel, the model)
   and the App (its start command runs the migrations). With `SKIP_COMPOSE_BUILD=1` and a
   built `infra2-canary-todo:local` image, it does not build; else it builds the wheel
   (`uv build --wheel`) and the image from it.
2. Check the App: the status verdict and the health routes with the service key, Todo CRUD,
   the LLM summary and its SSE stream, `journey.py --read-only` in the image, the worker,
   `alembic check`, `delivery check-schema`, and what the stand-ins received: OTLP signals by
   service name, OpenPanel events, model calls.
3. Run the checks after a deploy against the stack, as in a preview: the command line of
   `smoke`, a default check of the SDK (the platform runs it; `delivery run` refuses an
   operation cell), and `delivery run preview.post --app-url ...` (the default check `health`,
   then `preview_gate`).
4. Stop each gating dependency in turn (Redis, S3, PostgreSQL). Each stop turns its probe red:
   `/api/health` stays 200 and its body says `degraded` and names the check, `/api/canary/status`
   gives 503, and the gate fails. Then start the dependency: all of it is healthy again.
The stack is removed at the end, also after a failure.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path

from infra2_sdk.delivery import CELL_POLICIES, CellPolicy, CheckRow, RuntimeHooksManifest
from infra2_sdk.llm import LlmReplayServer

sys.path.insert(0, str(Path(__file__).resolve().parent))
from operations import EVERY_OPERATION, OPERATION_METRIC  # noqa: E402

APP = "http://127.0.0.1:8000"
# The default host ports of the testkit.
LLM = "http://127.0.0.1:28081"
OPENPANEL = "http://127.0.0.1:24400"
OTLP_SIGNALS = "http://127.0.0.1:24319"
IMAGE = "infra2-canary-todo:local"
MANIFEST = "canary/todo/runtime-hooks.manifest.json"
# The release that the stack serves: `SERVICE_VERSION` of the App in `compose.yaml`.
STACK_RELEASE = "local-standalone"
DB_URL = "postgresql://testkit:testkit-postgres@postgres:5432/testkit"
GATE = "canary/todo/gate.py"
# The gating dependencies: the name of each check of `init_service` is the compose service.
GATING = {"redis": True, "s3": True, "postgres": True}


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
        text = err.read().decode("utf-8", "replace")
        return err.code, (json.loads(text) if text.startswith(("{", "[")) else text)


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
            [
                *compose,
                "logs",
                "--tail",
                "40",
                "todo",
                "s3-init",
                "s3",
                "otlp",
                "openpanel",
                "prefect",
                "reminders",
            ],
            check=False,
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
        and "http://openpanel:4400/op1.js" in str(ui_html)
        and "setGlobalProperties" in str(ui_html)
        and '"globalProperties"' not in str(ui_html)
        and "browser.page_load" in str(ui_html)
        and "http://otlp:4318/v1/traces" in str(ui_html)
    ), (
        ui_code,
        str(ui_html)[:300],
    )

    # Both routes are the routes of the SDK (`init_service`): `service` is the telemetry name,
    # `checks` holds one entry for each gating dependency, and the App adds its service key.
    for route in ("/health", "/api/health"):
        code, body = _call("GET", route)
        assert code == 200 and body["status"] == "healthy", (route, code, body)  # type: ignore[index]
        assert {n: c["ok"] for n, c in body["checks"].items()} == GATING, body  # type: ignore[index,union-attr]
        assert body["infra_service_id"] == service, body  # type: ignore[index]
    print(f"stack: /health and /api/health healthy; service key {service}")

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
    assert summary["decoding_version"] == "todo.summary.v2", summary  # type: ignore[index]
    assert (summary.get("summary") or {}).get("headline") == "Stub summary ok", summary  # type: ignore[union-attr]
    code, sse = _call("POST", "/api/todos/summary", {"limit": 5, "stream": True})
    assert code == 200 and all(f"event: {e}" in str(sse) for e in ("meta", "delta", "done")), sse
    code, me = _call(
        "GET",
        "/api/auth/me",
        headers={"X-authentik-username": "canary", "X-authentik-groups": "ops"},
    )
    assert code == 200 and me["authenticated"] is True and me["username"] == "canary", (code, me)  # type: ignore[index]
    code, cf_me = _call(
        "GET",
        "/api/auth/me",
        headers={"Cf-Access-Authenticated-User-Email": "canary@example.invalid"},
    )
    assert (
        code == 200
        and cf_me["authenticated"] is True  # type: ignore[index]
        and cf_me["username"] == "canary@example.invalid"  # type: ignore[index]
        and cf_me["email"] == "canary@example.invalid"  # type: ignore[index]
    ), (code, cf_me)
    print(f"stack: CRUD, LLM summary, SSE and auth ok (deleted id={tid})")

    # The journey ships in the image. Read-only here: a presigned URL of this stack names a port
    # of the host; the job `app-images` runs the whole journey from the host (`journeys/`).
    journey = [*compose, "exec", "-T", "todo", "python", "/app/journey.py"]
    subprocess.run([*journey, "http://127.0.0.1:8000", "--read-only"], check=True, timeout=60)
    print("stack: journey.py --read-only in the image ok")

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
    # The exporter may log after the result: take the last line that is a result.
    result = [r for r in records if "health_url" in r][-1]
    assert result.get("ok") is True and result.get("status_code") == 200, result
    assert result.get("service") == "platform-todo" and result.get("health_url", "").endswith(
        "/health"
    ), result
    assert any(
        r.get("logger") == "platform-todo-worker"
        and r.get("service.name") == "platform-todo-worker"
        for r in records
    ), records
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

    # The catalog snapshot reads the real catalog: a migration that drops a column is named.
    def schema_cmd(*args: str) -> list[str]:
        return [
            *compose,
            "exec",
            "-T",
            "todo",
            "python",
            "-m",
            "infra2_sdk.delivery",
            "check-schema",
            "--db-url",
            DB_URL,
            *args,
        ]

    def run_sql(statement: str) -> None:
        code = (
            "import psycopg, sys\n"
            "with psycopg.connect(sys.argv[1], autocommit=True) as conn:\n"
            "    conn.execute(sys.argv[2])"
        )
        subprocess.run(
            [*compose, "exec", "-T", "todo", "python", "-c", code, DB_URL, statement],
            check=True,
            timeout=30,
        )

    snapshot = "/tmp/catalog-snapshot.json"
    run_sql("ALTER TABLE todos ADD COLUMN snapshot_probe text, ADD COLUMN snapshot_probe_n integer")
    run_sql("CREATE VIEW snapshot_probe_view AS SELECT id FROM todos")
    try:
        subprocess.run(schema_cmd("--write-snapshot", snapshot), check=True, timeout=60)
        same = subprocess.run(
            schema_cmd("--against", snapshot, "--json"),
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )
        assert json.loads(same.stdout.splitlines()[-1])["catalog_changes"] == [], same.stdout
        # The "migration": a lost column, a lost view and a changed type.
        run_sql("DROP VIEW snapshot_probe_view")
        run_sql("ALTER TABLE todos DROP COLUMN snapshot_probe")
        run_sql("ALTER TABLE todos ALTER COLUMN snapshot_probe_n TYPE bigint")
        lost = subprocess.run(
            schema_cmd("--against", snapshot, "--json"),
            capture_output=True,
            text=True,
            timeout=60,
        )
    finally:
        run_sql("DROP VIEW IF EXISTS snapshot_probe_view")
        run_sql(
            "ALTER TABLE todos DROP COLUMN IF EXISTS snapshot_probe, "
            "DROP COLUMN IF EXISTS snapshot_probe_n"
        )
    assert lost.returncode == 1, (lost.returncode, lost.stdout, lost.stderr)
    changes = json.loads(lost.stdout.splitlines()[-1])["catalog_changes"]
    assert sorted(changes) == sorted(
        [
            "lost view public.snapshot_probe_view",
            "lost column public.todos.snapshot_probe",
            "type of public.todos.snapshot_probe_n: integer -> bigint",
        ]
    ), changes
    print("stack: delivery check-schema --against names a lost view, column and type (class C)")

    seen: dict = {}

    def received() -> bool:
        try:
            seen["otlp"] = _json_get(f"{OTLP_SIGNALS}/signals")
            seen["openpanel"] = _json_get(f"{OPENPANEL}/received")
        except OSError:
            return False
        events = [
            e["body"]["payload"].get("name")
            for e in seen["openpanel"]["accepted"]
            if e["body"]["type"] == "track"
        ]
        return (
            seen["otlp"].get("platform-todo") == ["logs", "metrics", "traces"]
            and {"logs", "traces"} <= set(seen["otlp"].get("platform-todo-worker", []))
            and "canary_todo_created" in events
            and "canary_probe_completed" not in events
            and not seen["openpanel"]["refused"]
        )

    try:
        _wait("the stand-ins did not receive what the App sends", received, 60, 0.5)
    except SystemExit:
        print(f"stack: received {seen}")
        raise
    print(f"stack: OTLP signals {seen['otlp']} and OpenPanel events ok")


def _records(compose: list[str]) -> list[dict]:
    """Each whole OTLP record of the collector's file. The collector appends while this reads: a
    tail without its newline is a record that the next read gets."""
    code = (
        "import sys; sys.stdout.write("
        "open('/data/signals.jsonl', encoding='utf-8', errors='replace').read())"
    )
    shown = subprocess.run(
        [*compose, "exec", "-T", "otlp-signals", "python", "-c", code],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    whole = shown.stdout.split("\n")[:-1]
    return [json.loads(line) for line in whole if line.startswith("{")]


def _seen_operations(compose: list[str], trace_id: str) -> dict[str, set[str]]:
    """The actions of `OPERATIONS` in each of the three signals, for the trace of one journey.
    A metric has no trace: it names the action only."""
    events = {
        e["body"]["payload"]["name"]
        for e in _json_get(f"{OPENPANEL}/received")["accepted"]
        if e["body"]["type"] == "track"
        and e["body"]["payload"].get("properties", {}).get("trace_id") == trace_id
    }
    logs: set[str] = set()
    metrics: set[str] = set()
    delivery: set[str] = set()
    for record in _records(compose):
        for resource in record.get("resourceLogs", []):
            for scope in resource["scopeLogs"]:
                for entry in scope["logRecords"]:
                    words = str(entry.get("body", {}).get("stringValue", "")).split()
                    ours = entry.get("traceId") == trace_id and words[:2] == ["todo", "operation"]
                    if ours and words[-1] == "outcome=ok":
                        logs.add(words[2])
        for resource in record.get("resourceMetrics", []):
            for scope in resource["scopeMetrics"]:
                for metric in scope["metrics"]:
                    if metric["name"] != OPERATION_METRIC:
                        continue
                    for point in metric["sum"]["dataPoints"]:
                        labels = {
                            a["key"]: a["value"].get("stringValue") for a in point["attributes"]
                        }
                        if labels.get("outcome") == "ok":
                            metrics.add(labels["operation"])
        for resource in record.get("resourceSpans", []):
            for scope in resource["scopeSpans"]:
                delivery |= {
                    span["name"] for span in scope["spans"] if span.get("traceId") == trace_id
                }
    return {"events": events, "logs": logs, "metrics": metrics, "spans": delivery}


def check_journey(compose: list[str]) -> None:
    """The whole journey from the host, then each action of it in the stand-ins: the product
    event, the log line and the metric. The reminder runs in the `reminders` service."""
    registered = [*compose, "exec", "-T", "reminders", "python", "/app/reminders.py"]
    _wait(
        "the reminder deployment is not registered",
        lambda: subprocess.run([*registered, "--registered"], check=False).returncode == 0,
        30,
        1.0,
    )
    done = subprocess.run(
        [sys.executable, "canary/todo/journey.py", APP, "--summary"],
        capture_output=True,
        text=True,
        check=False,
        timeout=150,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    report = json.loads(done.stdout)
    missing: dict[str, list[str]] = {}

    def complete() -> bool:
        seen = _seen_operations(compose, report["trace_id"])
        missing.clear()
        for signal in ("events", "logs", "metrics"):
            if lost := EVERY_OPERATION - seen[signal]:
                missing[signal] = sorted(lost)
        if "canary.reminder.deliver" not in seen["spans"]:
            missing["spans"] = ["canary.reminder.deliver"]
        return not missing

    try:
        _wait("actions of the journey are not in the stand-ins", complete, 30, 1.0)
    except SystemExit:
        print(f"stack: missing {missing}")
        raise
    print(
        f"stack: journey ok; {len(EVERY_OPERATION)} actions in events, logs and metrics "
        f"(trace {report['trace_id']})"
    )


def _complete(base_url: str, prompt: str) -> tuple[int, bytes]:
    body = {"model": "glm-4.5-air", "max_tokens": 512}
    body["messages"] = [{"role": "user", "content": prompt}]
    request = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": "Bearer local-test-llm-key"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def check_llm_replay() -> None:
    """Record one answer of the model stand-in, replay it with no upstream, refuse a new one."""
    with tempfile.TemporaryDirectory() as recordings:
        upstream = {"upstream_url": f"{LLM}/v1", "upstream_api_key": "local-test-llm-key"}
        with LlmReplayServer(recordings, **upstream) as recorder:
            status, answer = _complete(recorder.base_url, "replay probe")
            assert (status, recorder.recorded) == (200, 1), (status, answer)
        with LlmReplayServer(recordings) as replay:
            assert _complete(replay.base_url, "replay probe") == (200, answer)
            assert _complete(replay.base_url, "another probe")[0] == 400
            assert (replay.served, replay.missed, replay.unused()) == (1, 1, [])
    print("llm replay: record, replay and miss hold")


def check_model_calls() -> None:
    """Each call that the model stand-in received, from the App and from the replay check."""
    model = _json_get(f"{LLM}/received")
    asked = [request["body"] for request in model["accepted"]]
    assert not model["refused"] and {bool(b.get("stream")) for b in asked} == {False, True}, model
    # The decoding of the App reaches the provider: `TODO_SUMMARY_DECODING.max_tokens`.
    assert all(b.get("max_tokens") == 512 for b in asked), asked
    print(f"stack: {len(asked)} model calls ok")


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


def _checks_of(path: str) -> dict[str, bool]:
    """``{check: ok}`` of a health route, empty when the route does not answer 200 JSON."""
    try:
        code, body = _call("GET", path)
    except OSError:
        return {}
    if code != 200 or not isinstance(body, dict):
        return {}
    return {n: c.get("ok") is True for n, c in (body.get("checks") or {}).items()}


def check_cut(compose: list[str], dep: str) -> None:
    """One gating dependency stops. Its probe turns red and no other probe does: `/api/health`
    answers 200 with `status: degraded` and names the check, `/api/canary/status` gives 503, and
    the gate fails. After the dependency starts, the App is healthy again."""
    others = {n: True for n in GATING if n != dep}
    subprocess.run([*compose, "stop", dep], check=True, capture_output=True, timeout=60)
    try:
        _wait(
            f"/api/health did not report degraded with {dep} failed after {dep} stopped",
            lambda: _checks_of("/api/health") == {**others, dep: False},
            40,
            1.0,
        )
        code, body = _call("GET", "/api/health")
        assert code == 200 and body["status"] == "degraded", (code, body)  # type: ignore[index]
        assert any(r.startswith(f"{dep}:") for r in body["reasons"]), body  # type: ignore[index]
        _wait(
            f"no 503 on /api/canary/status with {dep} stopped",
            lambda: _status("/api/canary/status") == 503,
            20,
            1.0,
        )
        _, canary = _call("GET", "/api/canary/status")
        assert canary["failed"] == [dep] and canary["checks"][dep]["status"] == "fail", canary  # type: ignore[index]
        gate = subprocess.run(
            [sys.executable, GATE, APP, "--service", os.environ["INFRA_SERVICE_ID"]],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        assert gate.returncode == 1 and "status='degraded'" in gate.stderr, (gate.returncode, gate)
        print(
            f"stack: {dep} stopped: /api/health 200 degraded {body['reasons']}; "  # type: ignore[index]
            f"/api/canary/status 503; gate exit {gate.returncode}: {gate.stderr.strip()}"
        )
    finally:
        subprocess.run([*compose, "start", dep], check=True, capture_output=True, timeout=60)
    _wait(
        f"/api/health did not return to healthy after {dep} started",
        lambda: _checks_of("/api/health") == GATING and _status("/api/canary/status") == 200,
        60,
        1.0,
    )
    print(f"stack: {dep} started: /api/health healthy, /api/canary/status 200")


def check_faults(compose: list[str]) -> None:
    for dep in GATING:
        check_cut(compose, dep)
    # The SDK surface probe proves the recovery too.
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
    print(f"stack: each of {', '.join(GATING)} stopped and started; the App recovered")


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
        check_journey(compose)
        check_llm_replay()
        check_smoke()
        check_gates()
        check_faults(compose)
        check_model_calls()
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

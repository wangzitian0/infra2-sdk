"""The Canary Todo on its own stack: the integration check of the App (#324).

CI runs it, from the repository root: `python3 canary/todo/stack_check.py`.

1. Set `INFRA_SERVICE_ID` to the `service` of the hooks manifest, as infra2 sets the service
   key in each App container. The App and its gate read it.
   Start `canary/todo/compose.yaml` with `docker compose` or `podman compose`: the App
   template of the testkit (the stand-ins PostgreSQL, Redis, S3, an OpenTelemetry Collector,
   OpenPanel, the model and Prefect, then the SDK's check of them) and the App (its start
   command runs the migrations). With `SKIP_COMPOSE_BUILD=1` and both images built
   (`infra2-canary-todo:local`, `infra2-testkit:local`), it does not build; else it builds the
   wheel (`uv build --wheel`) and both images from it.
2. Check the App: the status verdict and the health routes with the service key, a sign-in,
   Todo CRUD,
   the LLM summary and its SSE stream, `journey.py --read-only` in the image, the worker,
   `alembic check`, `delivery check-schema`, and what the stand-ins received: OTLP signals by
   service name, OpenPanel events, model calls.
   `check.py` runs the journey and reads back what it left; nothing may stay unchecked.
   The weekly report is recorded once through the App and replayed with the model stopped.
3. Check it as after a deploy: poll its health route for the release of the stack, then run the
   row `preview_gate` of the hooks manifest.
4. With that stack removed, check the image as a platform that has only the image: the stand-ins
   and variables that `python -m infra2_sdk.testkit fragment` and `fragment-env` print from it,
   plus PostgreSQL, Redis, S3 and Prefect.
Each stack is removed at the end, also after a failure.

A host port of the testkit that another stack holds moves with `TESTKIT_<NAME>_PORT`.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import yaml

from infra2_sdk.llm import LlmStandIn
from infra2_sdk.service import CheckDetail, HealthResponse
from infra2_sdk.testkit import standin_env, test_database

sys.path.insert(0, str(Path(__file__).resolve().parent))
from demo_data import demo_tasks  # noqa: E402
from journey import _app_opener  # noqa: E402

APP = "http://127.0.0.1:8000"
# The host ports of the testkit: its defaults, or `TESTKIT_<NAME>_PORT`, as compose reads them.
_PORTS = {k: v for k, v in os.environ.items() if k.startswith("TESTKIT_") and k.endswith("_PORT")}
_DEFAULTS = standin_env(_PORTS)
LLM = _DEFAULTS["LLM_BASE_URL"].removesuffix("/v1")
OPENPANEL = _DEFAULTS["OPENPANEL_API_URL"]
PREFECT = _DEFAULTS["PREFECT_API_URL"].rstrip("/")
OTLP_SIGNALS = f"http://127.0.0.1:{_PORTS.get('TESTKIT_OTLP_SIGNALS_PORT', '24319')}"
MAIL = f"http://127.0.0.1:{_PORTS.get('TESTKIT_MAIL_PORT', '28025')}"
# The project and the network of the check of the image alone (`check_image_alone`).
ALONE = "infra2-canary-alone"
# The key of the model stand-in (`testkit.env`), and the port of the replay server on the host.
LLM_KEY = "local-test-llm-key"
REPLAY_PORT = 28090
SCHEDULED_DEPLOYMENT = "job-scheduled/platform-todo-sched-reminder-sweep"
# The App and the SDK image of the template.
IMAGES = ("infra2-canary-todo:local", "infra2-testkit:local")
MANIFEST = "canary/todo/runtime-hooks.manifest.json"
# The release that the stack serves: `SERVICE_VERSION` of the App in `compose.yaml`.
STACK_RELEASE = "local-standalone"
DB_URL = "postgresql://testkit:testkit-postgres@postgres:5432/testkit"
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


# One browser: it keeps the session cookie, `Secure` as it is, on this plain-HTTP stack too.
_BROWSER = _app_opener()


def _call(
    method: str, path: str, payload: object = None, headers: dict | None = None
) -> tuple[int, object]:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(f"{APP}{path}", data=data, method=method)
    req.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with _BROWSER.open(req, timeout=30) as resp:
            text = resp.read().decode("utf-8")
            return resp.status, (json.loads(text) if text.startswith(("{", "[")) else text)
    except urllib.error.HTTPError as err:
        text = err.read().decode("utf-8", "replace")
        return err.code, (json.loads(text) if text.startswith(("{", "[")) else text)


def _sign_in() -> None:
    """An anonymous write is refused; then this browser registers and signs in."""
    code, body = _call("POST", "/api/todos", {"title": "nobody"})
    assert code == 401, (code, body)
    email, password = f"stack-{secrets.token_hex(4)}@example.com", secrets.token_urlsafe(18)
    account = {"email": email, "password": password, "display_name": "Stack check"}
    code, made = _call("POST", "/api/users/register", account)
    assert code == 201, (code, made)
    form = urllib.parse.urlencode({"username": email, "password": password}).encode()
    request = urllib.request.Request(f"{APP}/api/users/login", data=form, method="POST")
    request.add_header("Content-Type", "application/x-www-form-urlencoded")
    with _BROWSER.open(request, timeout=30) as resp:
        assert resp.status == 204, resp.status


def _wait(what: str, ready: Callable[[], bool], tries: int, pause: float) -> None:
    for _ in range(tries):
        if ready():
            return
        time.sleep(pause)
    raise SystemExit(f"stack: {what}")


def _json_get(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=5) as resp:
        return json.loads(resp.read().decode())


def _json_post(url: str, payload: object) -> object:
    data = json.dumps(payload).encode()
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}, method="POST"
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read().decode())


def _completed_scheduled_run_ids() -> set[str]:
    """Return IDs of completed ``auto_scheduled`` runs currently recorded by Prefect."""
    deployment = _json_get(f"{PREFECT}/deployments/name/{SCHEDULED_DEPLOYMENT}")
    deployment_id = deployment.get("id")
    if not deployment_id:
        raise ValueError(f"deployment missing id: {deployment}")
    runs = _json_post(
        f"{PREFECT}/flow_runs/filter",
        {
            "deployments": {"id": {"any_": [deployment_id]}},
            "flow_runs": {"state": {"type": {"any_": ["COMPLETED"]}}},
            "sort": "END_TIME_DESC",
            "limit": 50,
        },
    )
    return {
        str(run["id"])
        for run in (runs if isinstance(runs, list) else [])
        if run.get("auto_scheduled") is True and (run.get("state") or {}).get("type") == "COMPLETED"
    }


def check_scheduled_job(
    compose: list[str],
    *,
    timeout_seconds: float = 45.0,
    seen_completed_ids: set[str] | None = None,
    dump_logs_on_failure: bool = True,
) -> set[str]:
    """Wait until Prefect records at least one new completed ``auto_scheduled`` sweep run."""
    seen = set(seen_completed_ids or ())
    deadline = time.monotonic() + timeout_seconds
    last_summary = "deployment not queried"
    deployment_id = None
    while True:
        try:
            deployment = _json_get(f"{PREFECT}/deployments/name/{SCHEDULED_DEPLOYMENT}")
            deployment_id = deployment.get("id")
            if not deployment_id:
                last_summary = f"deployment missing id: {deployment}"
            else:
                runs = _json_post(
                    f"{PREFECT}/flow_runs/filter",
                    {
                        "deployments": {"id": {"any_": [deployment_id]}},
                        "flow_runs": {"state": {"type": {"any_": ["COMPLETED"]}}},
                        "sort": "END_TIME_DESC",
                        "limit": 50,
                    },
                )
                completed = {
                    str(run["id"])
                    for run in (runs if isinstance(runs, list) else [])
                    if run.get("auto_scheduled") is True
                    and (run.get("state") or {}).get("type") == "COMPLETED"
                }
                if new_ids := completed - seen:
                    print(
                        f"stack: scheduled job completed {len(new_ids)} new auto_scheduled run(s)"
                    )
                    return seen | completed
                states = [
                    ((run.get("state") or {}).get("type"), bool(run.get("auto_scheduled")))
                    for run in (runs if isinstance(runs, list) else [])
                ]
                last_summary = f"no new completed auto_scheduled run (completed={states[:10]})"
        except (OSError, ValueError, urllib.error.HTTPError) as exc:
            last_summary = f"prefect query failed: {exc}"
        if time.monotonic() >= deadline:
            if dump_logs_on_failure:
                if deployment_id:
                    try:
                        earliest = _json_post(
                            f"{PREFECT}/flow_runs/filter",
                            {
                                "deployments": {"id": {"any_": [deployment_id]}},
                                "sort": "EXPECTED_START_TIME_ASC",
                                "limit": 10,
                            },
                        )
                        print(
                            "stack: earliest scheduled runs:",
                            [
                                (
                                    r.get("expected_start_time"),
                                    (r.get("state") or {}).get("type"),
                                    (r.get("state") or {}).get("name"),
                                    r.get("auto_scheduled"),
                                )
                                for r in (earliest if isinstance(earliest, list) else [])
                            ],
                        )
                    except (OSError, ValueError, urllib.error.HTTPError) as exc:
                        print(f"stack: could not fetch earliest runs: {exc}")
                subprocess.run(
                    [*compose, "logs", "--no-color", "--tail", "80", "reminders", "prefect"],
                    check=False,
                )
            raise SystemExit(
                f"stack: scheduled job {SCHEDULED_DEPLOYMENT} did not complete within "
                f"{timeout_seconds:g}s: {last_summary}"
            )
        time.sleep(0.5)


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
                "app",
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
        parsed = HealthResponse.model_validate(body)
        assert all(isinstance(v, CheckDetail) for v in parsed.checks.values()), body
        assert {n: v.ok for n, v in parsed.checks.items()} == GATING, body
        assert parsed.checks["postgres"].critical is True, body
        assert parsed.critical_failures() == (), body
        assert body["infra_service_id"] == service, body  # type: ignore[index]
    print(f"stack: /health and /api/health healthy; service key {service}")

    _sign_in()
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
    journey = [*compose, "exec", "-T", "app", "python", "/app/journey.py"]
    subprocess.run([*journey, "http://127.0.0.1:8000", "--read-only"], check=True, timeout=60)
    print("stack: journey.py --read-only in the image ok")

    worker = subprocess.run(
        [
            *compose,
            "exec",
            "-T",
            "-e",
            "OTEL_SERVICE_NAME=platform-todo-worker",
            "app",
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
    resident_driver = (
        "import signal, subprocess, sys\n"
        "p = subprocess.Popen(\n"
        "    [sys.executable, '-u', '/app/worker.py', '--interval', '1'],\n"
        "    stdout=subprocess.PIPE,\n"
        "    text=True,\n"
        ")\n"
        "assert p.stdout is not None\n"
        "saw_tick = False\n"
        "for line in p.stdout:\n"
        "    sys.stdout.write(line)\n"
        "    sys.stdout.flush()\n"
        "    if '\"health_url\"' in line:\n"
        "        saw_tick = True\n"
        "        p.send_signal(signal.SIGTERM)\n"
        "        break\n"
        "sys.stdout.write(p.stdout.read())\n"
        "rc = p.wait(timeout=15)\n"
        "sys.exit(rc if saw_tick else (rc or 1))\n"
    )
    resident = subprocess.run(
        [
            *compose,
            "exec",
            "-T",
            "-e",
            "OTEL_SERVICE_NAME=platform-todo-worker",
            "app",
            "python",
            "-c",
            resident_driver,
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    resident_records = [json.loads(line) for line in resident.stdout.splitlines() if line.strip()]
    assert any(r.get("ok") is True for r in resident_records), resident.stdout
    print("stack: resident worker SIGTERM ok")

    # The migrations make what METADATA declares, and the database is at head: class A.
    subprocess.run(
        [*compose, "exec", "-T", "app", "alembic", "-c", "/app/alembic.ini", "check"],
        check=True,
        timeout=60,
    )
    schema = subprocess.run(
        [
            *compose,
            "exec",
            "-T",
            "app",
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

    with test_database() as isolated_url:
        import psycopg

        with psycopg.connect(isolated_url, autocommit=True) as conn:
            assert conn.execute("SELECT 1").fetchone() == (1,)
    print("stack: testkit.test_database create/teardown ok")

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


def _check_passes(argv: list[str], env: dict[str, str] | None = None) -> None:
    """`check.py` passes and leaves nothing unchecked: this stack has a place to read each part."""
    done = subprocess.run(argv, capture_output=True, text=True, check=False, timeout=240, env=env)
    print(done.stdout, end="")
    unchecked = [
        line for line in done.stdout.splitlines() if line.startswith(("NOT CHECKED", "CANNOT TELL"))
    ]
    assert done.returncode == 0 and not unchecked, (done.returncode, unchecked, done.stderr)


def check_journey(compose: list[str]) -> None:
    """The whole journey from the host, then what it left in the stand-ins (`check.py`). The
    reminder runs in the `reminders` service."""
    registered = [*compose, "exec", "-T", "reminders", "python", "/app/reminders.py"]
    _wait(
        "the reminder deployment is not registered",
        lambda: subprocess.run([*registered, "--registered"], check=False).returncode == 0,
        30,
        1.0,
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("CHECK_")}
    env |= {"TESTKIT_OPENPANEL_URL": OPENPANEL, "TESTKIT_MAIL_URL": MAIL}
    env["TESTKIT_OTLP_SIGNALS_URL"] = OTLP_SIGNALS
    _check_passes([sys.executable, "canary/todo/check.py", APP, "--summary"], env)
    print("stack: journey ok, and each thing that it left is in the stand-ins")


def _complete(base_url: str, prompt: str) -> tuple[int, bytes]:
    body = {"model": "glm-4.5-air", "max_tokens": 512}
    body["messages"] = [{"role": "user", "content": prompt}]
    request = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {LLM_KEY}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def check_llm_standin() -> None:
    """The model stand-in that the tests of an App script: a rule answers, else it is a miss."""
    with LlmStandIn(api_key=LLM_KEY) as stand_in:
        stand_in.says("scripted probe", "scripted answer")
        status, answer = _complete(stand_in.base_url, "the scripted probe")
        assert (status, b"scripted answer" in answer) == (200, True), (status, answer)
        assert _complete(stand_in.base_url, "another probe")[0] == 400
        assert stand_in.missed == 1
    print("llm stand-in: scripted reply and miss hold")


def check_model_calls() -> None:
    """Each call that the model stand-in of the stack received from the App."""
    model = _json_get(f"{LLM}/received")
    asked = [request["body"] for request in model["accepted"]]
    assert not model["refused"] and {bool(b.get("stream")) for b in asked} == {False, True}, model
    # The decoding of the App reaches the provider: `TODO_SUMMARY_DECODING.max_tokens`.
    assert all(b.get("max_tokens") == 512 for b in asked), asked
    print(f"stack: {len(asked)} model calls ok")


@contextmanager
def _replay_server(recordings: str, *upstream: str) -> Iterator[str]:
    """The command of `docs/llm.md` on the host, where the App can call it; yields its address."""
    command = [sys.executable, "-m", "infra2_sdk.llm", "replay", "--recordings", recordings]
    command += [*upstream, "--host", "0.0.0.0", "--port", str(REPLAY_PORT)]
    env = os.environ | {"LLM_API_KEY": LLM_KEY}
    with subprocess.Popen(command, env=env, stdout=subprocess.PIPE, text=True) as server:
        try:
            assert server.stdout is not None
            banner = server.stdout.readline()
            assert banner.startswith("llm "), f"the replay command did not start: {banner!r}"
            yield f"http://127.0.0.1:{REPLAY_PORT}"
        finally:
            server.terminate()


def _weekly_report(project: str, day: date, *, stream: bool, limit: int = 50) -> tuple[int, str]:
    """One report through the App: the HTTP status, and what the model said (`""` with none)."""
    request = {"project": project, "as_of": day.isoformat(), "limit": limit, "stream": stream}
    code, body = _call("POST", "/api/todos/summary", request)
    if code != 200:
        assert "summary" not in body and "event:" not in str(body), body
        return code, ""
    if not stream:
        assert body["status"] == "pass", body  # type: ignore[index]
        return code, json.dumps(body["summary"], sort_keys=True)  # type: ignore[index]
    frames = [frame.split("\n") for frame in str(body).split("\n\n") if frame]
    assert frames[-1][0] == "event: done", body
    deltas = [data for event, data in frames if event == "event: delta"]
    return code, "".join(json.loads(data.removeprefix("data: "))["text"] for data in deltas)


def check_llm_replay(compose: list[str]) -> None:
    """The weekly report through the App: recorded once with the model stand-in as the provider,
    then replayed with the provider stopped, over the same list as made on another day."""
    today = datetime.now(UTC).date()
    earlier = today - timedelta(days=40)
    for project, day in (("replay-recorded", today), ("replay-later", earlier)):
        for task in demo_tasks(day):
            code, made = _call("POST", "/api/todos", task | {"project": project})
            assert code == 201, (code, made)
    # From here the App asks the replay server, not the stand-in. The restart also empties its
    # rate limit: the five reports below are all that one account gets in a minute.
    address = f"http://host.docker.internal:{REPLAY_PORT}/v1"
    subprocess.run(
        [*compose, "up", "--detach", "--no-build", "--no-deps", "--wait", "app"],
        env=os.environ | {"CANARY_LLM_BASE_URL": address},
        check=True,
        timeout=180,
    )
    with tempfile.TemporaryDirectory() as recordings:
        with _replay_server(recordings, "--upstream", f"{LLM}/v1") as server:
            recorded = [
                _weekly_report("replay-recorded", today, stream=stream) for stream in (False, True)
            ]
            assert all(code == 200 and said for code, said in recorded), recorded
            assert _json_get(f"{server}/stats") == {
                "served": 0,
                "recorded": 2,
                "missed": 0,
                "unused": [],
            }
        stored = [file.read_text("utf-8").lower() for file in Path(recordings).iterdir()]
        assert len(stored) == 2, stored
        for secret in (LLM_KEY, "authorization", "bearer"):
            assert not any(secret in text for text in stored), secret
        subprocess.run([*compose, "stop", "llm"], check=True, timeout=60)  # no provider
        with _replay_server(recordings) as server:
            replayed = [
                _weekly_report("replay-later", earlier, stream=stream) for stream in (False, True)
            ]
            assert replayed == recorded, (replayed, recorded)
            # Fewer tasks in the report is another prompt: no recording, so an error.
            assert _weekly_report("replay-later", earlier, stream=False, limit=1) == (502, "")
            assert _json_get(f"{server}/stats") == {
                "served": 2,
                "recorded": 0,
                "missed": 1,
                "unused": [],
            }
    print("stack: llm replay ok; recorded through the App, replayed with no model, a miss refused")


def check_smoke() -> None:
    """The App serves the release of the stack, as `delivery poll` reads it after a deploy."""
    subprocess.run(
        [
            sys.executable,
            "-m",
            "infra2_sdk.delivery",
            "poll",
            "--url",
            f"{APP}/api/health",
            "--expected-version",
            STACK_RELEASE,
            "--timeout-seconds",
            "50",
        ],
        check=True,
        timeout=60,
    )
    print(f"stack: smoke ok ({STACK_RELEASE})")


def check_gate() -> None:
    """The row `preview_gate` of the hooks manifest against the stack: its command line from the
    repository root, with `APP_URL`, as infra2 runs it for a preview."""
    rows = json.loads(Path(MANIFEST).read_text("utf-8"))["checks"]
    gate = next(row for row in rows if row["id"] == "preview_gate")
    env = os.environ | {"APP_URL": APP}
    subprocess.run(gate["argv"], env=env, check=True, timeout=gate["timeout_seconds"])
    print("stack: preview_gate ok")


def check_image_alone(runtime: str) -> None:
    """A platform that has only the image of the App. It brings PostgreSQL, Redis, S3 and Prefect,
    asks the image for the other stand-ins (`testkit fragment`) and for their variables
    (`testkit fragment-env`), writes the variables of the App to one file, and checks it."""
    image = IMAGES[0]
    stand_ins = ["otlp", "openpanel", "llm", "mail", "oauth"]

    def printed(*command: str) -> str:
        argv = [runtime, "run", "--rm", image, "python", "-m", "infra2_sdk.testkit", *command]
        done = subprocess.run(argv, capture_output=True, text=True, check=True, timeout=60)
        return done.stdout

    fragment = printed("fragment", "--network", ALONE, *stand_ins)
    of_standins = printed("fragment-env", *stand_ins)
    shown = [runtime, "image", "inspect", "--format", "{{json .Config.Cmd}}", image]
    command = json.loads(subprocess.run(shown, capture_output=True, check=True).stdout)

    # The platform's own variables: who the App is, its stores, its job server and its URL.
    platform_env = {
        "ENVIRONMENT": "staging",
        "INFRA_SERVICE_ID": os.environ["INFRA_SERVICE_ID"],
        "SERVICE_VERSION": "image-alone",
        "OTEL_SERVICE_NAME": "platform-todo",
        "OTEL_METRIC_EXPORT_INTERVAL": "1000",
        "DATABASE_URL": "postgresql://testkit:testkit-postgres@postgres:5432/testkit",
        "REDIS_URL": "redis://:testkit-redis@redis:6379/0",
        "S3_ENDPOINT": "http://s3:9000",
        "S3_BUCKET": "canary-todo",
        "S3_ACCESS_KEY": "testkit-s3",
        "S3_SECRET_KEY": "testkit-s3-secret",
        "PREFECT_API_URL": "http://prefect:4200/api",
        "PREFECT_RUNNER_POLL_FREQUENCY": "2",
        "REMINDER_SWEEP_CRON": "* * * * * */5",
        "APP_PUBLIC_URL": "http://app:8000",
        "AUTH_TOKEN_SECRET": secrets.token_urlsafe(32),
    }
    written = of_standins + "".join(f"export {k}='{v}'\n" for k, v in platform_env.items())

    # The platform's services, with no port of the host.
    testkit = yaml.safe_load(Path("src/infra2_sdk/data/testkit.yaml").read_text("utf-8"))
    template = yaml.safe_load(Path("src/infra2_sdk/data/testkit_app.yaml").read_text("utf-8"))
    services = {}
    for name in ("postgres", "redis", "s3", "prefect"):
        service = testkit["services"][name]
        services[name] = {k: v for k, v in service.items() if k not in ("ports", "profiles")}
        services[name]["networks"] = ["standins"]

    def process(run: list[str], **more: object) -> dict:
        """A process of the App, which reads its variables from the file of the platform."""
        sourced = ["sh", "-c", '. /run/app.env && exec "$$@"', "sh"]
        words = [word.replace("$", "$$") for word in run]
        return {"image": image, "command": sourced + words, "networks": ["standins"], **more}

    healthy = {"condition": "service_healthy"}
    bucket = "from infra2_sdk.storage import S3; S3.from_env().ensure_bucket()"
    with tempfile.TemporaryDirectory() as directory:
        app_env = Path(directory, "app.env")
        app_env.write_text(written, encoding="utf-8")
        app_env.chmod(0o644)  # the user of the image reads it
        mounted = [f"{app_env}:/run/app.env:ro"]
        services["bucket"] = process(
            ["python", "-c", bucket], volumes=mounted, depends_on={"s3": healthy}, restart="no"
        )
        services["app"] = process(
            command,
            volumes=mounted,
            healthcheck=template["services"]["app"]["healthcheck"],
            depends_on={
                "bucket": {"condition": "service_completed_successfully"},
                "postgres": healthy,
                "redis": healthy,
                "prefect": healthy,
                "otlp-signals": healthy,
                "openpanel": healthy,
                "llm": healthy,
                "mail": healthy,
                "oauth": healthy,
            },
        )
        registered = ["CMD", "sh", "-c", ". /run/app.env && python /app/reminders.py --registered"]
        services["reminders"] = process(
            ["python", "/app/reminders.py"],
            volumes=mounted,
            healthcheck={"test": registered, "interval": "5s", "timeout": "30s", "retries": 30},
            depends_on={"app": healthy, "prefect": healthy},
        )
        platform = {
            "services": services,
            "volumes": {"postgres-data": {}, "redis-data": {}, "s3-data": {}},
            "networks": {"standins": {"name": ALONE, "external": True}},
        }
        files = [Path(directory, "standins.yaml"), Path(directory, "platform.yaml")]
        files[0].write_text(fragment, encoding="utf-8")
        files[1].write_text(yaml.safe_dump(platform), encoding="utf-8")
        compose = [runtime, "compose", "-p", ALONE, "-f", str(files[0]), "-f", str(files[1])]
        # Nothing of this shell reaches the stack. The image of the stand-ins is the one that CI
        # built from this tree, as for the other stack.
        kept = ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONFIG", "XDG_RUNTIME_DIR")
        env = {k: os.environ[k] for k in kept if k in os.environ} | {"TESTKIT_IMAGE": IMAGES[1]}
        down = [*compose, "down", "--volumes"]
        subprocess.run(down, env=env, capture_output=True, check=False, timeout=300)
        subprocess.run([runtime, "network", "rm", ALONE], capture_output=True, check=False)
        subprocess.run([runtime, "network", "create", ALONE], capture_output=True, check=True)
        try:
            up = subprocess.run(
                [*compose, "up", "--detach", "--no-build", "--wait", "--wait-timeout", "240"],
                env=env,
                check=False,
                timeout=360,
            )
            if up.returncode != 0:
                logs = [*compose, "logs", "--no-color", "--tail", "40"]
                subprocess.run(logs, env=env, check=False)
                up.check_returncode()
            checked = ". /run/app.env && python /app/check.py http://app:8000 --summary"
            _check_passes([*compose, "exec", "-T", "app", "sh", "-c", checked], env)
            # What a run against production leaves: the same program, read-only.
            read_only = checked.replace("--summary", "--read-only")
            done = subprocess.run(
                [*compose, "exec", "-T", "app", "sh", "-c", read_only],
                env=env,
                capture_output=True,
                text=True,
                check=False,
                timeout=240,
            )
            print(done.stdout, end="")
            assert done.returncode == 0, (done.returncode, done.stderr)
        finally:
            subprocess.run(down, env=env, capture_output=True, check=False, timeout=300)
            subprocess.run([runtime, "network", "rm", ALONE], capture_output=True, check=False)
    print("stack: the image alone ok: its stand-ins and the four services of a platform")


def main() -> int:
    # The stack plays the platform: compose gives the key to the App container, and `check_gate`
    # gives it to the gate.
    os.environ["INFRA_SERVICE_ID"] = json.loads(Path(MANIFEST).read_text("utf-8"))["service"]
    runtime, compose = _runtime()
    # A run that the pipeline killed at its timeout (SIGKILL) left its stack: remove it first,
    # so the ports are free. The `finally` below covers each run that ends in Python.
    subprocess.run([*compose, "down", "--volumes"], capture_output=True, check=False, timeout=300)
    try:
        built = subprocess.run(
            [runtime, "image", "inspect", *IMAGES], capture_output=True, check=False
        )
        if os.environ.get("SKIP_COMPOSE_BUILD") == "1" and built.returncode == 0:
            up = subprocess.run([*compose, "up", "--no-build", "-d"], check=False, timeout=300)
        else:
            # The images install the wheel in dist/: build it from this tree first.
            shutil.rmtree("dist", ignore_errors=True)
            subprocess.run(["uv", "build", "--wheel", "--out-dir", "dist"], check=True, timeout=300)
            up = subprocess.run([*compose, "up", "--build", "-d"], check=False, timeout=900)
        # One line for each component of the SDK's check; a broken one stops the App.
        log_services = ["check"] if up.returncode == 0 else ["check", "prefect"]
        subprocess.run([*compose, "logs", "--no-log-prefix", *log_services], check=False)
        up.check_returncode()
        check_app(compose)
        check_journey(compose)
        check_scheduled_job(compose)
        subprocess.run([*compose, "stop", "reminders"], check=True, timeout=60)
        try:
            completed_at_stop = _completed_scheduled_run_ids()
            try:
                check_scheduled_job(
                    compose,
                    timeout_seconds=8.0,
                    seen_completed_ids=completed_at_stop,
                    dump_logs_on_failure=False,
                )
            except SystemExit:
                print(
                    "stack: scheduled job negative control ok (stopped reminders completed no run)"
                )
            else:
                raise SystemExit("stack: scheduled job completed while reminders was stopped")
        finally:
            subprocess.run([*compose, "start", "reminders"], check=True, timeout=60)
        check_scheduled_job(compose, seen_completed_ids=completed_at_stop)
        check_llm_standin()
        check_smoke()
        check_gate()
        check_model_calls()
        check_llm_replay(compose)  # last: it points the App away from the stand-in and stops it
    finally:
        subprocess.run(
            [*compose, "down", "--volumes"], capture_output=True, check=False, timeout=300
        )
    check_image_alone(runtime)
    print("stack: passed")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(line_buffering=True)  # progress lines survive a kill
    if not Path(MANIFEST).is_file():
        raise SystemExit("stack: run from the repository root")
    sys.exit(main())

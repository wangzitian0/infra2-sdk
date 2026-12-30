"""The stand-ins, read as their clients read them: over HTTP and on the command line."""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import BaseModel
from pydantic_ai import models

from infra2_sdk.analytics import track_event
from infra2_sdk.llm import LlmSettings, create_llm_agent

CLI = [sys.executable, "-m", "infra2_sdk.testkit"]


@contextmanager
def receiver(kind: str, *args: str, **env: str) -> Iterator[str]:
    """One receiver in its own process, as the compose file runs it; yields its base URL."""
    with subprocess.Popen(
        [*CLI, "serve", kind, "--port", "0", *args],
        stdout=subprocess.PIPE,
        text=True,
        env=os.environ | env,
    ) as process:
        try:
            port = re.search(r"port (\d+)", process.stdout.readline()).group(1)
            yield f"http://127.0.0.1:{port}"
        finally:
            process.kill()


def post(url: str, body: bytes, headers: dict[str, str]) -> int:
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


def get(url: str) -> object:
    with urllib.request.urlopen(url, timeout=10) as response:
        return json.loads(response.read())


def test_openpanel_takes_the_event_of_the_sdk_and_refuses_a_broken_one() -> None:
    event = json.dumps({"type": "track", "payload": {"name": "made"}}).encode()
    client = {"openpanel-client-id": "c1"}
    with receiver("openpanel", TESTKIT_OPENPANEL_CLIENT_ID="c1") as url:
        assert track_event("made", client_id="c1", api_url=url, background=False) is True
        assert post(f"{url}/track", event, {}) == 401
        assert post(f"{url}/track", event, {"openpanel-client-id": "c2"}) == 401
        assert post(f"{url}/events", event, client) == 404
        assert post(f"{url}/track", b"name=made", client) == 400
        assert post(f"{url}/track", b'{"type": "track", "payload": {}}', client) == 400
        seen = get(f"{url}/received")
        assert [e["body"]["payload"]["name"] for e in seen["accepted"]] == ["made"]
        paths = [e["path"] for e in seen["refused"]]
        assert paths == ["/track", "/track", "/events", "/track", "/track"]
        assert get(f"{url}/healthcheck") == {"ok": True}

        local = {"Origin": "http://localhost:3000"}
        opt_req = urllib.request.Request(f"{url}/track", method="OPTIONS", headers=local)
        with urllib.request.urlopen(opt_req, timeout=10) as resp:
            assert resp.status == 204
            assert resp.headers.get("Access-Control-Allow-Origin") == "http://localhost:3000"
        evil_req = urllib.request.Request(
            f"{url}/track", method="OPTIONS", headers={"Origin": "https://evil.example"}
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(evil_req, timeout=10)
        assert exc.value.code == 404
        assert exc.value.headers.get("Access-Control-Allow-Origin") is None

    with receiver("otlp") as otlp_url:
        req = urllib.request.Request(
            f"{otlp_url}/signals", headers={"Origin": "http://localhost:3000"}
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            assert resp.status == 200
            assert resp.headers.get("Access-Control-Allow-Origin") is None


class Summary(BaseModel):
    headline: str


async def test_the_model_answers_a_real_client_with_the_given_text(monkeypatch) -> None:
    # Another test module turns real requests off for the whole run.
    monkeypatch.setattr(models, "ALLOW_MODEL_REQUESTS", True)
    answer = '{"headline": "from the stand-in"}'
    with receiver("llm", TESTKIT_LLM_ANSWER=answer, TESTKIT_LLM_API_KEY="k") as url:
        settings = LlmSettings(provider="zai", api_key="k", small_model="m", base_url=f"{url}/v1")

        def agent(**kwargs: object):
            return create_llm_agent("testkit.check", role="small", settings=settings, **kwargs)

        assert (await agent(output_type=Summary).run("hi")).output.headline == "from the stand-in"
        async with agent().run_stream("hi") as run:
            assert await run.get_output() == answer
        asked = get(f"{url}/received")["accepted"]
        assert [bool(a["body"].get("stream")) for a in asked] == [False, True]


# The key that the receiver takes when its environment names none.
KEY = {"Authorization": "Bearer testkit-llm-key"}


@pytest.mark.parametrize(
    ("headers", "body", "status"),
    [
        ({}, {"model": "m", "messages": [{"role": "user"}]}, 401),
        ({"Authorization": "Bearer other"}, {"model": "m", "messages": [{"role": "user"}]}, 401),
        (KEY, {"messages": [{"role": "user"}]}, 400),
        (KEY, {"model": "m", "messages": []}, 400),
        (KEY, {"model": "m", "messages": [{}]}, 400),
        (KEY, [], 400),
    ],
)
def test_the_model_refuses_what_a_provider_refuses(
    headers: dict[str, str], body: object, status: int
) -> None:
    with receiver("llm") as url:
        assert post(f"{url}/v1/chat/completions", json.dumps(body).encode(), headers) == status


def test_the_collector_file_reads_as_service_and_signal(tmp_path: Path) -> None:
    def batch(key: str, service: str) -> str:
        attributes = [{"key": "service.name", "value": {"stringValue": service}}]
        return json.dumps({key: [{"resource": {"attributes": attributes}}]})

    file = tmp_path / "signals.jsonl"
    with receiver("otlp", "--signals-file", str(file)) as url:
        assert get(f"{url}/signals") == {}
        lines = [batch("resourceSpans", "web"), batch("resourceLogs", "web")]
        lines += [batch("resourceMetrics", "worker"), '{"resourceSpans": [']
        file.write_text("\n".join(lines), encoding="utf-8")
        assert get(f"{url}/signals") == {"web": ["logs", "traces"], "worker": ["metrics"]}
        # What the check of the App template sent is not among the signals of the App.
        with file.open("a", encoding="utf-8") as more:
            more.write("\n" + batch("resourceSpans", "testkit-check-1a2b"))
        assert set(get(f"{url}/signals")) == {"web", "worker"}
        assert get(f"{url}/checks") == {"testkit-check-1a2b": ["traces"]}
        assert post(f"{url}/v1/traces", b"{}", {}) == 404


def test_the_check_names_what_is_broken_and_an_app_test_does_not_see_its_requests() -> None:
    """The check of the App template against real receivers, with the other stand-ins absent."""
    nowhere = "127.0.0.1:1"
    with receiver("llm") as llm, receiver("openpanel") as openpanel:
        env = os.environ | {
            "DATABASE_URL": f"postgresql://u:p@{nowhere}/d",
            "REDIS_URL": f"redis://{nowhere}/0",
            "S3_ENDPOINT": f"http://{nowhere}",
            "S3_BUCKET": "testkit",
            "S3_ACCESS_KEY": "k",
            "S3_SECRET_KEY": "s",
            "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://{nowhere}",
            "TESTKIT_OTLP_SIGNALS_URL": f"http://{nowhere}",
            "OPENPANEL_API_URL": openpanel,
            "OPENPANEL_CLIENT_ID": "testkit-client",
            "LLM_PROVIDER": "openai-compatible",
            "LLM_BASE_URL": f"{llm}/v1",
            "LLM_API_KEY": "testkit-llm-key",
            "PREFECT_API_URL": f"http://{nowhere}/api",
            "NO_PROXY": "*",
        }
        run = subprocess.run(
            [sys.executable, "-m", "infra2_sdk._testkit_check"],
            capture_output=True,
            text=True,
            env=env,
            timeout=120,
        )
        lines = [line.split()[:2] for line in run.stdout.splitlines()]
        assert run.returncode == 1, run.stderr
        assert lines[:8] == [
            ["FAIL", "postgres"],
            ["FAIL", "redis"],
            ["FAIL", "s3"],
            ["FAIL", "otlp"],
            ["ok", "openpanel"],
            ["ok", "llm"],
            ["FAIL", "prefect"],
            ["FAIL", "mail"],
        ], run.stdout
        assert "testkit check FAILED: postgres, redis, s3, otlp, prefect, mail" in run.stdout
        for url in (llm, openpanel):
            assert get(f"{url}/received") == {"accepted": [], "refused": []}
            assert len(get(f"{url}/checks")) == 1


def test_no_stand_in_mounts_a_path_of_the_host() -> None:
    """The daemon may not see the files of the client: each volume is a named one of the file."""
    path = subprocess.check_output([*CLI, "compose-file"], text=True).strip()
    compose = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    # A named volume with `driver_opts` can be a folder of the host, and so can a file of
    # `configs` or `secrets`.
    assert not any(compose["volumes"].values()), compose["volumes"]
    assert not {"configs", "secrets"} & compose.keys()
    for name, service in compose["services"].items():
        for volume in service.get("volumes", []):
            assert str(volume).split(":")[0] in compose["volumes"], (name, volume)


def test_the_commands_run_compose_on_the_file_of_the_package(tmp_path: Path) -> None:
    docker = tmp_path / "docker"
    docker.write_text('#!/bin/sh\necho "$@"\n', encoding="utf-8")
    docker.chmod(0o755)
    env = os.environ | {"PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}

    def run(*args: str, cwd: Path = tmp_path) -> str:
        return subprocess.run(
            [*CLI, *args], capture_output=True, text=True, check=True, env=env, cwd=cwd
        ).stdout.strip()

    compose_file = run("compose-file")
    assert Path(compose_file).is_file()
    up = run("up", "otlp", "s3")
    project = up.split()[2]
    assert re.fullmatch(r"infra2-testkit-[a-z0-9_-]+-[0-9a-f]{8}", project), project
    prefix = f"compose --project-name {project} --file {compose_file}"
    assert up == f"{prefix} up --detach --wait --force-recreate otlp otlp-signals s3"
    assert (
        run("down")
        == f"{prefix} --profile openpanel --profile llm --profile prefect --profile mail"
        " down --volumes"
    )
    # Another directory is another project, also under the same name.
    other = tmp_path / "other" / tmp_path.name
    other.mkdir(parents=True)
    assert run("down", cwd=other).split()[2] not in (project, "infra2-testkit")
    refused = subprocess.run([*CLI, "up", "mysql"], capture_output=True, text=True, check=False)
    assert refused.returncode == 2 and "mysql" in refused.stderr

    # With only `podman` on PATH, the CLI calls `podman compose` (#518).
    podman_dir = tmp_path / "podman-only"
    podman_dir.mkdir()
    podman = podman_dir / "podman"
    podman.write_text('#!/bin/sh\necho "podman:$@"\n', encoding="utf-8")
    podman.chmod(0o755)
    podman_env = os.environ | {"PATH": str(podman_dir)}
    podman_up = subprocess.run(
        [*CLI, "up", "s3"],
        capture_output=True,
        text=True,
        check=True,
        env=podman_env,
        cwd=tmp_path,
    ).stdout.strip()
    assert podman_up == f"podman:{prefix} up --detach --wait --force-recreate s3"


def test_app_template_healthcheck_requires_healthy_status_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP 200 with ``status: degraded`` must fail the template healthcheck (#528)."""
    import uvicorn
    from fastapi import FastAPI

    from infra2_sdk.service import init_service

    monkeypatch.setenv("ENVIRONMENT", "local_dev")
    for key in list(os.environ):
        if key.startswith("OTEL_"):
            monkeypatch.delenv(key, raising=False)

    class _ComposeLoader(yaml.SafeLoader):
        pass

    _ComposeLoader.add_constructor("!reset", lambda loader, node: loader.construct_sequence(node))

    root = Path(__file__).resolve().parents[1]
    base_compose = yaml.safe_load(
        (root / "src/infra2_sdk/data/testkit.yaml").read_text(encoding="utf-8")
    )
    template = yaml.load(
        (root / "src/infra2_sdk/data/testkit_app.yaml").read_text(encoding="utf-8"),
        Loader=_ComposeLoader,
    )
    # Keep `python -c` healthchecks free of spaces (Podman 4.9 splits them) and qualify Docker Hub
    # images with `docker.io/` (#518, #544).
    for svc_name, svc in base_compose["services"].items():
        image = svc["image"]
        if ":-" in image and image.endswith("}"):
            image = image.split(":-", 1)[1][:-1]
        assert image.startswith(("docker.io/", "ghcr.io/")), (svc_name, svc["image"])
    for data in (base_compose, template):
        for svc_name, svc in data["services"].items():
            test_cmd = (svc.get("healthcheck") or {}).get("test") or []
            if len(test_cmd) >= 4 and test_cmd[:3] == ["CMD", "python", "-c"]:
                assert not any(ch.isspace() for ch in test_cmd[3]), (svc_name, test_cmd[3])
    raw_cmd = template["services"]["app"]["healthcheck"]["test"]
    assert raw_cmd[0] == "CMD"

    ok = [False]
    app = FastAPI()
    init_service(
        app,
        "healthcheck-test",
        checks={"postgres": lambda: (ok[0], "ok" if ok[0] else "down")},
        cache_seconds=0.0,
        log_level=None,
    )
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    config = uvicorn.Config(app, log_level="critical")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 5.0
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        assert server.started
        cmd = [
            sys.executable if i == 1 and part == "python" else part.replace("8000", str(port))
            for i, part in enumerate(raw_cmd)
        ][1:]
        degraded = subprocess.run(cmd, capture_output=True, text=True, timeout=10, check=False)
        assert degraded.returncode != 0, degraded.stdout + degraded.stderr
        ok[0] = True
        healthy = subprocess.run(cmd, capture_output=True, text=True, timeout=10, check=False)
        assert healthy.returncode == 0, healthy.stdout + healthy.stderr
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        sock.close()


def test_the_check_skips_absent_optional_standins_and_fails_broken_ones() -> None:
    """Optional stand-ins are skipped when not requested by profile, running DNS, or explicit
    URL; a profile-requested stand-in that stops fails, and turning the profile off skips it
    again (#498, #543, #548)."""
    nowhere = "127.0.0.1:1"
    base_env = os.environ | {
        "DATABASE_URL": f"postgresql://u:p@{nowhere}/d",
        "REDIS_URL": f"redis://{nowhere}/0",
        "S3_ENDPOINT": f"http://{nowhere}",
        "S3_BUCKET": "testkit",
        "S3_ACCESS_KEY": "k",
        "S3_SECRET_KEY": "s",
        "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://{nowhere}",
        "TESTKIT_OTLP_SIGNALS_URL": f"http://{nowhere}",
        "OPENPANEL_API_URL": "http://openpanel:4400",
        "OPENPANEL_CLIENT_ID": "testkit-client",
        "LLM_PROVIDER": "openai-compatible",
        "LLM_BASE_URL": "http://llm:8081/v1",
        "LLM_API_KEY": "testkit-llm-key",
        "PREFECT_API_URL": f"http://{nowhere}/api",
        "TESTKIT_MAIL_URL": "http://mail:8025",
        "TESTKIT_APP_TEMPLATE": "1",
        "COMPOSE_PROFILES": "",
        "NO_PROXY": "*",
    }

    def run_check(**overrides: str) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
        proc = subprocess.run(
            [sys.executable, "-m", "infra2_sdk._testkit_check"],
            capture_output=True,
            text=True,
            env=base_env | overrides,
            timeout=120,
            check=False,
        )
        return proc, [line.split()[:2] for line in proc.stdout.splitlines()]

    # 1. Explicit URL fails; unrequested optional stand-ins skip.
    run, lines = run_check()
    assert run.returncode == 1, run.stderr
    assert lines[:8] == [
        ["FAIL", "postgres"],
        ["FAIL", "redis"],
        ["FAIL", "s3"],
        ["FAIL", "otlp"],
        ["skip", "openpanel:"],
        ["skip", "llm:"],
        ["FAIL", "prefect"],
        ["skip", "mail:"],
    ], run.stdout
    assert "testkit check FAILED: postgres, redis, s3, otlp, prefect" in run.stdout

    # 2. A stand-in requested by COMPOSE_PROFILES fails even when stopped / unresolved (#543).
    run, lines = run_check(PREFECT_API_URL="http://prefect:4200/api", COMPOSE_PROFILES="prefect")
    assert run.returncode == 1, run.stderr
    assert lines[4:8] == [
        ["skip", "openpanel:"],
        ["skip", "llm:"],
        ["FAIL", "prefect"],
        ["skip", "mail:"],
    ], run.stdout
    assert "testkit check FAILED: postgres, redis, s3, otlp, prefect" in run.stdout

    # 3. Turning the profile off again skips prefect with no marker volume to remove (#548).
    run, lines = run_check(PREFECT_API_URL="http://prefect:4200/api", COMPOSE_PROFILES="")
    assert run.returncode == 1, run.stderr
    assert lines[4:8] == [
        ["skip", "openpanel:"],
        ["skip", "llm:"],
        ["skip", "prefect:"],
        ["skip", "mail:"],
    ], run.stdout
    assert "testkit check FAILED: postgres, redis, s3, otlp" in run.stdout

    # 3b. Requesting mail via COMPOSE_PROFILES fails when mail is stopped (#500).
    run, lines = run_check(PREFECT_API_URL="http://prefect:4200/api", COMPOSE_PROFILES="mail")
    assert run.returncode == 1, run.stderr
    assert lines[4:8] == [
        ["skip", "openpanel:"],
        ["skip", "llm:"],
        ["skip", "prefect:"],
        ["FAIL", "mail"],
    ], run.stdout
    assert "testkit check FAILED: postgres, redis, s3, otlp, mail" in run.stdout

    # 4. Without TESTKIT_APP_TEMPLATE, even an empty URL is not skipped.
    run, lines = run_check(TESTKIT_APP_TEMPLATE="", OPENPANEL_API_URL="")
    assert run.returncode == 1, run.stderr
    assert lines[4:8] == [
        ["FAIL", "openpanel"],
        ["FAIL", "llm"],
        ["FAIL", "prefect"],
        ["FAIL", "mail"],
    ], run.stdout


def test_only_llm_replay_serves_http_for_the_model() -> None:
    """Confirm testkit.py has no duplicate LLM server and delegates to _llm_replay."""
    import ast

    root = Path(__file__).resolve().parents[1]
    testkit_src = (root / "src" / "infra2_sdk" / "testkit.py").read_text(encoding="utf-8")
    tree = ast.parse(testkit_src)
    fn_names = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    assert "_llm" not in fn_names
    assert "_completion" not in fn_names
    assert "/chat/completions" not in testkit_src
    assert "_llm_replay" in testkit_src


def test_llm_replay_top_level_imports_are_stdlib_only() -> None:
    """testkit.py and _llm_replay.py must import cleanly without pydantic-ai or third-party deps."""
    import ast

    root = Path(__file__).resolve().parents[1]
    for rel in ("src/infra2_sdk/_llm_replay.py", "src/infra2_sdk/testkit.py"):
        tree = ast.parse((root / rel).read_text(encoding="utf-8"), filename=rel)
        for node in tree.body:
            if isinstance(node, ast.Import):
                names = [alias.name.split(".", 1)[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    raise AssertionError(f"{rel}:{node.lineno}: relative top-level import")
                names = [(node.module or "").split(".", 1)[0]]
            else:
                continue
            for name in names:
                assert name in sys.stdlib_module_names, f"{rel}:{node.lineno}: imports {name}"


def test_testkit_llm_recordings_mode_and_control_endpoints(tmp_path: Path) -> None:
    """serve llm supports recordings (error on miss) and HTTP /control/* endpoints."""
    import base64

    recorded_body = {"model": "m", "messages": [{"role": "user", "content": "hello"}]}
    # Seed a recording using the public LlmReplayServer via an inline upstream.
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class _Upstream(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def do_POST(self) -> None:  # noqa: N802
            self.rfile.read(int(self.headers["Content-Length"]))
            payload = json.dumps(
                {
                    "id": "rec-1",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "m",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "from-recording"},
                            "finish_reason": "stop",
                        }
                    ],
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    from infra2_sdk.llm import LlmReplayServer

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    try:
        with LlmReplayServer(
            tmp_path, upstream_url=f"http://127.0.0.1:{upstream.server_port}/v1"
        ) as rec:
            assert (
                post(f"{rec.base_url}/chat/completions", json.dumps(recorded_body).encode(), {})
                == 200
            )
    finally:
        upstream.shutdown()
        upstream.server_close()

    def _post_json(
        url: str, payload: object, headers: dict[str, str] | None = None
    ) -> tuple[int, Any]:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", **(headers or {})},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.load(resp)
        except urllib.error.HTTPError as err:
            return err.code, json.load(err)

    # Recordings mode: hit succeeds, miss returns HTTP 400 (never TESTKIT_LLM_ANSWER).
    with receiver(
        "llm",
        "--recordings",
        str(tmp_path),
        TESTKIT_LLM_ANSWER="must-not-appear",
        TESTKIT_LLM_API_KEY="k",
    ) as url:
        headers = {"Authorization": "Bearer k"}
        status, hit = _post_json(f"{url}/v1/chat/completions", recorded_body, headers)
        assert status == 200
        assert hit["choices"][0]["message"]["content"] == "from-recording"
        miss_body = {"model": "m", "messages": [{"role": "user", "content": "unrecorded"}]}
        status, miss = _post_json(f"{url}/v1/chat/completions", miss_body, headers)
        assert status == 400
        assert "must-not-appear" not in json.dumps(miss)

    # Scripted HTTP control endpoints on container stand-in (including hold/release & image part).
    image_url = f"data:image/png;base64,{base64.b64encode(b'imgbytes').decode()}"
    with receiver("llm", TESTKIT_LLM_ANSWER="default-ok", TESTKIT_LLM_API_KEY="k") as url:
        headers = {"Authorization": "Bearer k"}
        assert _post_json(f"{url}/control/says", {"match": "cat", "reply": "meow"})[0] == 200
        assert _post_json(f"{url}/control/hold", {"count": 1})[0] == 200

        holder: dict[str, Any] = {}

        def _ask() -> None:
            holder["result"] = _post_json(
                f"{url}/v1/chat/completions",
                {
                    "model": "m",
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": "describe cat"},
                                {"type": "image_url", "image_url": {"url": image_url}},
                            ],
                        }
                    ],
                },
                headers,
            )

        thread = threading.Thread(target=_ask, daemon=True)
        thread.start()
        deadline = time.monotonic() + 5
        while get(f"{url}/requests")["held"] == 0 and time.monotonic() < deadline:
            time.sleep(0.02)
        state = get(f"{url}/requests")
        assert state["held"] == 1
        assert state["requests"][0]["prompt"] == "describe cat"
        assert state["requests"][0]["pictures"][0]["url"] == image_url
        assert _post_json(f"{url}/control/release", {})[0] == 200
        thread.join(timeout=5)
        status, answer = holder["result"]
        assert status == 200
        assert answer["choices"][0]["message"]["content"] == "meow"

        assert _post_json(f"{url}/control/reset", {})[0] == 200
        assert get(f"{url}/requests")["requests"] == []
        status, fallback = _post_json(
            f"{url}/v1/chat/completions",
            {"model": "m", "messages": [{"role": "user", "content": "describe cat"}]},
            headers,
        )
        assert status == 200
        assert fallback["choices"][0]["message"]["content"] == "default-ok"


def test_up_llm_mounts_recordings_via_temp_override_and_cleans_up(tmp_path: Path) -> None:
    """`up llm` passes TESTKIT_LLM_RECORDINGS as a read-only bind mount via a temp override."""
    capture = tmp_path / "override.yaml"
    called = tmp_path / "called"
    docker = tmp_path / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        f'echo "$@" > "{called}"\n'
        "files=0\n"
        "prev=\n"
        'for arg in "$@"; do\n'
        '  if [ "$prev" = "--file" ]; then\n'
        "    files=$((files + 1))\n"
        '    if [ "$files" -eq 2 ]; then cp "$arg" '
        f'"{capture}"; fi\n'
        "  fi\n"
        '  prev="$arg"\n'
        "done\n"
        'echo "$@"\n',
        encoding="utf-8",
    )
    docker.chmod(0o755)
    base_env = {k: v for k, v in os.environ.items() if k != "TESTKIT_LLM_RECORDINGS"}
    env = base_env | {"PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}
    compose_file = subprocess.check_output([*CLI, "compose-file"], text=True, env=env).strip()
    compose_data = yaml.safe_load(Path(compose_file).read_text(encoding="utf-8"))
    assert compose_data["services"]["llm"]["environment"]["TESTKIT_LLM_RECORDINGS"] == (
        "${TESTKIT_LLM_RECORDINGS:-}"
    )

    # 1. Without TESTKIT_LLM_RECORDINGS: no override --file.
    no_rec = subprocess.run(
        [*CLI, "up", "llm"], capture_output=True, text=True, check=True, env=env, cwd=tmp_path
    ).stdout.strip()
    assert no_rec.count(" --file ") == 1
    assert f" --file {compose_file} " in no_rec
    assert not capture.exists()

    # 2. With existing dir (including space and quote): temp override mounts read-only & is deleted.
    rec_dir = tmp_path / 'rec "dir"'
    rec_dir.mkdir()
    with_rec = subprocess.run(
        [*CLI, "up", "llm"],
        capture_output=True,
        text=True,
        check=True,
        env=env | {"TESTKIT_LLM_RECORDINGS": str(rec_dir)},
        cwd=tmp_path,
    ).stdout.strip()
    tokens = with_rec.split()
    file_args = [tokens[i + 1] for i, tok in enumerate(tokens) if tok == "--file"]
    assert len(file_args) == 2
    assert file_args[0] == compose_file
    override_path = Path(file_args[1])
    assert not override_path.exists(), f"temp override leaked: {override_path}"
    override = yaml.safe_load(capture.read_text(encoding="utf-8"))
    llm_svc = override["services"]["llm"]
    assert llm_svc["environment"]["TESTKIT_LLM_RECORDINGS"] == "/recordings"
    assert llm_svc["volumes"] == [
        {
            "type": "bind",
            "source": str(rec_dir.resolve()),
            "target": "/recordings",
            "read_only": True,
        }
    ]

    # 3. With nonexistent dir (or non-dir file): exit 2 without invoking compose.
    called.unlink()
    missing = tmp_path / "does-not-exist"
    bad_dir = subprocess.run(
        [*CLI, "up", "llm"],
        capture_output=True,
        text=True,
        check=False,
        env=env | {"TESTKIT_LLM_RECORDINGS": str(missing)},
        cwd=tmp_path,
    )
    assert bad_dir.returncode == 2
    assert "TESTKIT_LLM_RECORDINGS" in bad_dir.stderr
    assert str(missing.resolve()) in bad_dir.stderr
    assert not called.exists()

    bad_file_path = tmp_path / "not-a-dir.json"
    bad_file_path.write_text("{}", encoding="utf-8")
    bad_file = subprocess.run(
        [*CLI, "up", "llm"],
        capture_output=True,
        text=True,
        check=False,
        env=env | {"TESTKIT_LLM_RECORDINGS": str(bad_file_path)},
        cwd=tmp_path,
    )
    assert bad_file.returncode == 2
    assert "TESTKIT_LLM_RECORDINGS" in bad_file.stderr
    assert not called.exists()

    # 4. serve llm also fails loudly when TESTKIT_LLM_RECORDINGS does not exist.
    bad_serve = subprocess.run(
        [*CLI, "serve", "llm", "--port", "0"],
        capture_output=True,
        text=True,
        check=False,
        env=env | {"TESTKIT_LLM_RECORDINGS": str(missing)},
    )
    assert bad_serve.returncode == 2
    assert "no recordings directory" in bad_serve.stderr


def test_testkit_copied_script_serves_llm_like_dockerfile(tmp_path: Path) -> None:
    """Running testkit.py copied outside the package tree (as in testkit.Dockerfile) works."""
    import shutil

    root = Path(__file__).resolve().parents[1]
    copied = tmp_path / "testkit.py"
    shutil.copy2(root / "src" / "infra2_sdk" / "testkit.py", copied)
    with subprocess.Popen(
        [sys.executable, str(copied), "serve", "llm", "--port", "0"],
        stdout=subprocess.PIPE,
        text=True,
        env=os.environ | {"TESTKIT_LLM_ANSWER": "from-script"},
    ) as process:
        try:
            port = re.search(r"port (\d+)", process.stdout.readline()).group(1)
            url = f"http://127.0.0.1:{port}"
            req = urllib.request.Request(
                f"{url}/v1/chat/completions",
                data=json.dumps(
                    {"model": "m", "messages": [{"role": "user", "content": "ping"}]}
                ).encode(),
                headers={"Content-Type": "application/json", **KEY},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.load(resp)
            assert data["choices"][0]["message"]["content"] == "from-script"
        finally:
            process.kill()


def test_mail_standin_receives_json_and_smtp_and_isolates_checks() -> None:
    """`serve mail` accepts both `POST /received` JSON messages and SMTP mail."""
    import smtplib

    with subprocess.Popen(
        [*CLI, "serve", "mail", "--port", "0", "--http-port", "0"],
        stdout=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            line = process.stdout.readline()
            smtp_port = int(re.search(r"port (\d+)", line).group(1))
            http_port = int(re.search(r"http_port (\d+)", line).group(1))
            url = f"http://127.0.0.1:{http_port}"

            payload = json.dumps({"title": "Alert", "message": "disk full"}).encode()
            assert post(f"{url}/received", payload, {"Content-Type": "application/json"}) == 200
            check_payload = json.dumps({"title": "testkit-check", "message": "probe"}).encode()
            assert (
                post(f"{url}/received", check_payload, {"Content-Type": "application/json"}) == 200
            )
            assert post(f"{url}/wrong", payload, {"Content-Type": "application/json"}) == 404
            assert post(f"{url}/received", b"not-json", {}) == 400

            with smtplib.SMTP("127.0.0.1", smtp_port, timeout=5) as smtp:
                smtp.sendmail(
                    "sender@example.com",
                    ["alice@example.com"],
                    "From: sender@example.com\r\n"
                    "To: alice@example.com\r\n"
                    "Subject: Hello\r\n\r\n"
                    "Body text\r\n",
                )

            seen = get(f"{url}/received")
            assert [item["body"]["title"] for item in seen["accepted"]] == ["Alert"]
            assert len(seen["messages"]) == 1
            assert seen["messages"][0]["to"] == ["alice@example.com"]
            assert seen["messages"][0]["subject"] == "Hello"
            assert "Body text" in seen["messages"][0]["body"]
            assert len(seen["refused"]) == 2
            assert [c["body"]["title"] for c in get(f"{url}/checks")] == ["testkit-check"]
        finally:
            process.kill()


def test_devenv_env_defaults_match_testkit_app_and_devcontainers_avoid_copies() -> None:
    """`devenv.Dockerfile` owns the stand-in defaults; devcontainers only list overrides (#497)."""
    import shlex

    root = Path(__file__).resolve().parents[1]
    dockerfile_lines = (root / "devenv.Dockerfile").read_text(encoding="utf-8").splitlines()
    logical_lines: list[str] = []
    current = ""
    for line in dockerfile_lines:
        stripped = line.strip()
        if not current and (not stripped or stripped.startswith("#")):
            continue
        if stripped.endswith("\\"):
            current += stripped[:-1] + " "
        else:
            logical_lines.append(current + stripped)
            current = ""
    assert not current, "unterminated line continuation in devenv.Dockerfile"

    devenv_env: dict[str, str] = {}
    for line in logical_lines:
        if line.startswith("ENV "):
            for token in shlex.split(line[4:]):
                key, sep, value = token.partition("=")
                assert sep == "=", f"expected KEY=VALUE in ENV token: {token!r}"
                devenv_env[key] = value

    template = yaml.safe_load(
        (root / "src/infra2_sdk/data/testkit_app.yaml").read_text(encoding="utf-8")
    )
    x_settings: dict[str, str] = template["x-settings"]
    # NOTIFY_URLS is multi-line and cannot be represented in Dockerfile ENV without breaking
    # infra2_sdk.notify line splitting.
    assert set(devenv_env) == (set(x_settings) - {"NOTIFY_URLS"}) | {"NO_PROXY"}
    overrides = {
        "S3_PUBLIC_ENDPOINT": "http://127.0.0.1:29000",
        "OPENPANEL_CLIENT_ID": "testkit-client",
        "LLM_API_KEY": "testkit-llm-key",
        "NO_PROXY": "*",
    }
    for key, value in devenv_env.items():
        expected = overrides.get(key, x_settings.get(key))
        assert value == expected, f"devenv.Dockerfile ENV {key}={value!r} != {expected!r}"

    starter_compose = yaml.safe_load(
        (root / "starter/.devcontainer/compose.yaml").read_text(encoding="utf-8")
    )
    assert not (starter_compose["services"]["dev"].get("environment") or {})

    canary_compose = yaml.safe_load(
        (root / "canary/todo/.devcontainer/compose.yaml").read_text(encoding="utf-8")
    )
    canary_dev_env: dict[str, str] = canary_compose["services"]["dev"].get("environment") or {}
    duplicated = {k: v for k, v in canary_dev_env.items() if devenv_env.get(k) == v}
    assert not duplicated, f"canary/todo/.devcontainer/compose.yaml duplicates ENV: {duplicated}"
    assert canary_compose["services"]["app"]["environment"]["S3_PUBLIC_ENDPOINT"] == (
        "http://s3:9000"
    )

    starter_dc = json.loads(
        (root / "starter/.devcontainer/devcontainer.json").read_text(encoding="utf-8")
    )
    assert starter_dc["postCreateCommand"] == "uv sync && uv run alembic upgrade head"

"""The standalone `starter/` template passes SDK checks and stays free of Canary drift (#392)."""

from __future__ import annotations

import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
STARTER = ROOT / "starter"


def _runner_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PATH"] = os.pathsep.join((str(Path(sys.executable).parent), env.get("PATH", "")))
    return env


@pytest.mark.parametrize(
    "command",
    [
        (
            "infra2_sdk.config",
            "check",
            "settings:Settings",
            "--json",
            "env.manifest.json",
            "--include-shared-env",
            "runtime_identity",
            "telemetry",
            "browser_telemetry",
            "analytics",
            "storage",
            "llm",
            "jobs",
            "notify",
            "auth",
        ),
        ("infra2_sdk.delivery", "check-tasks", "tasks.json"),
        ("pytest", "tests", "-q", "-p", "no:cacheprovider"),
    ],
)
def test_starter_passes_the_plain_steps_of_its_ci(command: tuple[str, ...]) -> None:
    env = _runner_env()
    env.pop("DATABASE_URL", None)
    done = subprocess.run(
        [sys.executable, "-m", *command],
        cwd=STARTER,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stdout + done.stderr


def test_starter_manifest_declares_every_template_and_compose_variable_with_source() -> None:
    manifest = json.loads((STARTER / "env.manifest.json").read_text(encoding="utf-8"))
    declared = {f["env"] for f in manifest["fields"]}
    by_env = {f["env"]: f for f in manifest["fields"]}

    template = yaml.safe_load((ROOT / "src/infra2_sdk/data/testkit_app.yaml").read_text("utf-8"))
    needed = set(template["x-settings"])
    for compose_name in ("compose.yaml", "compose.prod.yaml"):
        compose = yaml.safe_load((STARTER / compose_name).read_text("utf-8"))
        for svc in (compose.get("services") or {}).values():
            raw_env = svc.get("environment") or {}
            keys = (
                raw_env.keys()
                if isinstance(raw_env, dict)
                else (x.split("=", 1)[0] for x in raw_env)
            )
            for key in keys:
                if not key.startswith(("TESTKIT_", "POSTGRES_", "REDIS_", "TLS_")) and key not in {
                    "PREFECT_RUNNER_POLL_FREQUENCY",
                }:
                    needed.add(key)

    missing = sorted(needed - declared)
    assert missing == [], f"undeclared variables in starter/env.manifest.json: {missing}"

    missing_source = [
        f["env"]
        for f in manifest["fields"]
        if (f["sensitive"] or f["required_in"] or not f["has_default"]) and not f.get("source")
    ]
    assert missing_source == [], f"starter fields missing source: {missing_source}"
    for key in ("DATABASE_URL", "REDIS_URL", "LLM_API_KEY", "WEBHOOK_SECRET"):
        assert by_env[key].get("source"), key
    sandbox_yml = (STARTER / "sandbox.yml").read_text(encoding="utf-8")
    assert "wangzitian0/infra2-sdk/.github/workflows/sandbox.yml@" in sandbox_yml

    devcontainer = json.loads((STARTER / ".devcontainer/devcontainer.json").read_text("utf-8"))
    assert devcontainer["forwardPorts"] == [8000]
    dev_compose = yaml.safe_load((STARTER / ".devcontainer/compose.yaml").read_text("utf-8"))
    dev_env = dev_compose["services"]["dev"]["environment"]
    for key in (
        "JOBS_QUEUE",
        "NOTIFY_URLS",
        "TESTKIT_OTLP_SIGNALS_URL",
        "TESTKIT_OPENPANEL_URL",
        "TESTKIT_MAIL_URL",
        "TESTKIT_OAUTH_URL",
    ):
        assert dev_env.get(key), f"starter/.devcontainer/compose.yaml missing {key}"


def test_starter_dockerfile_and_ci_stay_standalone_without_canary_drift() -> None:
    copied: set[str] = set()
    for line in (STARTER / "Dockerfile").read_text(encoding="utf-8").splitlines():
        words = line.split()
        if words and words[0] == "COPY" and not any(w.startswith("--from") for w in words):
            copied.update(words[1:-1])
    for name in copied:
        if name == "uv.lock":
            continue
        assert (STARTER / name).exists(), f"missing Dockerfile COPY source starter/{name}"

    for py_or_md in (*STARTER.rglob("*.py"), *STARTER.rglob("*.md"), STARTER / "Dockerfile"):
        text = py_or_md.read_text(encoding="utf-8")
        assert "canary_" not in text and "todo_v4_" not in text, py_or_md

    ci_text = (STARTER / "ci.yml").read_text(encoding="utf-8")
    doc = yaml.safe_load(ci_text)
    assert "pull_request" in doc[True]
    assert doc["concurrency"]["cancel-in-progress"] != True  # noqa: E712

    jobs = doc["jobs"]
    assert "publish-image" not in jobs
    for forbidden in (
        "docker/login-action",
        "docker/build-push-action",
        "imagetools create",
        "tag_digest",
        "/v2/",
    ):
        assert forbidden not in ci_text, forbidden

    checks = jobs["checks"]
    pg = checks["services"]["postgres"]
    assert pg["image"] == "postgres:16-alpine"
    assert "25432:5432" in pg["ports"]
    redis = checks["services"]["redis"]
    assert redis["image"] == "redis:7-alpine"
    assert "26379:6379" in redis["ports"]
    runs = {str(step.get("run", "")): step for step in checks["steps"]}
    for wanted in (
        (
            "infra2_sdk.config check settings:Settings --json env.manifest.json"
            " --include-shared-env runtime_identity telemetry browser_telemetry"
            " analytics storage llm jobs notify auth"
        ),
        "infra2_sdk.delivery check-tasks tasks.json",
        "pytest tests",
    ):
        assert any(wanted in run for run in runs), wanted
    unit = next(step for run, step in runs.items() if "pytest tests" in run)
    assert (
        unit["env"]["DATABASE_URL"]
        == "postgresql://testkit:testkit-postgres@127.0.0.1:25432/testkit"
    )
    assert unit["env"]["REDIS_URL"] == "redis://127.0.0.1:26379/0"

    assert checks["outputs"]["web"] == "${{ steps.detect-web.outputs.web }}"
    web_steps = [s for s in checks["steps"] if "hashFiles('web/package.json')" in str(s.get("if"))]
    assert len(web_steps) == 2
    web_run = str(web_steps[1]["run"])
    for cmd in (
        "npm ci --no-audit --no-fund",
        "npm run types:check",
        "npm run lint",
        "npm run typecheck",
        "npm test",
        "npm run build",
    ):
        assert cmd in web_run, cmd
    assert web_steps[1]["working-directory"] == "web"
    assert web_steps[1]["env"]["OPENAPI_PYTHON"] == "${{ github.workspace }}/.venv/bin/python"

    assert doc[True]["workflow_dispatch"]["inputs"]["bump"]["options"] == [
        "patch",
        "minor",
        "major",
    ]

    compose_text = (STARTER / "compose.yaml").read_text(encoding="utf-8")
    tag_match = re.search(r"infra2-testkit-app:(v[0-9.]+)", compose_text)
    assert tag_match is not None
    sdk_tag = tag_match.group(1)

    for wf in ("images-verify", "images-publish", "release-tag"):
        assert len(re.findall(rf"app-{wf}\.yml@", ci_text)) == 1, wf

    images = jobs["images"]
    assert images["needs"] == "checks"
    assert (
        images["uses"]
        == f"wangzitian0/infra2-sdk/.github/workflows/app-images-verify.yml@{sdk_tag}"
    )
    assert "needs.checks.outputs.web == 'true'" in images["with"]["compose_file"]
    assert "compose.yaml:web/compose.yaml" in images["with"]["compose_file"]
    assert "ghcr.io/OWNER/starter-app" in images["with"]["images"]
    assert "ghcr.io/OWNER/starter-web" in images["with"]["images"]
    assert "web/compose.yaml" in images["with"]["start_command"]

    verdict = jobs["verdict"]
    assert verdict["if"] == "${{ always() }}"
    assert set(verdict["needs"]) == {"checks", "images"}
    (verdict_step,) = verdict["steps"]
    assert verdict_step["run"] == "exit 1"
    for result in ("failure", "cancelled", "skipped"):
        assert f"contains(needs.*.result, '{result}')" in verdict_step["if"]

    publish = jobs["publish"]
    assert set(publish["needs"]) == {"checks", "images", "verdict"}
    assert (
        publish["uses"]
        == f"wangzitian0/infra2-sdk/.github/workflows/app-images-publish.yml@{sdk_tag}"
    )
    assert publish["with"]["images"] == images["with"]["images"]
    assert publish["with"]["verdict"] == "${{ needs.verdict.result }}"
    assert publish["with"]["verified"] == "${{ needs.images.outputs.verified }}"
    for cond in ("github.event_name == 'push'", "github.ref == 'refs/heads/main'"):
        assert cond in images["with"]["publish"]
        assert cond in publish["if"]

    release_tag = jobs["release-tag"]
    assert set(release_tag["needs"]) == {"checks", "verdict", "publish"}
    assert release_tag["permissions"] == {
        "contents": "write",
        "packages": "write",
        "actions": "read",
    }
    assert (
        release_tag["uses"]
        == f"wangzitian0/infra2-sdk/.github/workflows/app-release-tag.yml@{sdk_tag}"
    )
    assert "needs.checks.outputs.web == 'true'" in release_tag["with"]["images"]
    assert "ghcr.io/OWNER/starter-app" in release_tag["with"]["images"]
    assert "ghcr.io/OWNER/starter-web" in release_tag["with"]["images"]
    assert release_tag["with"]["ci_workflow"] == "ci.yml"
    assert release_tag["with"]["bump"] == "${{ inputs.bump || 'patch' }}"
    assert "github.event_name == 'push' && needs.publish.result == 'success'" in release_tag["if"]
    assert (
        "github.event_name == 'workflow_dispatch' && needs.publish.result == 'skipped'"
        in release_tag["if"]
    )
    assert "!cancelled()" in release_tag["if"]


def test_starter_journey_command_writes_junit_and_fails_on_bad_health(tmp_path: Path) -> None:
    doc = yaml.safe_load((STARTER / "ci.yml").read_text(encoding="utf-8"))
    journey = doc["jobs"]["images"]["with"]["journey_command"]
    assert "${{" not in journey

    state = {"health": {"status": "healthy"}, "items": []}

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def do_GET(self) -> None:
            if self.path == "/":
                payload = b"<html>ok</html>"
                ctype = "text/html"
            elif self.path in ("/health", "/api/health"):
                payload = json.dumps(state["health"]).encode("utf-8")
                ctype = "application/json"
            elif self.path == "/api/items":
                payload = json.dumps(state["items"]).encode("utf-8")
                ctype = "application/json"
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        cmd = journey.replace("127.0.0.1:8000", f"127.0.0.1:{port}").replace(
            "127.0.0.1:3000", f"127.0.0.1:{port}"
        )
        junit = tmp_path / "junit.xml"
        env = {**os.environ, "JOURNEY_JUNIT": str(junit)}

        ok = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", cmd], cwd=tmp_path, env=env, text=True, timeout=15
        )
        assert ok.returncode == 0
        suite = ET.parse(junit).getroot().find("testsuite")
        assert suite is not None
        assert suite.attrib["tests"] == "3"
        assert suite.attrib["failures"] == "0"

        # With web/compose.yaml present, web checks run too (5 total).
        (tmp_path / "web").mkdir()
        (tmp_path / "web" / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
        ok_web = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", cmd], cwd=tmp_path, env=env, text=True, timeout=15
        )
        assert ok_web.returncode == 0
        suite = ET.parse(junit).getroot().find("testsuite")
        assert suite is not None
        assert suite.attrib["tests"] == "5"
        assert suite.attrib["failures"] == "0"

        state["health"] = {"status": "degraded"}
        bad = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", cmd], cwd=tmp_path, env=env, text=True, timeout=15
        )
        assert bad.returncode == 1
        suite = ET.parse(junit).getroot().find("testsuite")
        assert suite is not None
        assert suite.attrib["failures"] == "2"
    finally:
        server.shutdown()
        server.server_close()


def test_starter_without_web_stays_minimal_and_passes_app_tests(tmp_path: Path) -> None:
    app_copy = tmp_path / "app"
    shutil.copytree(
        STARTER,
        app_copy,
        ignore=shutil.ignore_patterns("web", "__pycache__", ".pytest_cache", ".ruff_cache"),
    )
    assert not (app_copy / "web").exists()

    for name in ("compose.yaml", "compose.prod.yaml", "pyproject.toml", "Dockerfile"):
        text = (app_copy / name).read_text(encoding="utf-8").lower()
        assert "node" not in text, f"unexpected node reference in starter/{name}"
        if name != "compose.prod.yaml":
            assert "web/" not in text, f"unexpected web/ reference in starter/{name}"

    res = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/test_app.py", "-x", "-p", "no:cacheprovider"],
        cwd=app_copy,
        env=_runner_env(),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 0, res.stdout + res.stderr


def test_starter_web_openapi_generation_and_drift_check(tmp_path: Path) -> None:
    web = STARTER / "web"
    out_json = tmp_path / "openapi.json"
    gen = subprocess.run(
        [
            sys.executable,
            str(web / "scripts" / "generate_openapi.py"),
            "--app-dir",
            str(STARTER),
            "--out",
            str(out_json),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert gen.returncode == 0, gen.stdout + gen.stderr
    spec = json.loads(out_json.read_text(encoding="utf-8"))
    assert "/api/items" in spec["paths"]
    assert "get" in spec["paths"]["/api/items"]
    assert "post" in spec["paths"]["/api/items"]
    assert "/api/auth/register" in spec["paths"]
    assert "/api/auth/login" in spec["paths"]
    assert "/api/auth/me" in spec["paths"]

    openapi_ts = web / "node_modules" / ".bin" / "openapi-typescript"
    if not openapi_ts.is_file():
        pytest.skip("starter/web/node_modules not installed")

    env = {**os.environ, "OPENAPI_PYTHON": sys.executable, "OPENAPI_APP_DIR": str(STARTER)}
    ok = subprocess.run(
        ["sh", str(web / "scripts" / "check_types.sh"), "--check"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert ok.returncode == 0, ok.stdout + ok.stderr

    # Counter-example: adding a route without regenerating schema.ts must fail drift check.
    drifted_app = tmp_path / "drifted_app"
    shutil.copytree(STARTER, drifted_app, ignore=shutil.ignore_patterns("web", "__pycache__"))
    app_py = drifted_app / "app.py"
    app_py.write_text(
        app_py.read_text(encoding="utf-8")
        + '\n@app.get("/api/ping")\n'
        + "async def ping() -> dict[str, bool]:\n"
        + '    return {"ok": True}\n',
        encoding="utf-8",
    )
    drift_env = {
        **os.environ,
        "OPENAPI_PYTHON": sys.executable,
        "OPENAPI_APP_DIR": str(drifted_app),
    }
    stale = subprocess.run(
        ["sh", str(web / "scripts" / "check_types.sh"), "--check"],
        env=drift_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert stale.returncode != 0
    assert "out of date" in stale.stderr


def test_starter_web_proxy_unit_tests() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    res = subprocess.run(
        [
            node,
            "--test",
            str(STARTER / "web" / "tests" / "proxy.test.mjs"),
            str(STARTER / "web" / "tests" / "telemetry.test.mjs"),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 0, res.stdout + res.stderr

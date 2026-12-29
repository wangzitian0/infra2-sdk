"""The standalone `starter/` template passes SDK checks and stays free of Canary drift (#392)."""

from __future__ import annotations

import http.server
import json
import os
import re
import subprocess
import sys
import threading
import xml.etree.ElementTree as ET
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
STARTER = ROOT / "starter"


def _runner_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PATH"] = os.pathsep.join((str(Path(sys.executable).parent), env.get("PATH", "")))
    return env


def test_starter_passes_delivery_doctor_and_local_pre() -> None:
    env = _runner_env()
    doctor = subprocess.run(
        [sys.executable, "-m", "infra2_sdk.delivery", "doctor", "--cwd", str(STARTER)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert doctor.returncode == 0, doctor.stdout + doctor.stderr
    assert "doctor: passed" in doctor.stdout

    local_pre = subprocess.run(
        [sys.executable, "-m", "infra2_sdk.delivery", "run", "local.pre", "--cwd", str(STARTER)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert local_pre.returncode == 0, local_pre.stdout + local_pre.stderr
    assert "local.pre: passed" in local_pre.stdout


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

    ci_pre_runs = "\n".join(str(s.get("run", "")) for s in jobs["ci-pre"]["steps"])
    assert "infra2_sdk.delivery doctor" in ci_pre_runs
    assert "infra2_sdk.delivery run ci.pre" in ci_pre_runs

    compose_text = (STARTER / "compose.yaml").read_text(encoding="utf-8")
    tag_match = re.search(r"infra2-testkit-app:(v[0-9.]+)", compose_text)
    assert tag_match is not None
    sdk_tag = tag_match.group(1)

    images = jobs["images"]
    assert images["needs"] == "ci-pre"
    assert (
        images["uses"]
        == f"wangzitian0/infra2-sdk/.github/workflows/app-images-verify.yml@{sdk_tag}"
    )
    assert images["with"]["compose_file"] == "compose.yaml"
    assert json.loads(images["with"]["images"]) == {"app": "ghcr.io/OWNER/starter-app"}

    verdict = jobs["verdict"]
    assert verdict["if"] == "${{ always() }}"
    assert set(verdict["needs"]) == {"ci-pre", "images"}
    (verdict_step,) = verdict["steps"]
    assert verdict_step["run"] == "exit 1"
    for result in ("failure", "cancelled", "skipped"):
        assert f"contains(needs.*.result, '{result}')" in verdict_step["if"]

    publish = jobs["publish"]
    assert set(publish["needs"]) == {"images", "verdict"}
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
    assert set(release_tag["needs"]) == {"verdict", "publish"}
    assert release_tag["permissions"] == {
        "contents": "write",
        "packages": "write",
        "actions": "read",
    }
    assert (
        release_tag["uses"]
        == f"wangzitian0/infra2-sdk/.github/workflows/app-release-tag.yml@{sdk_tag}"
    )
    assert json.loads(release_tag["with"]["images"]) == ["ghcr.io/OWNER/starter-app"]
    assert release_tag["with"]["ci_workflow"] == "ci.yml"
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
            if self.path in ("/health", "/api/health"):
                payload = json.dumps(state["health"]).encode("utf-8")
            elif self.path == "/api/items":
                payload = json.dumps(state["items"]).encode("utf-8")
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        cmd = journey.replace("127.0.0.1:8000", f"127.0.0.1:{port}")
        junit = tmp_path / "junit.xml"
        env = {**os.environ, "JOURNEY_JUNIT": str(junit)}

        ok = subprocess.run(["bash", "-euo", "pipefail", "-c", cmd], env=env, text=True, timeout=15)
        assert ok.returncode == 0
        suite = ET.parse(junit).getroot().find("testsuite")
        assert suite is not None
        assert suite.attrib["tests"] == "3"
        assert suite.attrib["failures"] == "0"

        state["health"] = {"status": "degraded"}
        bad = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", cmd], env=env, text=True, timeout=15
        )
        assert bad.returncode == 1
        suite = ET.parse(junit).getroot().find("testsuite")
        assert suite is not None
        assert suite.attrib["failures"] == "2"
    finally:
        server.shutdown()
        server.server_close()

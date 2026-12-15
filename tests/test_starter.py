"""The standalone `starter/` template passes SDK checks and stays free of Canary drift (#392)."""

from __future__ import annotations

import os
import subprocess
import sys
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

    doc = yaml.safe_load((STARTER / "ci.yml").read_text(encoding="utf-8"))
    assert "pull_request" in doc[True]
    assert doc["concurrency"]["cancel-in-progress"] != True  # noqa: E712
    steps = doc["jobs"]["publish-image"]["steps"]
    checkout = next(s for s in steps if str(s.get("uses", "")).startswith("actions/checkout@"))
    assert checkout["with"]["fetch-depth"] == 0
    assert any("merge-base --is-ancestor" in s.get("run", "") for s in steps)
    build = next(s for s in steps if str(s.get("uses", "")).startswith("docker/build-push-action@"))
    assert build["with"]["push"] != True  # noqa: E712
    assert build["with"]["provenance"] is False and build["with"]["sbom"] is False

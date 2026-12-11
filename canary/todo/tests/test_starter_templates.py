"""The Starter templates stay copyable (#390): `Dockerfile.starter` and `starter-ci.yml`."""

from __future__ import annotations

import re

import yaml
from conftest import TODO_DIR

DOCKERFILE = TODO_DIR / "Dockerfile.starter"
CI = TODO_DIR / "starter-ci.yml"


def _copied_names() -> set[str]:
    names: set[str] = set()
    for line in DOCKERFILE.read_text(encoding="utf-8").splitlines():
        words = line.split()
        if words and words[0] == "COPY" and not any(w.startswith("--from") for w in words):
            names.update(words[1:-1])
    return names


def test_the_starter_image_holds_the_app_its_manifests_and_its_migrations() -> None:
    names = _copied_names()
    assert {
        "pyproject.toml",
        "uv.lock",
        "app.py",
        "settings.py",
        "schema.py",
        "worker.py",
        "gate.py",
        "alembic.ini",
        "runtime-hooks.manifest.json",
        "env.manifest.json",
        "migrations",
    } <= names, names
    # Each Canary file that the Starter copies under the same name exists here.
    for same in ("app.py", "worker.py", "gate.py", "alembic.ini", "runtime-hooks.manifest.json"):
        assert (TODO_DIR / same).is_file(), same
    assert (TODO_DIR / "migrations").is_dir()


def test_the_starter_container_migrates_before_the_app_and_drops_root() -> None:
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert "uv sync --locked --no-dev --no-install-project" in text
    assert "USER 65532:65532" in text
    cmd = re.search(r"^CMD (.+)$", text, re.MULTILINE)
    assert cmd is not None
    assert "alembic -c /app/alembic.ini upgrade head && exec python /app/app.py" in cmd.group(1)


def test_the_starter_ci_builds_pull_requests_and_pushes_only_main_and_tags() -> None:
    doc = yaml.safe_load(CI.read_text(encoding="utf-8"))
    triggers = doc[True]  # YAML 1.1 reads the key `on` as True
    assert "pull_request" in triggers and triggers["push"]["tags"] == ["v*.*.*"]
    assert doc["concurrency"]["cancel-in-progress"] == "${{ github.event_name != 'push' }}"
    assert "github.sha" in doc["concurrency"]["group"]

    publish = doc["jobs"]["publish-image"]
    assert "if" not in publish, "a pull request builds the image too"
    steps = publish["steps"]
    checkout = next(s for s in steps if str(s.get("uses", "")).startswith("actions/checkout@"))
    assert checkout["with"]["fetch-depth"] == 0, "merge-base needs the history of main"
    ancestry = next(s for s in steps if "merge-base --is-ancestor" in s.get("run", ""))
    assert ancestry["if"] == "startsWith(github.ref, 'refs/tags/v')"
    for uses in ("docker/login-action@",):
        step = next(s for s in steps if str(s.get("uses", "")).startswith(uses))
        assert step["if"] == "github.event_name == 'push'"
    meta = next(s for s in steps if s.get("id") == "meta")
    assert meta["if"] == "github.event_name == 'push'"
    build = next(s for s in steps if str(s.get("uses", "")).startswith("docker/build-push-action@"))
    assert build["with"]["push"] == "${{ github.event_name == 'push' }}"
    assert build["with"]["provenance"] is False and build["with"]["sbom"] is False
    assert "github.event_name != 'push'" in build["if"]
    promote = next(s for s in steps if "imagetools create" in s.get("run", ""))
    assert promote["if"].startswith("github.event_name == 'push' &&")

    ci_pre = doc["jobs"]["ci-pre"]["steps"]
    upload = next(
        s for s in ci_pre if str(s.get("uses", "")).startswith("actions/upload-artifact@")
    )
    assert upload["with"]["path"] == "ci-pre.json" and upload["if"] == "always()"

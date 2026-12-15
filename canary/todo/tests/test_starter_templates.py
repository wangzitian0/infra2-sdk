"""The Starter templates stay copyable (#390): `Dockerfile.starter` and `starter-ci.yml`."""

from __future__ import annotations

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


def test_the_starter_image_holds_every_file_that_app_imports_and_its_manifests() -> None:
    names = _copied_names()
    assert {
        "pyproject.toml",
        "uv.lock",
        "app.py",
        "ui.py",
        "settings.py",
        "schema.py",
        "worker.py",
        "gate.py",
        "alembic.ini",
        "runtime-hooks.manifest.json",
        "env.manifest.json",
        "migrations",
    } <= names, names
    for same in (
        "app.py",
        "ui.py",
        "worker.py",
        "gate.py",
        "alembic.ini",
        "runtime-hooks.manifest.json",
    ):
        assert (TODO_DIR / same).is_file(), same
    assert (TODO_DIR / "migrations").is_dir()


def test_the_starter_ci_validates_pull_requests_without_pushing_and_guards_tag_ancestry() -> None:
    doc = yaml.safe_load(CI.read_text(encoding="utf-8"))
    assert "pull_request" in doc[True]
    assert doc["concurrency"]["cancel-in-progress"] != True  # noqa: E712

    steps = doc["jobs"]["publish-image"]["steps"]
    checkout = next(s for s in steps if str(s.get("uses", "")).startswith("actions/checkout@"))
    assert checkout["with"]["fetch-depth"] == 0
    assert any("merge-base --is-ancestor" in s.get("run", "") for s in steps)
    build = next(s for s in steps if str(s.get("uses", "")).startswith("docker/build-push-action@"))
    assert build["with"]["push"] != True  # noqa: E712
    assert build["with"]["provenance"] is False and build["with"]["sbom"] is False

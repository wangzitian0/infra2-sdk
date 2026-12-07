"""The service key of the Canary comes only from `INFRA_SERVICE_ID` (infra2-sdk#350).

infra2 sets `INFRA_SERVICE_ID` in each App container and hook environment. One image of an SDK
line runs as each service of that line, so the image and the manifests hold no service key.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from conftest import TODO_DIR, load_todo_module

from infra2_sdk.config import EnvironmentManifest

sys.path.insert(0, str(TODO_DIR))
import worker  # noqa: E402
from canary_settings import CanarySettings  # noqa: E402

REPO = TODO_DIR.parents[1]
# The key of the old slot and the variable that held it. Neither is in the image or a manifest.
OLD_LITERALS = ("platform/todo", "CANARY_SERVICE_ID")


def _image_files() -> list[Path]:
    """Each file of the Canary that the image holds: the sources of each `COPY` of the
    Dockerfile, with the files of each copied directory."""
    text = (TODO_DIR / "Dockerfile").read_text(encoding="utf-8").replace("\\\n", " ")
    files: list[Path] = []
    for line in text.splitlines():
        words = line.split()
        if not words or words[0] != "COPY" or any(w.startswith("--from") for w in words):
            continue
        for source in (REPO / w for w in words[1:-1] if w.startswith("canary/todo/")):
            if source.is_dir():
                files += [
                    p for p in source.rglob("*") if p.is_file() and "__pycache__" not in p.parts
                ]
            else:
                files.append(source)
    return sorted(files)


def _old_literals(paths: list[Path]) -> list[str]:
    """``<path>: <literal>`` for each old literal in each file."""
    return [
        f"{p.relative_to(REPO) if p.is_relative_to(REPO) else p}: {literal}"
        for p in paths
        for literal in OLD_LITERALS
        if literal in p.read_text(encoding="utf-8")
    ]


def test_the_image_and_the_manifests_hold_no_service_key() -> None:
    image = _image_files()
    names = {p.relative_to(TODO_DIR).as_posix() for p in image}
    # The scan is not empty: it reads the code, the gate and the hooks manifest of the image.
    assert {"app.py", "gate.py", "worker.py", "runtime-hooks.manifest.json"} <= names, names
    assert "migrations/versions/0001_todos.py" in names, names
    others = [TODO_DIR / "env.manifest.json", TODO_DIR / "compose.yaml"]
    assert _old_literals(image + others) == []


def test_the_literal_scan_finds_an_old_key(tmp_path: Path) -> None:
    stale = tmp_path / "runtime-hooks.manifest.json"
    stale.write_text('{"service": "platform/todo"}', encoding="utf-8")
    assert _old_literals([stale]) == [f"{stale}: platform/todo"]


def test_infra_service_id_is_required_and_has_no_default() -> None:
    manifest = EnvironmentManifest.from_model(CanarySettings, source="canary/todo")
    fields = {f.env: f for f in manifest.fields}
    key = fields["INFRA_SERVICE_ID"]
    assert key.required and not key.has_default and not key.empty_ok and not key.sensitive
    assert "CANARY_SERVICE_ID" not in fields


def test_the_settings_read_the_key_only_from_infra_service_id() -> None:
    cfg = CanarySettings.from_environ({"INFRA_SERVICE_ID": " todo_v4_15/app "})
    assert cfg.infra_service_id == "todo_v4_15/app"
    secret = "postgresql://todo:do-not-print@db:5432/todo"
    for environ in (
        {},
        {"INFRA_SERVICE_ID": "   "},
        {"CANARY_SERVICE_ID": "platform/todo"},
        {"DATABASE_URL": secret},
    ):
        with pytest.raises(ValueError, match=r"missing 1 variable\(s\): INFRA_SERVICE_ID") as err:
            CanarySettings.from_environ(environ)
        assert "do-not-print" not in str(err.value), "the message holds no value"


def test_the_app_and_the_worker_refuse_to_start_without_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("INFRA_SERVICE_ID")
    with pytest.raises(ValueError, match="INFRA_SERVICE_ID"):
        load_todo_module("todo_app_no_key")
    with pytest.raises(ValueError, match="INFRA_SERVICE_ID"):
        worker.main(["--once", "--health-url", "http://127.0.0.1:9/health"])

    # The start check of `python app.py` names the key too.
    monkeypatch.setenv("INFRA_SERVICE_ID", "todo/app")
    app = load_todo_module("todo_app_start_check")
    with pytest.raises(ValueError, match="INFRA_SERVICE_ID"):
        app.validate_startup_environment({"DATABASE_URL": "postgresql://u:p@db:5432/todo"})
    app.validate_startup_environment(
        {"DATABASE_URL": "postgresql://u:p@db:5432/todo", "INFRA_SERVICE_ID": "todo/app"}
    )

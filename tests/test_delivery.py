"""Black-box tests for `infra2_sdk.delivery` policies, hooks, polling, and check-schema CLI."""

from __future__ import annotations

import inspect
import json
import os
import re
import runpy
import subprocess
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import psycopg
import pytest

from infra2_sdk.delivery import (
    CELL_POLICIES,
    STAGE_METADATA,
    TRAIN_SLOT_CELLS,
    CellPolicy,
    CheckRow,
    RuntimeHooksManifest,
    Step,
    StepResult,
    run_checks,
    run_hook_process,
)


def _run_delivery_cli(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> int:
    monkeypatch.setattr(sys, "argv", ["infra2_sdk.delivery", *argv])
    try:
        runpy.run_module("infra2_sdk.delivery", run_name="__main__")
        return 0
    except SystemExit as exc:
        return int(exc.code) if exc.code is not None else 0


def test_stages_cell_policies_and_hooks_manifest_validation(tmp_path: Path) -> None:
    assert "staging.operation" in CELL_POLICIES
    assert isinstance(CELL_POLICIES["staging.operation"], CellPolicy)
    assert STAGE_METADATA["policy_version"] == 1
    assert STAGE_METADATA["bootstrap_cap_seconds"] == 120
    assert "staging.release_validation" in STAGE_METADATA["stages"]
    assert len(STAGE_METADATA["stages"]) == 5
    assert "staging.provider_regression" in STAGE_METADATA["operational_flows"]
    with pytest.raises(TypeError):
        STAGE_METADATA["policy_version"] = 2  # type: ignore[index]
    with pytest.raises(TypeError):
        STAGE_METADATA["stages"]["staging.release_validation"] = {}  # type: ignore[index]

    manifest = RuntimeHooksManifest(
        service="demo-app",
        required_env=("APP_URL",),
        optional_env=("TARGET_URL",),
        checks=(
            CheckRow(
                id="smoke",
                argv=("echo", "ok"),
                bootstrap="echo prep",
                needs=("running_service",),
                writes=False,
                checkout_lineage=True,
            ),
            CheckRow(
                id="db-write",
                argv=("echo", "write"),
                needs=("running_service",),
                writes=True,
                cells={"remove": {"staging.operation": {"reason": "temp"}}},
            ),
            CheckRow(
                id="scheduled_audit",
                argv=("echo", "audit"),
                needs=("running_service",),
                cells={
                    "remove": {
                        "preview.post": {"reason": "schedule only"},
                        "staging.post": {"reason": "schedule only"},
                        "prod.post": {"reason": "schedule only"},
                    }
                },
            ),
            CheckRow(
                id="audit_replay",
                argv=("echo", "replay"),
                needs=("running_service", "staging_data", "real_provider"),
                cells={"remove": {"staging.post": {"reason": "audit only"}}},
            ),
        ),
    )
    assert manifest.checks[0].checkout_lineage is True
    mfile = tmp_path / "runtime-hooks.manifest.json"
    mfile.write_text(manifest.to_json(), encoding="utf-8")
    loaded = RuntimeHooksManifest.from_file(mfile)
    assert loaded == manifest

    smoke_cells = manifest.checks[0].resolve_cells()
    assert {"staging.operation", "prod.operation"} == set(smoke_cells)

    # writes=True forbids prod cells automatically.
    write_smoke = CheckRow(id="smoke", argv=("echo", "w"), needs=("running_service",), writes=True)
    assert not any(c.startswith("prod.") for c in write_smoke.resolve_cells())

    # scheduled_audit resolves for both running_service and provider-scoped nightly checks.
    assert manifest.checks[2].resolve_cells() == ("scheduled_audit",)
    assert manifest.checks[3].resolve_cells() == ("scheduled_audit",)

    past = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    future = (datetime.now(UTC) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    timed_check = CheckRow(
        id="smoke",
        argv=("echo", "ok"),
        needs=("running_service",),
        cells={"remove": {"staging.operation": {"reason": "soak", "expires_at": future}}},
    )
    assert "staging.operation" not in timed_check.resolve_cells()
    expired_check = CheckRow(
        id="smoke",
        argv=("echo", "ok"),
        needs=("running_service",),
        cells={"remove": {"staging.operation": {"reason": "done", "expires_at": past}}},
    )
    assert "staging.operation" in expired_check.resolve_cells()

    # Non-off check resolving to () fails closed on RuntimeHooksManifest validation.
    with pytest.raises(ValueError, match="resolves to no"):
        RuntimeHooksManifest(
            service="empty-cells",
            checks=(
                CheckRow(
                    id="orphan",
                    argv=("echo", "never"),
                    needs=("real_llm",),
                    cells={
                        "remove": {
                            "preview.post": {"reason": "r"},
                            "staging.post": {"reason": "r"},
                            "prod.post": {"reason": "r"},
                            "scheduled_audit": {"reason": "r"},
                        }
                    },
                ),
            ),
        )

    # Explicitly deactivated off check resolving to () is allowed.
    off_manifest = RuntimeHooksManifest(
        service="off-ok",
        checks=(
            CheckRow(
                id="orphan",
                argv=("echo", "off"),
                needs=("real_llm",),
                off={"reason": "temporarily disabled"},
            ),
        ),
    )
    assert off_manifest.checks[0].resolve_cells() == ()

    with pytest.raises(ValueError, match="both add and remove"):
        CheckRow(
            id="smoke",
            argv=("echo", "ok"),
            cells={
                "add": {"staging.operation": {"reason": "a"}},
                "remove": {"staging.operation": {"reason": "b"}},
            },
        )
    with pytest.raises(ValueError, match="both required and optional"):
        CheckRow(
            id="smoke",
            argv=("echo", "ok"),
            required_env=("APP_URL",),
            optional_env=("APP_URL",),
        )
    added_row = CheckRow(
        id="canary",
        argv=("echo", "ok"),
        needs=("code",),
        cells={"add": {"staging.post": {"reason": "explicit add"}}},
    )
    assert "staging.post" in added_row.resolve_cells()
    with pytest.raises(ValueError, match="platform-owned"):
        CheckRow(
            id="canary",
            argv=("echo", "ok"),
            needs=("code",),
            cells={"add": {"staging.pre": {"reason": "forbidden"}}},
        ).resolve_cells()
    with pytest.raises(ValueError, match="unknown cells"):
        CheckRow(
            id="canary",
            argv=("echo", "ok"),
            cells={"add": {"unknown.cell": {"reason": "bad"}}},
        )

    schema_manifest = RuntimeHooksManifest.from_dict(
        {
            "schema_version": 3,
            "service": "demo-app",
            "schema_check": {
                "metadata": "src.database:Base.metadata",
                "imports": ["src.orm_registry"],
                "alembic_config": "alembic.ini",
                "ignore_tables": ["public.legacy"],
                "image_repository": "ghcr.io/example/backend",
            },
            "checks": [{"id": "unit", "argv": ["true"]}],
        }
    )
    assert schema_manifest.schema_check is not None
    assert schema_manifest.schema_check.metadata == "src.database:Base.metadata"
    assert schema_manifest.schema_check.imports == ("src.orm_registry",)
    assert schema_manifest.schema_check.ignore_tables == ("public.legacy",)
    assert manifest.schema_check is None

    with pytest.raises(ValueError, match="module:attr"):
        RuntimeHooksManifest.from_dict(
            {
                "schema_version": 3,
                "service": "demo-app",
                "schema_check": {"metadata": "bad_metadata"},
                "checks": [{"id": "unit", "argv": ["true"]}],
            }
        )
    with pytest.raises(ValueError, match="invalid table name"):
        RuntimeHooksManifest.from_dict(
            {
                "schema_version": 3,
                "service": "demo-app",
                "schema_check": {
                    "metadata": "src.db:Base.metadata",
                    "ignore_tables": ["bad table"],
                },
                "checks": [{"id": "unit", "argv": ["true"]}],
            }
        )


def test_train_slot_cells_are_the_app_cells_after_the_merge_stage() -> None:
    """`TRAIN_SLOT_CELLS` maps each slot that the release train runs to its cells. It comes from
    `stages.yaml`: the one-name `check_list` of each cell of a stage after the merge authority,
    and of each flow. `local_pre` and `ci_pre` run before the train, and a platform cell (a list
    of checks) has no slot."""
    assert dict(TRAIN_SLOT_CELLS) == {
        "preview_gate": ("preview.post",),
        "smoke": ("staging.operation", "prod.operation"),
        "staging_gate": ("staging.post",),
        "prod_gate": ("prod.post",),
        "scheduled_audit": ("scheduled_audit",),
    }
    for slot, cells in TRAIN_SLOT_CELLS.items():
        assert {CELL_POLICIES[cell].check_list for cell in cells} == {slot}
    with pytest.raises(TypeError):
        TRAIN_SLOT_CELLS["smoke"] = ()  # type: ignore[index]


def test_strict_train_names_each_empty_cell_of_the_slot_map(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`check-hooks --strict-train` reads the slot map: a manifest with one `local.pre` check
    leaves each train cell empty, and the error names each of them."""
    mfile = tmp_path / "runtime-hooks.manifest.json"
    mfile.write_text(
        json.dumps(
            {
                "schema_version": 3,
                "service": "x/app",
                "checks": [{"id": "unit", "argv": ["true"], "cells": ["local.pre"]}],
            }
        ),
        encoding="utf-8",
    )
    assert _run_delivery_cli(monkeypatch, ["check-hooks", str(mfile), "--strict-train"]) == 1
    printed = capsys.readouterr()
    text = printed.out + printed.err
    for cells in TRAIN_SLOT_CELLS.values():
        for cell in cells:
            assert f"cell {cell!r} has no check" in text


def test_each_need_kind_is_a_capability_and_production_cells_call_no_model() -> None:
    """A need token that no cell lists is dead (infra2-sdk#409). Preview, Staging and the audit
    may call a real model; a production deploy makes no real model call (infra2#2181)."""
    from typing import get_args

    needs_type = get_args(CheckRow.model_fields["needs"].annotation)[0]
    kinds = set(get_args(needs_type))
    listed = {token for policy in CELL_POLICIES.values() for token in policy.capabilities}
    assert kinds == listed
    model_cells = {
        cell for cell, policy in CELL_POLICIES.items() if "real_llm" in policy.capabilities
    }
    assert model_cells == {"preview.post", "staging.post", "scheduled_audit"}


def test_cell_policies_are_the_stage_table() -> None:
    """`CELL_POLICIES` holds one read-only `CellPolicy` for each cell of `stages.yaml`, with its
    owner, budget, enforcement and capabilities."""
    import importlib.resources

    import yaml

    table = yaml.safe_load(
        importlib.resources.files("infra2_sdk").joinpath("data/stages.yaml").read_text("utf-8")
    )
    expected_cells = {
        "local.pre",
        "ci.pre",
        "preview.post",
        "staging.pre",
        "staging.operation",
        "staging.post",
        "prod.pre",
        "prod.operation",
        "prod.post",
        "scheduled_audit",
    }
    assert set(CELL_POLICIES) == expected_cells == set(table["cells"])
    for cell_id, raw in table["cells"].items():
        policy = CELL_POLICIES[cell_id]
        assert isinstance(policy, CellPolicy)
        assert (policy.stage, policy.phase, policy.owner) == (
            raw["stage"],
            raw["phase"],
            raw["owner"],
        )
        assert policy.budget_seconds == raw["budget_seconds"] > 0
        assert policy.enforcement == raw["enforcement"]
        assert policy.stop_on_fail is raw["stop_on_fail"]
        assert policy.capabilities == tuple(raw.get("capabilities") or ())
    assert CELL_POLICIES["local.pre"].budget_seconds <= CELL_POLICIES["ci.pre"].budget_seconds
    assert CELL_POLICIES["staging.post"].enforcement == "blocks"
    assert CELL_POLICIES["prod.post"].enforcement == "blocks"
    assert set(CELL_POLICIES) == {
        "local.pre",
        "ci.pre",
        "preview.post",
        "staging.pre",
        "staging.operation",
        "staging.post",
        "prod.pre",
        "prod.operation",
        "prod.post",
        "scheduled_audit",
    }
    assert set(CELL_POLICIES).isdisjoint(
        {
            "local.operation",
            "local.post",
            "ci.operation",
            "ci.post",
            "preview.pre",
            "preview.operation",
        }
    )
    with pytest.raises(TypeError):
        CELL_POLICIES["local.pre"] = CELL_POLICIES["ci.pre"]  # type: ignore[index]
    with pytest.raises(ValueError):
        CellPolicy(**{**CELL_POLICIES["local.pre"].model_dump(), "owner": "nobody"})


def test_run_hook_process_kills_process_group_on_exit_and_timeout(tmp_path: Path) -> None:
    """`run_hook_process` isolates process groups and kills descendants on timeout."""
    rc_ok, out_ok, err_ok, kind_ok = run_hook_process(
        [sys.executable, "-c", "import sys; print('hello'); print('warn', file=sys.stderr)"],
        timeout_seconds=5.0,
        cwd=tmp_path,
    )
    assert (rc_ok, kind_ok) == (0, "")
    assert "hello" in out_ok
    assert "warn" in err_ok

    pid_file = tmp_path / "child.pid"
    child_script = (
        "import pathlib, subprocess, sys, time; "
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
        "pathlib.Path(sys.argv[1]).write_text(str(p.pid), encoding='utf-8'); "
        "time.sleep(30)"
    )
    rc_to, _, _, kind_to = run_hook_process(
        [sys.executable, "-c", child_script, str(pid_file)],
        timeout_seconds=0.3,
        cwd=tmp_path,
        stall_seconds=10.0,
    )
    assert rc_to == 124
    assert kind_to == "overall"
    if pid_file.is_file():
        child_pid = int(pid_file.read_text(encoding="utf-8").strip())
        deadline = time.monotonic() + 1.0
        alive = True
        while time.monotonic() < deadline:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                alive = False
                break
            time.sleep(0.02)
        assert not alive, f"grandchild process {child_pid} survived process-group kill"


def _delivery(
    tmp_path: Path,
    checks: list[dict[str, object]],
    *args: str,
    env: dict[str, str] | None = None,
    required_env: list[str] | None = None,
    inherit: str | None = None,
) -> tuple[int, str, dict[str, object]]:
    """Write a manifest, run `python -m infra2_sdk.delivery <args>`, return code, output, JSON."""
    manifest = tmp_path / "runtime-hooks.manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "schema_version": 3,
                "service": "demo-app",
                "required_env": required_env or [],
                "checks": checks,
                **({"inherit": inherit} if inherit else {}),
            }
        ),
        encoding="utf-8",
    )
    result = tmp_path / "result.json"
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "infra2_sdk.delivery",
            *args,
            "--manifest",
            str(manifest),
            "--cwd",
            str(tmp_path),
            "--json",
            str(result),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, **(env or {})},
        check=False,
    )
    payload = json.loads(result.read_text("utf-8")) if result.exists() else {}
    return done.returncode, done.stdout + done.stderr, payload


def _py(code: str, check_id: str, timeout: int = 20, **extra: object) -> dict[str, object]:
    return {
        "id": check_id,
        "argv": [sys.executable, "-c", code],
        "timeout_seconds": timeout,
        **extra,
    }


def test_run_cli_runs_the_checks_of_a_cell(tmp_path: Path) -> None:
    """`delivery run <cell>` is the default pipeline of an App (#324 Slice 9): the check of the
    SDK first, then each check of the App in that cell, with one result format."""
    code, out, res = _delivery(
        tmp_path,
        [_py("print('unit ok')", "unit"), _py("import sys; sys.exit(0)", "lint")],
        "run",
        "local.pre",
    )
    assert code == 0, out
    assert res["cell"] == "local.pre" and res["service"] == "demo-app" and res["passed"] is True
    assert [c["id"] for c in res["checks"]] == ["hooks", "unit", "lint"]  # type: ignore[index]
    assert res["checks"][1]["stdout_tail"].strip() == "unit ok"  # type: ignore[index]
    assert res["budget_seconds"] == min(40, CELL_POLICIES["local.pre"].budget_seconds)
    assert "local.pre: passed (2 checks of demo-app" in out


def test_run_cli_reads_the_manifest_strictly_and_names_a_misspelled_key(tmp_path: Path) -> None:
    """`write` for `writes` passed silently while the read was tolerant (#413, S3)."""

    def run_with(row_extra: dict[str, object]) -> subprocess.CompletedProcess[str]:
        row = _py("print('ok')", "unit", cells=["local.pre"], **row_extra)
        (tmp_path / "runtime-hooks.manifest.json").write_text(
            json.dumps({"schema_version": 3, "service": "demo/app", "checks": [row]}),
            encoding="utf-8",
        )
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "infra2_sdk.delivery",
                "run",
                "local.pre",
                "--cwd",
                str(tmp_path),
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    assert run_with({"writes": False}).returncode == 0
    bad = run_with({"write": False})
    assert bad.returncode == 1
    assert re.search(r"checks\.0\.write\b", bad.stderr) and "Extra inputs" in bad.stderr, bad.stderr


def test_check_schema_reads_its_hooks_manifest_strictly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest_path = tmp_path / "runtime-hooks.manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "schema_version": 3,
                "service": "demo/app",
                "schema_check": {"metadata": "sa_meta:SAFE_DEFAULT", "unknown_key": 1},
                "checks": [],
            }
        ),
        encoding="utf-8",
    )
    rc = _run_delivery_cli(
        monkeypatch,
        ["check-schema", "--database-url", _GATE_URL, "--manifest", str(manifest_path), "--json"],
    )
    assert rc != 0
    assert "unknown_key" in capsys.readouterr().err


def test_run_cli_stops_at_the_first_failure_only_when_the_cell_says_so(tmp_path: Path) -> None:
    checks = [_py("import sys; sys.exit(3)", "first"), _py("print('ran')", "second")]
    assert CELL_POLICIES["local.pre"].stop_on_fail and not CELL_POLICIES["ci.pre"].stop_on_fail
    code, out, local = _delivery(tmp_path, checks, "run", "local.pre")
    assert code == 1 and local["passed"] is False
    assert [(c["id"], c["exit_code"]) for c in local["checks"]] == [  # type: ignore[index]
        ("hooks", 0),
        ("first", 3),
        ("second", -1),
    ]
    assert local["checks"][2]["detail"] == "not run: an earlier check failed"  # type: ignore[index]
    code, out, ci = _delivery(tmp_path, checks, "run", "ci.pre")
    assert code == 1
    assert [c["id"] for c in ci["checks"]] == ["hooks", "first", "second"]  # type: ignore[index]
    assert "FAIL first" in out and "exited with code 3" in out


def test_run_cli_kills_a_check_at_its_timeout(tmp_path: Path) -> None:
    started = time.monotonic()
    code, out, res = _delivery(
        tmp_path, [_py("import time; time.sleep(30)", "slow", timeout=1)], "run", "ci.pre"
    )
    assert code == 1 and time.monotonic() - started < 15
    slow = res["checks"][1]  # type: ignore[index]
    assert (slow["exit_code"], slow["passed"]) == (124, False)
    assert slow["detail"] == "timed out after 1 s (check timeout)"


def test_run_cli_kills_the_children_of_a_check_at_its_timeout(tmp_path: Path) -> None:
    """A timeout kills the process group, so a child of the check does not keep running."""
    pid_file = tmp_path / "child.pid"
    check = {
        "id": "spawns",
        "argv": ["sh", "-c", f"sleep 30 & echo $! > {pid_file}; wait"],
        "timeout_seconds": 1,
    }
    code, out, _ = _delivery(tmp_path, [check], "run", "ci.pre")
    assert code == 1 and pid_file.exists()
    child = int(pid_file.read_text().strip())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        os.kill(child, 9)
        raise AssertionError("the child of the check is still running after the timeout")


def test_run_cli_gives_a_check_only_the_listed_environment(tmp_path: Path) -> None:
    show = "import json, os; print(json.dumps(dict(os.environ)))"
    code, out, res = _delivery(
        tmp_path,
        [_py(show, "env", required_env=["APP_TOKEN"])],
        "run",
        "ci.pre",
        env={"APP_TOKEN": "tok-123456-secret", "UNLISTED_VAR": "leak", "ENVIRONMENT": ""},
    )
    assert code == 0, out
    seen = res["checks"][1]["stdout_tail"]  # type: ignore[index]
    assert "UNLISTED_VAR" not in seen and "leak" not in seen
    assert '"HOOK_CELL": "ci.pre"' in seen and '"ENVIRONMENT": "github_ci"' in seen
    assert '"PYTHONPATH": "."' in seen
    assert "tok-123456-secret" not in seen, "a value of a secret variable is redacted"

    code, out, res = _delivery(
        tmp_path, [_py("print(1)", "env", required_env=["NOT_SET_VAR"])], "run", "ci.pre"
    )
    assert code == 1 and "missing required hook env: NOT_SET_VAR" in out


def test_run_cli_sets_the_stage_and_shows_why_a_check_failed(tmp_path: Path) -> None:
    """ENVIRONMENT is the tier of the stage, never the shell of the caller; APP_VERSION_REF and
    HOOK_SLOT are set as in infra2; a failed check shows its stdout (pytest writes there)."""
    names = "('ENVIRONMENT', 'APP_VERSION_REF', 'HOOK_SLOT')"
    show = f"import json, os; print(json.dumps({{k: os.environ.get(k) for k in {names}}}))"
    code, out, res = _delivery(
        tmp_path,
        [_py(show, "env")],
        "run",
        "ci.pre",
        "--version-ref",
        "v1.2.3",
        env={"ENVIRONMENT": "production"},
    )
    assert code == 0, out
    seen = json.loads(res["checks"][1]["stdout_tail"])  # type: ignore[index]
    assert seen == {"ENVIRONMENT": "github_ci", "APP_VERSION_REF": "v1.2.3", "HOOK_SLOT": "ci.pre"}
    code, out, _ = _delivery(
        tmp_path,
        [_py("print('assert 1 == 2 in test_x'); raise SystemExit(1)", "unit")],
        "run",
        "ci.pre",
    )
    assert code == 1 and "assert 1 == 2 in test_x" in out


def test_run_cli_redacts_before_it_cuts_and_keeps_short_values(tmp_path: Path) -> None:
    secret = "tok-" + "s" * 30
    # 1990 characters follow the secret, so the cut at 2000 falls inside it: a cut first would
    # keep its last 10 characters.
    code_text = (
        "import os, sys; e = os.environ; "
        "sys.stdout.write('x' * 3000 + e['APP_TOKEN'] + 'y' * 1970"
        " + ' pw=' + e['DB_PASSWORD'] + ' max=' + e['LLM_MAX_TOKENS'])"
    )
    code, out, res = _delivery(
        tmp_path,
        [_py(code_text, "leak", required_env=["APP_TOKEN", "DB_PASSWORD", "LLM_MAX_TOKENS"])],
        "run",
        "ci.pre",
        env={"APP_TOKEN": secret, "DB_PASSWORD": "pw-1234", "LLM_MAX_TOKENS": "1024"},
    )
    assert code == 0, out
    tail = res["checks"][1]["stdout_tail"]  # type: ignore[index]
    assert "sssss" not in tail, "no part of the secret stays"
    assert "pw-1234" not in tail, "a 7-character password is redacted"
    assert tail.endswith(" max=1024"), "LLM_MAX_TOKENS is a count, not a secret"


def test_run_cli_leaves_no_process_and_reads_the_manifest_in_cwd(tmp_path: Path) -> None:
    pid_file = tmp_path / "bg.pid"
    check = {
        "id": "bg",
        "argv": [
            "sh",
            "-c",
            f"(sleep 30 >/dev/null 2>&1 &) ; sleep 30 & echo $! > {pid_file}; exit 0",
        ],
        "timeout_seconds": 20,
    }
    code, out, _ = _delivery(tmp_path, [check], "run", "ci.pre")
    assert code == 0, out
    child = int(pid_file.read_text().strip())
    time.sleep(0.3)
    try:
        os.kill(child, 0)
    except ProcessLookupError:
        pass
    else:
        os.kill(child, 9)
        raise AssertionError("a child of a check that passed still runs")

    app = tmp_path / "app"
    app.mkdir()
    (app / "runtime-hooks.manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 3,
                "service": "in-app",
                "checks": [_py("import os; print(os.getcwd())", "where")],
            }
        ),
        encoding="utf-8",
    )
    done = subprocess.run(
        [sys.executable, "-m", "infra2_sdk.delivery", "run", "ci.pre", "--cwd", str(app)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        cwd=tmp_path,
    )
    assert done.returncode == 0 and "in-app" in done.stdout, done.stdout + done.stderr
    bad = subprocess.run(
        [
            sys.executable,
            "-m",
            "infra2_sdk.delivery",
            "run",
            "ci.pre",
            "--cwd",
            str(tmp_path / "none"),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert bad.returncode == 1 and "is not a directory" in bad.stderr


@pytest.mark.parametrize("cell", sorted(c for c, p in CELL_POLICIES.items() if p.owner == "app"))
def test_each_cell_of_the_app_runs_with_a_valid_tier(tmp_path: Path, cell: str) -> None:
    """ENVIRONMENT is a tier that `resolve_tier` reads in each cell, `scheduled_audit` too."""
    tier = (
        "import os; from infra2_sdk.config import resolve_tier; "
        "print(resolve_tier(os.environ['ENVIRONMENT']).value)"
    )
    service = "running_service" in CELL_POLICIES[cell].capabilities
    check = _py(tier, "tier", needs=["code", "running_service"] if service else ["code"])
    args = ["run", cell, *(["--app-url", "http://127.0.0.1:9"] if service else [])]
    code, out, res = _delivery(tmp_path, [check], *args)
    if cell not in {r for r in CheckRow(**check).resolve_cells()}:  # type: ignore[arg-type]
        assert code == 1 and "has no check for" in out
        return
    assert code == 0, out
    assert res["checks"][1]["stdout_tail"].strip() in {
        "local_test",
        "github_ci",
        "preview",
        "staging",
        "production",
    }  # type: ignore[index]


def test_a_bootstrap_helper_lives_through_the_checks_and_ends_with_the_run(tmp_path: Path) -> None:
    pid_file = tmp_path / "helper.pid"
    check = _py(
        f"import os; os.kill(int(open({str(pid_file)!r}).read()), 0); print('helper alive')",
        "uses_helper",
        bootstrap=f"sleep 30 >/dev/null 2>&1 & echo $! > {pid_file}",
    )
    code, out, res = _delivery(tmp_path, [check], "run", "ci.pre")
    assert code == 0, out
    # The bootstrap that ran has its own row, before the checks of the App.
    assert [c["id"] for c in res["checks"]] == ["hooks", "bootstrap", "uses_helper"]  # type: ignore[index]
    assert res["checks"][2]["stdout_tail"].strip() == "helper alive"  # type: ignore[index]
    time.sleep(0.3)
    try:
        os.kill(int(pid_file.read_text().strip()), 0)
    except ProcessLookupError:
        return
    os.kill(int(pid_file.read_text().strip()), 9)
    raise AssertionError("the helper of the bootstrap still runs after the run")


def _checks(tmp_path: Path, *steps: Step, **options: Any) -> list[StepResult]:
    """`run_checks` as a caller outside the SDK uses it: infra2, after a deploy (#418)."""
    options.setdefault("bootstrap", [])
    options.setdefault("bootstrap_cap_seconds", 20.0)
    options.setdefault("budget_seconds", 60)
    options.setdefault("stop_on_fail", False)
    options.setdefault("env", {"PATH": os.environ["PATH"]})
    return run_checks(list(steps), cwd=tmp_path, **options)


def _step(code: str, step_id: str = "check", timeout: int = 20) -> Step:
    return Step(step_id, (sys.executable, "-c", code), timeout)


def test_run_checks_stops_a_silent_process_at_the_stall_limit_of_the_caller(
    tmp_path: Path,
) -> None:
    started = time.monotonic()
    (quiet,) = _checks(tmp_path, _step("import time; time.sleep(30)"), stall_seconds=1)
    assert time.monotonic() - started < 15
    assert (quiet.passed, quiet.exit_code, quiet.timeout_kind) == (False, 124, "stall")
    # The detail names the limit that was used, not the default of the SDK.
    assert quiet.detail == "stalled with no output for 1 s"
    # 0 turns the stall limit off: the timeout of the check ends the process.
    (slow,) = _checks(tmp_path, _step("import time; time.sleep(30)", timeout=1), stall_seconds=0)
    assert (slow.exit_code, slow.timeout_kind) == (124, "overall")
    assert slow.detail == "timed out after 1 s (check timeout)"
    # The limit holds for a bootstrap entry too.
    (boot,) = _checks(tmp_path, _step("print('never')"), bootstrap=["sleep 30"], stall_seconds=1)
    assert (boot.id, boot.timeout_kind) == ("bootstrap", "stall")
    # The detail names the stall limit, not the cap: the cap did not end this bootstrap.
    assert boot.detail == "bootstrap stalled with no output for 1 s"
    # The limit of a caller that gives none is that of the SDK.
    assert inspect.signature(run_checks).parameters["stall_seconds"].default == 90.0


def test_a_process_that_exits_124_by_itself_is_no_timeout(tmp_path: Path) -> None:
    (own,) = _checks(tmp_path, _step("import sys; sys.exit(124)"))
    assert (own.passed, own.exit_code, own.timeout_kind) == (False, 124, "")
    assert own.detail == "exited with code 124"


def test_a_bootstrap_entry_is_a_shell_line_or_an_argv_and_runs_once(tmp_path: Path) -> None:
    log = tmp_path / "boot.log"
    append = "import sys; open(sys.argv[1], 'a').write(sys.argv[2] + '\\n')"
    argv = (sys.executable, "-c", append, str(log), "$HOME; echo no-shell")
    line = f"echo shell-$((1 + 1)) >> {log}"
    results = _checks(tmp_path, _step("print('ok')"), bootstrap=[argv, line, "  ", argv, line])
    assert [(r.id, r.passed) for r in results] == [("bootstrap", True), ("check", True)]
    # No shell reads the argv: its words arrive as they are. The shell line runs in a shell.
    assert log.read_text("utf-8").splitlines() == ["$HOME; echo no-shell", "shell-2"]


def test_a_bootstrap_that_ran_has_one_row_with_the_seconds_of_all_entries(
    tmp_path: Path,
) -> None:
    results = _checks(tmp_path, _step("print('ok')"), bootstrap=["sleep 0.2", "sleep 0.3"])
    assert [r.id for r in results] == ["bootstrap", "check"]
    assert results[0].passed and 0.5 <= results[0].seconds < 10
    assert results[0].to_dict()["timeout_kind"] == ""
    # With no entry there is no row.
    assert [r.id for r in _checks(tmp_path, _step("print('ok')"), bootstrap=["", "  "])] == [
        "check"
    ]


def test_a_failed_bootstrap_ends_the_run_with_its_row(tmp_path: Path) -> None:
    failing = "sleep 0.2; echo before; echo why >&2; exit 7"
    (row,) = _checks(tmp_path, _step("print('never')"), bootstrap=["sleep 0.2", failing])
    assert (row.id, row.passed, row.exit_code, row.timeout_kind) == ("bootstrap", False, 7, "")
    assert row.detail == "bootstrap exited with code 7"
    assert (row.stdout_tail.strip(), row.stderr_tail.strip()) == ("before", "why")
    assert row.seconds >= 0.4, "the seconds of all entries, not of the failed one"
    # The entries share one cap; the row says that the runner stopped the bootstrap.
    (capped,) = _checks(
        tmp_path, _step("print('never')"), bootstrap=["sleep 30"], bootstrap_cap_seconds=0.5
    )
    assert (capped.exit_code, capped.timeout_kind) == (124, "overall")
    assert capped.detail == "bootstrap timed out after 0.5 s (bootstrap cap)"
    # Two entries have one cap: the second gets what the first left, not a cap of its own.
    (shared,) = _checks(
        tmp_path,
        _step("print('never')"),
        bootstrap=["sleep 2", "sleep 30"],
        bootstrap_cap_seconds=3.0,
    )
    assert shared.timeout_kind == "overall" and 2.9 <= shared.seconds < 4.5
    # A tail is the end of the output, at most 2000 characters.
    noisy = f"{sys.executable} -c \"print('a' * 3000 + 'b' * 2000)\"; exit 4"
    (long,) = _checks(tmp_path, _step("print('never')"), bootstrap=[noisy])
    assert len(long.stdout_tail) == 2000 and long.stdout_tail.count("b") == 1999


def test_the_budget_of_the_checks_starts_after_the_bootstrap(tmp_path: Path) -> None:
    results = _checks(
        tmp_path,
        _step("import time; time.sleep(0.3)", timeout=1),
        bootstrap=["sleep 1.3"],
        budget_seconds=1,
    )
    assert [(r.id, r.passed) for r in results] == [("bootstrap", True), ("check", True)]


def test_run_checks_redacts_the_secrets_of_the_caller(tmp_path: Path) -> None:
    """A caller knows secret values that no variable name marks: a database URL, a token."""
    secret = "opaque-" + "z" * 24
    leak = f"import sys; print('out {secret}'); print('err {secret}', file=sys.stderr); sys.exit(2)"
    seen: list[str] = []

    def describe(err: str, out: str) -> str:
        seen.extend((err, out))
        return f"first line: {err.strip()}"

    results = _checks(
        tmp_path,
        _step(leak),
        bootstrap=[f"echo boot {secret}; exit 3"],
        secrets=(secret, "ab"),
        describe=describe,
    )
    (boot,) = results
    assert secret not in "".join((boot.detail, boot.stdout_tail, boot.stderr_tail))
    assert boot.stdout_tail.startswith("boot ") and boot.stdout_tail.strip() != "boot"
    (row,) = _checks(tmp_path, _step(leak), secrets=(secret, "ab"), describe=describe)
    assert secret not in "".join((row.detail, row.stdout_tail, row.stderr_tail))
    # The caller reads the output with each value as its mark; the runner redacts its answer.
    assert "err [REDACTED]\n" in seen and "out [REDACTED]\n" in seen
    assert not any(secret in text for text in seen)
    assert row.detail == "first line: err [REDACTED]"
    # A value under four characters is not a secret: redacting it would empty the output.
    (short,) = _checks(tmp_path, _step("print('cab')"), secrets=("ab",))
    assert short.stdout_tail.strip() == "cab"


def test_a_secret_of_the_caller_goes_as_the_whole_value(tmp_path: Path) -> None:
    """A rule that reads the text first can change a part of a value and leave the rest."""
    token = "sk_test_abcdefgh1234+TAILPART/zz=="
    hook = "https://Hooks.Example.com/services/T000/B000/XXXXXXXXXXXXXXXX"
    database = "postgresql://app:s3cretpw@db.internal:5432/appdb"
    spaced = "spaced-value-123456"
    short, long = "abcd-1234", "abcd-1234-efgh-5678"
    printed = "\n".join((token, hook, database, spaced, long))
    # The values end a line here, with no line end of their own after them.
    code = f"import os; print({printed!r} + '.'); print(os.environ['API_TOKEN'].strip() + '.')"
    (row,) = _checks(
        tmp_path,
        _step(code),
        secrets=(token, hook, database, f"  {spaced}\n", short, long),
        env={"PATH": os.environ["PATH"], "API_TOKEN": "tok-abcdefgh12345\n"},
    )
    assert row.passed
    hidden = ("TAILPART", "XXXXXXXXXXXXXXXX", "db.internal", "appdb", spaced, "efgh", "tok-abc")
    for part in hidden:
        assert part not in row.stdout_tail, part
    assert row.stdout_tail.count("[REDACTED]") == 5
    # A value of a variable of ``env`` names the variable, as ``redact_value`` does.
    assert "[REDACTED:API_TOKEN]." in row.stdout_tail
    # The detail that the caller gives goes the same way.
    (failed,) = _checks(
        tmp_path,
        _step(f"import sys; print({token!r}, file=sys.stderr); sys.exit(1)"),
        secrets=(token,),
        describe=lambda err, out: f"first line: {err.strip()}",
    )
    assert failed.detail == "first line: [REDACTED]"
    # The pattern rules still read what no value names: a bearer token in the output.
    line = "Authorization: Bearer abcdefghijklmnop1234"
    bearer = f"import sys; print({line!r}, file=sys.stderr); sys.exit(1)"
    (unnamed,) = _checks(
        tmp_path, _step(bearer), describe=lambda err, out: f"first line: {err.strip()}"
    )
    assert "abcdefghijklmnop1234" not in unnamed.stderr_tail + unnamed.detail
    assert "Authorization" in unnamed.stderr_tail


def test_run_checks_masks_consecutive_email_addresses(tmp_path: Path) -> None:
    """Consecutive e-mail addresses joined by `%2C`, `+`, `.`, or `-` are all masked (#533)."""
    lines = "a@b.co%2Cd@e.fr\na@b.co+d@e.fr\na@b.co.d@e.fr\na@b.co-d@e.fr-g@h.it"
    (row,) = _checks(tmp_path, _step(f"print({lines!r})"))
    assert row.passed
    assert row.stdout_tail.splitlines() == [
        "[EMAIL]%[EMAIL]",
        "[EMAIL]+[EMAIL]",
        "[EMAIL].[EMAIL]",
        "[EMAIL]-[EMAIL]-[EMAIL]",
    ]


def test_the_redaction_of_a_long_output_has_a_bound(tmp_path: Path) -> None:
    """One unbroken token of 60 kB took the pattern rules about 20 s (#418): outside each limit."""
    started = time.monotonic()
    (row,) = _checks(tmp_path, _step("print('f' * 60000)"), secrets=("opaque-value-1",))
    assert row.passed and time.monotonic() - started < 8
    # No cut can keep the token whole, so no part of it shows: it could be a URL whose
    # scheme the cut took, with its password.
    assert row.stdout_tail == "[cut: no line break in the last 8000 characters]"
    (lines,) = _checks(tmp_path, _step("print(('f' * 79 + chr(10)) * 800)"))
    assert lines.stdout_tail == (("f" * 79 + "\n") * 26 + "\n")[-2000:]
    # A value is hidden in the whole output: a window never starts inside a value.
    key = "BEGIN\n" + "\n".join(f"L{i:04d}" + "z" * 40 for i in range(200)) + "\nEND"
    code = f"print('start'); print({key!r}); print('after-line')"
    (cut,) = _checks(tmp_path, _step(code), secrets=(key,))
    assert cut.stdout_tail == "after-line\n"
    # The detail of the caller too.
    (said,) = _checks(
        tmp_path,
        _step("import sys; sys.exit(1)"),
        secrets=(key,),
        describe=lambda err, out: "first line\n" + key,
    )
    # The answer is longer than 8,000 characters: the cut ends before the value starts.
    assert said.detail == "first line"


def test_on_result_gives_each_row_when_the_runner_has_it(tmp_path: Path) -> None:
    marker = tmp_path / "second-ran"
    seen: list[tuple[str, bool, bool]] = []
    results = _checks(
        tmp_path,
        _step("print(1)", "first"),
        _step(f"open({str(marker)!r}, 'w')", "second"),
        _step("import sys; sys.exit(1)", "third"),
        _step("print(4)", "fourth"),
        bootstrap=["true"],
        stop_on_fail=True,
        on_result=lambda row: seen.append((row.id, row.passed, marker.exists())),
    )
    assert seen == [
        ("bootstrap", True, False),
        ("first", True, False),
        ("second", True, True),
        ("third", False, True),
        ("fourth", False, True),
    ]
    assert [(r.id, r.ran, r.exit_code) for r in results] == [
        ("bootstrap", True, 0),
        ("first", True, 0),
        ("second", True, 0),
        ("third", True, 1),
        # A check that did not start: the exit code alone does not say so.
        ("fourth", False, -1),
    ]
    assert results[-1].to_dict()["ran"] is False

    # A caller that is interrupted holds the rows of the steps before the interrupt.
    late = tmp_path / "third-ran"
    held: list[str] = []

    def stop(row: StepResult) -> None:
        held.append(row.id)
        if row.id == "second":
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        _checks(
            tmp_path,
            _step("print(1)", "first"),
            _step("print(2)", "second"),
            _step(f"open({str(late)!r}, 'w')", "third"),
            on_result=stop,
        )
    assert held == ["first", "second"] and not late.exists()


def test_a_process_that_a_signal_ended_ran(tmp_path: Path) -> None:
    (row,) = _checks(tmp_path, _step("import os, signal; os.kill(os.getpid(), signal.SIGHUP)"))
    assert (row.passed, row.exit_code, row.ran) == (False, -1, True)


def test_run_checks_refuses_one_string_for_a_sequence(tmp_path: Path) -> None:
    """One string is a sequence of its characters: it would run `sh -lc e`, or hide nothing."""
    with pytest.raises(TypeError, match="not one string"):
        _checks(tmp_path, _step("print(1)"), bootstrap="echo hi")
    with pytest.raises(TypeError, match="not one string"):
        _checks(tmp_path, _step("print(1)"), secrets="opaque-value-1")


def test_describe_gives_the_detail_of_a_failed_process_only(tmp_path: Path) -> None:
    calls: list[tuple[str, str]] = []

    def describe(err: str, out: str) -> str:
        calls.append((err.strip(), out.strip()))
        return err.strip().upper()

    failing = "import sys; print('collected'); print('assert 1 == 2', file=sys.stderr); sys.exit(1)"
    results = _checks(
        tmp_path,
        _step("print('fine')", "green"),
        _step(failing, "red"),
        _step("import sys; sys.exit(5)", "silent"),
        _step("import time; time.sleep(30)", "slow", timeout=1),
        describe=describe,
    )
    assert [(r.id, r.detail) for r in results] == [
        ("green", ""),
        ("red", "ASSERT 1 == 2"),
        # With no text from the caller, the exit code is the detail.
        ("silent", "exited with code 5"),
        # The runner stopped the process: it says so itself.
        ("slow", "timed out after 1 s (check timeout)"),
    ]
    assert calls == [("assert 1 == 2", "collected"), ("", "")]
    # A failed bootstrap asks the caller too.
    (boot,) = _checks(tmp_path, bootstrap=["echo broken >&2; exit 1"], describe=describe)
    assert (boot.detail, calls[-1]) == ("BROKEN", ("broken", ""))
    # With no text from the caller, the exit code is the detail of a bootstrap too.
    (quiet,) = _checks(tmp_path, bootstrap=["exit 3"], describe=describe)
    assert quiet.detail == "bootstrap exited with code 3"
    # The runner stopped the bootstrap: it does not ask the caller.
    asked = len(calls)
    (capped,) = _checks(
        tmp_path, bootstrap=["sleep 30"], bootstrap_cap_seconds=0.5, describe=describe
    )
    assert capped.timeout_kind == "overall" and len(calls) == asked
    # A process that could not start has the text of the system as its error output.
    (missing,) = _checks(tmp_path, Step("missing", ("/no/such/program",), 5), describe=describe)
    assert missing.exit_code == 127 and "NO SUCH FILE" in missing.detail


def test_run_cli_refuses_an_empty_cell_and_a_cell_it_cannot_run(tmp_path: Path) -> None:
    # The id `smoke` maps only to the platform smoke cells, so this check is `gate`.
    service_check = _py("print(1)", "gate", needs=["code", "running_service"])
    code, out, res = _delivery(tmp_path, [service_check], "run", "local.pre")
    assert code == 1 and res["passed"] is False
    assert "the manifest has no check for local.pre" in out, "an empty cell is red"

    code, out, _ = _delivery(tmp_path, [service_check], "run", "preview.post")
    assert code == 1 and "checks a running service: give --app-url" in out
    code, out, res = _delivery(
        tmp_path,
        [
            _py(
                "import os; print(os.environ['APP_URL'])",
                "gate",
                needs=["code", "running_service"],
                required_env=["APP_URL"],
            )
        ],
        "run",
        "preview.post",
        "--app-url",
        "http://127.0.0.1:9",
    )
    assert code == 0, out
    assert res["checks"][1]["stdout_tail"].strip() == "http://127.0.0.1:9"  # type: ignore[index]

    code, out, _ = _delivery(tmp_path, [service_check], "run", "staging.operation")
    assert code == 1 and "belongs to the platform" in out
    code, out, _ = _delivery(tmp_path, [service_check], "run", "nowhere.pre")
    assert code == 1 and "unknown cell 'nowhere.pre'" in out


def test_check_hooks_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(ValueError, match="forbidden"):
        RuntimeHooksManifest(
            service="s",
            required_env=("DATABASE_URL",),
            checks=(CheckRow(id="smoke", argv=("echo", "ok")),),
        )

    mfile = tmp_path / "hooks.json"
    mfile.write_text(
        RuntimeHooksManifest(
            service="cli-demo",
            checks=(
                CheckRow(id="smoke", argv=("true",), needs=("running_service",)),
                CheckRow(
                    id="scheduled_audit",
                    argv=("true",),
                    needs=("running_service",),
                    cells={
                        "remove": {
                            "preview.post": {"reason": "schedule only"},
                            "staging.post": {"reason": "schedule only"},
                            "prod.post": {"reason": "schedule only"},
                        }
                    },
                ),
            ),
        ).to_json(),
        encoding="utf-8",
    )
    capsys.readouterr()
    assert _run_delivery_cli(monkeypatch, ["check-hooks", str(mfile)]) == 0
    parsed = json.loads(capsys.readouterr().out)["checks"]
    assert "staging.operation" in parsed["smoke"]
    assert parsed["scheduled_audit"] == ["scheduled_audit"]
    assert _run_delivery_cli(monkeypatch, ["check-hooks", str(tmp_path / "missing.json")]) == 1
    capsys.readouterr()


_INHERIT_ONLY = {"schema_version": 3, "service": "demo/app", "inherit": "sdk"}


def test_a_manifest_inherits_the_default_checks_with_one_line() -> None:
    """`inherit: "sdk"` (#324): the default checks of the SDK fill the six train cells. A check
    of the App with the id of a default check replaces it; each other check of the App follows."""
    only_line = RuntimeHooksManifest.from_dict(_INHERIT_ONLY)
    assert only_line.inherit == "sdk"
    assert [c.id for c in only_line.checks] == ["smoke", "health"]
    cells = {c.id: c.resolve_cells() for c in only_line.checks}
    assert cells["smoke"] == ("staging.operation", "prod.operation")
    assert cells["health"] == ("preview.post", "staging.post", "prod.post", "scheduled_audit")
    lines = {c.id: " ".join(c.argv) for c in only_line.checks}
    for line in lines.values():
        assert "python3 -m infra2_sdk.delivery poll" in line and "/api/health" in line
    # The smoke waits for the release of the deploy; the check after it reads the health only.
    assert "--expected-version" in lines["smoke"] and "--expected-version" not in lines["health"]
    assert not any(c.writes for c in only_line.checks), "a default check runs in prod"
    for check in only_line.checks:
        poll_seconds = float(lines[check.id].split("--timeout-seconds ")[1].split()[0])
        assert poll_seconds < check.timeout_seconds, "the poll ends before the runner stops it"

    unit = {"id": "unit", "argv": ["true"]}
    own_smoke = {"id": "smoke", "argv": ["true"], "needs": ["running_service"]}
    merged = RuntimeHooksManifest.from_dict({**_INHERIT_ONLY, "checks": [unit, own_smoke]})
    assert [c.id for c in merged.checks] == ["health", "unit", "smoke"]
    assert merged.checks[2].argv == ("true",), "the check of the App replaces the default"
    typed = RuntimeHooksManifest(
        service="demo/app", inherit="sdk", checks=(CheckRow(id="unit", argv=("true",)),)
    )
    assert [c.id for c in typed.checks] == ["smoke", "health", "unit"]
    # The id is compared as the check keeps it: without spaces at the ends.
    spaced = RuntimeHooksManifest.from_dict(
        {**_INHERIT_ONLY, "checks": [{**own_smoke, "id": " smoke "}]}
    )
    assert [c.id for c in spaced.checks] == ["health", "smoke"]

    # A manifest that is read again gets no second copy: infra2 builds the model from its dump.
    for again in (merged.to_dict(), merged.model_dump(), json.loads(merged.to_json())):
        assert RuntimeHooksManifest.from_dict(again) == merged
    with pytest.raises(ValueError):
        RuntimeHooksManifest.from_dict({**_INHERIT_ONLY, "inherit": "platform"})
    with pytest.raises(ValueError):
        RuntimeHooksManifest.from_dict({**_INHERIT_ONLY, "inherit": True})


def test_without_the_inherit_line_an_empty_cell_still_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The default checks come only with the explicit line, and only for the train cells."""
    unit = {"id": "unit", "argv": ["true"]}
    mfile = tmp_path / "hooks.json"
    mfile.write_text(
        json.dumps({"schema_version": 3, "service": "demo/app", "checks": [unit]}), "utf-8"
    )
    capsys.readouterr()
    assert _run_delivery_cli(monkeypatch, ["check-hooks", str(mfile), "--strict-train"]) == 1
    err = capsys.readouterr().err
    # The error of each empty cell names the one line that fills it.
    assert (
        "cell 'staging.operation' has no check: declare a check with id='smoke' and "
        """needs=['running_service'], or set "inherit": "sdk\"""" in err
    )
    assert """cell 'scheduled_audit' has no check: declare one, or set "inherit": "sdk\"""" in err
    assert _run_delivery_cli(monkeypatch, ["check-hooks", str(mfile)]) == 0
    assert json.loads(capsys.readouterr().out)["inherited"] == []
    with pytest.raises(ValueError):
        RuntimeHooksManifest.from_dict({"schema_version": 3, "service": "demo/app"})
    with pytest.raises(ValueError, match="at least one check"):
        RuntimeHooksManifest.from_dict({"schema_version": 3, "service": "demo/app", "checks": []})

    mfile.write_text(json.dumps({**_INHERIT_ONLY, "checks": [unit]}), "utf-8")
    assert _run_delivery_cli(monkeypatch, ["check-hooks", str(mfile), "--strict-train"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["inherited"] == ["smoke", "health"]
    assert set(shown["checks"]) == {"smoke", "health", "unit"}

    # A manifest with the line that turns its smoke off: the error does not ask for the line.
    smoke_off = {"id": "smoke", "argv": ["true"], "off": {"reason": "test"}}
    mfile.write_text(json.dumps({**_INHERIT_ONLY, "checks": [smoke_off]}), "utf-8")
    assert _run_delivery_cli(monkeypatch, ["check-hooks", str(mfile), "--strict-train"]) == 1
    err = capsys.readouterr().err
    assert "cell 'staging.operation' has no check: declare a check with id='smoke'" in err
    assert "inherit" not in err

    # A cell of the repository pipeline has no default check: the rule of `run` stays.
    code, out, res = _delivery(tmp_path, [], "run", "ci.pre", inherit="sdk")
    assert code == 1 and res["passed"] is False
    assert "the manifest has no check for ci.pre" in out


def test_the_default_checks_poll_api_health_of_the_app(tmp_path: Path) -> None:
    """The two default checks as a runner starts them: their argv, with `APP_URL` and the
    release of the deploy (`APP_VERSION_REF`)."""
    paths: list[str] = []
    answer = json.dumps({"ok": True, "status": "healthy", "version": "v1.2.3"}).encode()

    class _App(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            # The request line as sent: `self.path` has `//` reduced to `/`.
            paths.append(self.requestline.split()[1])
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(answer)))
            self.end_headers()
            self.wfile.write(answer)

        def log_message(self, *_a: object) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _App)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_port}"
    # `python3` of a check is the interpreter that holds the SDK, as in the venv of a runner.
    env = {"PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"}
    rows = {c.id: list(c.argv) for c in RuntimeHooksManifest.from_dict(_INHERIT_ONLY).checks}

    def _row(row_id: str, **given: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            rows[row_id], env={**env, **given}, capture_output=True, text=True, timeout=60
        )

    try:
        smoke = _row("smoke", APP_URL=f"{url}/", APP_VERSION_REF="v1.2.3")
        assert smoke.returncode == 0, (smoke.stdout, smoke.stderr)
        assert json.loads(smoke.stdout)["observed_version"] == "v1.2.3"
        health = _row("health", APP_URL=url)
        assert health.returncode == 0, (health.stdout, health.stderr)
        assert paths == ["/api/health", "/api/health"], "also when APP_URL ends in a slash"

        # A smoke that names no release checks no release: it stops, it does not pass.
        no_release = _row("smoke", APP_URL=url)
        assert no_release.returncode != 0 and "APP_VERSION_REF is not set" in no_release.stderr
        for row_id in rows:
            no_url = _row(row_id, APP_VERSION_REF="v1.2.3")
            assert no_url.returncode != 0 and "APP_URL is not set" in no_url.stderr, row_id
        assert len(paths) == 2, "a check that stops sends no request"

        # Through the pipeline of the SDK: a manifest of the one line has a check after a deploy.
        code, out, res = _delivery(
            tmp_path, [], "run", "preview.post", "--app-url", url, env=env, inherit="sdk"
        )
        assert code == 0, out
        assert [c["id"] for c in res["checks"]] == ["hooks", "health"]  # type: ignore[index]
    finally:
        srv.shutdown()
        srv.server_close()


def test_poll_cli_rejects_html_empty_unhealthy_and_scrubs_secrets(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state: dict[str, Any] = {"responses": []}

    class _HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            code, ctype, body = state["responses"].pop(0)
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_a: object) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _HealthHandler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{srv.server_port}/api/health"
    try:
        # 503 -> 200 ok=false -> version mismatch -> 200 healthy with expected version passes.
        state["responses"] = [
            (503, "application/json", b'{"status":"not_ready"}'),
            (200, "application/json", json.dumps({"ok": False, "version": "abcdef1234"}).encode()),
            (200, "application/json", json.dumps({"ok": True, "version": "9999999"}).encode()),
            (200, "application/json", json.dumps({"ok": True, "version": "abcdef1234"}).encode()),
        ]
        capsys.readouterr()
        rc_ok = _run_delivery_cli(
            monkeypatch,
            [
                "poll",
                "--url",
                url,
                "--expected-version",
                "abcdef1234",
                "--timeout-seconds",
                "2.0",
                "--interval-seconds",
                "0.02",
            ],
        )
        assert rc_ok == 0
        assert json.loads(capsys.readouterr().out)["ok"] is True

        # Exact version rejects prefixes, while --expected-sha allows hex prefixes.
        state["responses"] = [
            (
                200,
                "application/json",
                json.dumps({"ok": True, "version": "abcdef1234", "git_sha": "abcdef1234"}).encode(),
            )
        ] * 8
        assert (
            _run_delivery_cli(
                monkeypatch,
                [
                    "poll",
                    "--url",
                    url,
                    "--expected-version",
                    "abcdef1",
                    "--timeout-seconds",
                    "0.06",
                    "--interval-seconds",
                    "0.02",
                ],
            )
            == 1
        )
        capsys.readouterr()
        assert (
            _run_delivery_cli(
                monkeypatch,
                [
                    "poll",
                    "--url",
                    url,
                    "--expected-sha",
                    "abcdef1",
                    "--timeout-seconds",
                    "0.5",
                    "--interval-seconds",
                    "0.02",
                ],
            )
            == 0
        )
        capsys.readouterr()
        assert (
            _run_delivery_cli(
                monkeypatch,
                ["poll", "--url", url, "--expected-sha", "tag-v1"],
            )
            == 1
        )
        assert "7-64 char hex string" in capsys.readouterr().err

        # Reject 200 HTML SSO login page, empty JSON {}, unhealthy, and degraded status.
        for bad_body, bad_ctype in (
            (b"<html><body>SSO Login</body></html>", "text/html"),
            (b"{}", "application/json"),
            (b'{"status":"unhealthy"}', "application/json"),
            (b'{"status":"degraded"}', "application/json"),
            (b'{"ok":true,"status":"degraded"}', "application/json"),
        ):
            state["responses"] = [(200, bad_ctype, bad_body)] * 20
            rc_bad = _run_delivery_cli(
                monkeypatch,
                [
                    "poll",
                    "--url",
                    url,
                    "--timeout-seconds",
                    "0.06",
                    "--interval-seconds",
                    "0.02",
                ],
            )
            bad_out = capsys.readouterr().out
            assert rc_bad == 1, f"expected fail for {bad_body!r}, got {bad_out}"
            parsed_bad = json.loads(bad_out)
            assert parsed_bad["ok"] is False
            if b"degraded" in bad_body:
                assert parsed_bad["detail"] == "status=degraded"

        # Scrubs leaked bearer secret in URL/error output.
        monkeypatch.setenv("API_SECRET_TOKEN", "sk-poll-secret-777")
        rc_err = _run_delivery_cli(
            monkeypatch,
            [
                "poll",
                "--url",
                "http://127.0.0.1:1/health?token=sk-poll-secret-777",
                "--timeout-seconds",
                "0.05",
                "--interval-seconds",
                "0.02",
            ],
        )
        cap_err = capsys.readouterr()
        assert rc_err == 1
        assert "sk-poll-secret-777" not in cap_err.out + cap_err.err
    finally:
        srv.shutdown()
        srv.server_close()


def test_poll_cli_handles_429_retry_after_and_exhaustion(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state: dict[str, Any] = {"responses": []}

    class _RateLimitHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            code, headers, body = state["responses"].pop(0)
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_a: object) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _RateLimitHandler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{srv.server_port}/api/health"
    try:
        # 429 with numeric Retry-After, then 429 without header (jittered backoff), then 200 ok.
        state["responses"] = [
            (429, {"Retry-After": "0.02"}, b'{"error":"rate_limited"}'),
            (429, {}, b'{"error":"rate_limited"}'),
            (200, {}, b'{"ok":true,"status":"healthy"}'),
        ]
        capsys.readouterr()
        rc_ok = _run_delivery_cli(
            monkeypatch,
            ["poll", "--url", url, "--timeout-seconds", "2.0", "--interval-seconds", "0.02"],
        )
        assert rc_ok == 0
        ok_out = json.loads(capsys.readouterr().out)
        assert ok_out["ok"] is True and ok_out["attempts"] == 3

        # Continuous 429 exhausts timeout and reports status_code=429.
        state["responses"] = [(429, {"Retry-After": "0.02"}, b'{"error":"rate_limited"}')] * 30
        rc_exhaust = _run_delivery_cli(
            monkeypatch,
            ["poll", "--url", url, "--timeout-seconds", "0.08", "--interval-seconds", "0.02"],
        )
        assert rc_exhaust == 1
        exhaust_out = json.loads(capsys.readouterr().out)
        assert exhaust_out["ok"] is False
        assert exhaust_out["status_code"] == 429
        assert exhaust_out["detail"] == "HTTP 429"
    finally:
        srv.shutdown()
        srv.server_close()


def test_schema_gate_cli_scoping_alembic_and_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    assert _run_delivery_cli(monkeypatch, ["check-schema", "--database-url", ""]) == 3
    capsys.readouterr()

    canary_dir = Path(__file__).resolve().parents[1] / "canary" / "todo"
    monkeypatch.syspath_prepend(str(canary_dir))
    from canary_schema import (  # type: ignore[import-not-found]
        CANARY_CAPABILITY_ENUM_NAME,
        CANARY_CAPABILITY_LABELS,
    )

    state = {"enum_labels": list(CANARY_CAPABILITY_LABELS), "alembic_rev": "rev-1"}

    class _FakeCur(AbstractContextManager["_FakeCur"]):
        def __init__(self) -> None:
            self._rows: list[tuple[Any, ...]] = []

        def __exit__(self, *args: object) -> bool:
            return False

        def execute(self, sql: str) -> None:
            pg_deparsed = state.get("pg_deparsed")
            if pg_deparsed and sql.startswith("ALTER TABLE") and "CHECK (" in sql:
                raw_expr = sql.split("CHECK (", 1)[1].rsplit(")", 1)[0]
                self._last_check_raw = raw_expr
                self._rows = []
            elif pg_deparsed and "pg_get_constraintdef" in sql:
                val = pg_deparsed.get(getattr(self, "_last_check_raw", ""))
                self._rows = [(val,)] if val else []
            elif "pg_enum" in sql:
                self._rows = [
                    ("public", CANARY_CAPABILITY_ENUM_NAME, lbl, False)
                    for lbl in state["enum_labels"]
                ]
            elif "pg_class" in sql and "format_type" in sql:
                self._rows = [
                    ("public", "todos", "id", "integer", True, False),
                    ("public", "todos", "title", "text", True, False),
                    ("public", "todos", "completed", "boolean", False, False),
                    ("public", "todos", "capability", CANARY_CAPABILITY_ENUM_NAME, False, False),
                    ("public", "todos", "created_at", "timestamp with time zone", False, False),
                    ("other_app", "unrelated", "id", "integer", True, False),
                ]
            elif "to_regclass" in sql:
                self._rows = [("public.alembic_version",)]
            elif "alembic_version" in sql:
                self._rows = [(state["alembic_rev"],)]
            elif "type_closure" in sql:
                self._rows = [("public", CANARY_CAPABILITY_ENUM_NAME, "public", "todos")]
            else:
                self._rows = [(1,)]

        def fetchall(self) -> list[tuple[Any, ...]]:
            return list(self._rows)

        def fetchone(self) -> tuple[Any, ...]:
            return self._rows[0]

    class _FakeConn(AbstractContextManager["_FakeConn"]):
        def __exit__(self, *args: object) -> bool:
            return False

        def cursor(self) -> _FakeCur:
            return _FakeCur()

    monkeypatch.setattr(psycopg, "connect", lambda *_a, **_k: _FakeConn())

    rc_ok = _run_delivery_cli(
        monkeypatch,
        [
            "check-schema",
            "--database-url",
            "postgresql://u:p@127.0.0.1:5432/db",
            "--metadata",
            "canary_schema:METADATA",
            "--json",
        ],
    )
    assert rc_ok == 0
    parsed_json = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert parsed_json["rollback_class"] == "A" and parsed_json["dropped_tables"] == []

    # Missing enum label in DB -> exact EXIT_BLOCKED (1).
    state["enum_labels"] = ["general"]
    rc_blocked = _run_delivery_cli(
        monkeypatch,
        [
            "check-schema",
            "--database-url",
            "postgresql://u:p@127.0.0.1:5432/db",
            "--metadata",
            "canary_schema:METADATA",
        ],
    )
    assert rc_blocked == 1
    state["enum_labels"] = list(CANARY_CAPABILITY_LABELS)
    capsys.readouterr()

    # Pending Alembic head -> EXIT_BLOCKED (1) with migrations_pending in JSON.
    from types import ModuleType

    alembic_pkg = ModuleType("alembic")
    alembic_cfg = ModuleType("alembic.config")
    alembic_cfg.Config = lambda _p: object()  # type: ignore[attr-defined]
    alembic_script = ModuleType("alembic.script")
    _sd = type(
        "_SD",
        (),
        {
            "from_config": staticmethod(
                lambda _c: type("_S", (), {"get_heads": lambda self: ["rev-2"]})()
            )
        },
    )
    alembic_script.ScriptDirectory = _sd  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "alembic", alembic_pkg)
    monkeypatch.setitem(sys.modules, "alembic.config", alembic_cfg)
    monkeypatch.setitem(sys.modules, "alembic.script", alembic_script)
    alembic_ini = tmp_path / "alembic.ini"
    alembic_ini.write_text("[alembic]\n", encoding="utf-8")
    rc_pending = _run_delivery_cli(
        monkeypatch,
        [
            "check-schema",
            "--database-url",
            "postgresql://u:p@127.0.0.1:5432/db",
            "--alembic-config",
            str(alembic_ini),
            "--target-supports-start-schema",
            "--json",
        ],
    )
    assert rc_pending == 0
    pending_out = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert pending_out["migrations_pending"] is True and pending_out["rollback_class"] == "A"

    # Driver connection error returns EXIT_NOT_EVALUATED (3) and scrubs DSN password from stderr.
    monkeypatch.setattr(
        psycopg,
        "connect",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("auth fail pg-cli-secret-99")),
    )
    rc_err = _run_delivery_cli(
        monkeypatch,
        [
            "check-schema",
            "--database-url",
            "postgresql://u:pg-cli-secret-99@127.0.0.1:5432/db",
            "--metadata",
            "canary_schema:METADATA",
        ],
    )
    assert rc_err == 3
    err_cap = capsys.readouterr()
    assert "pg-cli-secret-99" not in err_cap.err + err_cap.out


_GATE_META_MODULE = """
from dataclasses import dataclass


@dataclass(frozen=True)
class _Type:
    name: str
    enums: tuple = ()
    native_enum: bool = False


@dataclass(frozen=True)
class _Col:
    name: str
    type: _Type


@dataclass(frozen=True)
class _Table:
    name: str
    columns: tuple
    schema: str | None = None


@dataclass(frozen=True)
class _Meta:
    tables: dict


METADATA = _Meta(
    tables={
        "todos": _Table(
            "todos",
            (
                _Col("id", _Type("integer")),
                _Col("title", _Type("text")),
                _Col("done", _Type("boolean")),
                _Col("kind", _Type("todo_kind", ("a", "b"), True)),
            ),
        )
    }
)
_AUDIT = _Table("audit", (_Col("id", _Type("integer")),), schema="app")
TWO_SCHEMAS = _Meta(tables={**METADATA.tables, "app.audit": _AUDIT})
APP_ONLY = _Meta(tables={"app.audit": _AUDIT})
"""

_GATE_URL = "postgresql://u:p@127.0.0.1:5432/db"
_GATE_META = ["--metadata", "gate_meta:METADATA"]
#: A database row of one column: schema, table, column, type, needs a value, extension table.
_TODOS = [
    ("public", "todos", "id", "integer", False, False),
    ("public", "todos", "title", "text", True, False),
    ("public", "todos", "done", "boolean", False, False),
    ("public", "todos", "kind", "todo_kind", False, False),
]


def _install_gate_fakes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, state: dict[str, Any]
) -> str:
    """Install a fake database and a fake Alembic; return the Alembic configuration path."""
    from types import ModuleType

    (tmp_path / "gate_meta.py").write_text(_GATE_META_MODULE, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))

    class _Cur(AbstractContextManager["_Cur"]):
        def __init__(self) -> None:
            self._rows: list[tuple[Any, ...]] = []

        def __exit__(self, *args: object) -> bool:
            return False

        def execute(self, sql: str) -> None:
            pg_deparsed = state.get("pg_deparsed")
            if pg_deparsed and sql.startswith("ALTER TABLE") and "CHECK (" in sql:
                raw_expr = sql.split("CHECK (", 1)[1].rsplit(")", 1)[0]
                self._last_check_raw = raw_expr
                self._rows = []
            elif pg_deparsed and "pg_get_constraintdef" in sql:
                val = pg_deparsed.get(getattr(self, "_last_check_raw", ""))
                self._rows = [(val,)] if val else []
            elif "pg_enum" in sql:
                self._rows = [
                    (schema, name, label, (schema, name) in state["extension_enums"])
                    for (schema, name), labels in state["enums"].items()
                    for label in labels
                ]
            elif "format_type" in sql:
                self._rows = list(state["columns"])
            elif "to_regclass" in sql:
                self._rows = [("public.alembic_version",)]
            elif "alembic_version" in sql:
                self._rows = [(state["rev"],)]
            else:
                self._rows = [(1,)]

        def fetchall(self) -> list[tuple[Any, ...]]:
            return list(self._rows)

        def fetchone(self) -> tuple[Any, ...]:
            return self._rows[0]

    class _Conn(AbstractContextManager["_Conn"]):
        def __exit__(self, *args: object) -> bool:
            return False

        def cursor(self) -> _Cur:
            return _Cur()

        def rollback(self) -> None:
            return None

        def close(self) -> None:
            return None

    def _connect(*_args: object, **_kwargs: object) -> _Conn:
        state["connects"] += 1
        return _Conn()

    monkeypatch.setattr(psycopg, "connect", _connect)

    alembic_cfg = ModuleType("alembic.config")
    alembic_cfg.Config = lambda _path: object()  # type: ignore[attr-defined]
    alembic_script = ModuleType("alembic.script")
    script_dir = type(
        "_ScriptDirectory",
        (),
        {
            "from_config": staticmethod(
                lambda _cfg: type("_Script", (), {"get_heads": lambda self: state["heads"]})()
            )
        },
    )
    alembic_script.ScriptDirectory = script_dir  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "alembic", ModuleType("alembic"))
    monkeypatch.setitem(sys.modules, "alembic.config", alembic_cfg)
    monkeypatch.setitem(sys.modules, "alembic.script", alembic_script)
    alembic_ini = tmp_path / "alembic.ini"
    alembic_ini.write_text("[alembic]\n", encoding="utf-8")
    return str(alembic_ini)


#: One difference between the database and the code, as a change of the fake database.
_EXTRA_TABLE = {"columns": [*_TODOS, ("public", "legacy", "id", "integer", False, False)]}
_EXTENSION_TABLE = {
    "columns": [*_TODOS, ("public", "spatial_ref_sys", "srid", "integer", True, True)]
}
_EXTRA_OPTIONAL_COLUMN = {"columns": [*_TODOS, ("public", "todos", "note", "text", False, False)]}
_EXTRA_REQUIRED_COLUMN = {"columns": [*_TODOS, ("public", "todos", "owner", "text", True, False)]}
_MISSING_COLUMN = {"columns": [row for row in _TODOS if row[2] != "title"]}
_EXTENSION_TABLE_MISSING_COLUMN = {
    "columns": [(*row[:5], True) for row in _TODOS if row[2] != "title"]
}
_MISSING_TABLE: dict[str, Any] = {"columns": []}
_MISSING_LABEL = {"enums": {("public", "todo_kind"): ["a"]}}
_MISSING_ENUM_TYPE: dict[str, Any] = {"enums": {}}
_EXTRA_LABEL = {"enums": {("public", "todo_kind"): ["a", "b", "c"]}}
_EXTRA_ENUM_TYPE = {"enums": {("public", "todo_kind"): ["a", "b"], ("public", "old_kind"): ["x"]}}
_EXTENSION_ENUM_TYPE = {**_EXTRA_ENUM_TYPE, "extension_enums": {("public", "old_kind")}}

#: (difference, no Alembic configuration, pending migration, no pending migration).
#: Each cell is (exit code, rollback class, a text of the blocking reason).
_PASS = (0, "A", "")
_GATE_CASES: list[tuple[str, dict[str, Any], tuple, tuple, tuple]] = [
    ("in sync", {}, _PASS, _PASS, _PASS),
    (
        "extra table",
        _EXTRA_TABLE,
        (1, "C", "public.legacy"),
        (1, "C", "public.legacy"),
        _PASS,
    ),
    ("table of an extension", _EXTENSION_TABLE, _PASS, _PASS, _PASS),
    (
        "extra column, optional",
        _EXTRA_OPTIONAL_COLUMN,
        (1, "C", "public.todos.note"),
        (1, "C", "public.todos.note"),
        _PASS,
    ),
    (
        "extra column that needs a value",
        _EXTRA_REQUIRED_COLUMN,
        (1, "C", "public.todos.owner"),
        (1, "C", "public.todos.owner"),
        (1, "A", "public.todos.owner"),
    ),
    ("missing column", _MISSING_COLUMN, _PASS, _PASS, (1, "A", "public.todos.title")),
    (
        "missing column of a declared table that an extension owns",
        _EXTENSION_TABLE_MISSING_COLUMN,
        _PASS,
        _PASS,
        (1, "A", "public.todos.title"),
    ),
    ("missing table", _MISSING_TABLE, _PASS, _PASS, (1, "A", "public.todos")),
    (
        "missing enum label",
        _MISSING_LABEL,
        (1, "A", "enum public.todo_kind"),
        _PASS,
        (1, "A", "enum public.todo_kind"),
    ),
    (
        "missing enum type",
        _MISSING_ENUM_TYPE,
        (1, "A", "enum public.todo_kind"),
        _PASS,
        (1, "A", "enum public.todo_kind"),
    ),
    (
        "extra enum label",
        _EXTRA_LABEL,
        (1, "C", "enum public.todo_kind"),
        (1, "C", "enum public.todo_kind"),
        (1, "A", "enum public.todo_kind"),
    ),
    (
        "extra enum type",
        _EXTRA_ENUM_TYPE,
        (1, "C", "enum public.old_kind"),
        (1, "C", "enum public.old_kind"),
        (1, "A", "enum public.old_kind"),
    ),
    ("enum type of an extension", _EXTENSION_ENUM_TYPE, _PASS, _PASS, _PASS),
]


@pytest.mark.parametrize(
    ("label", "difference", "unmanaged", "pending", "settled"),
    _GATE_CASES,
    ids=[case[0] for case in _GATE_CASES],
)
def test_schema_gate_decision_rules(
    label: str,
    difference: dict[str, Any],
    unmanaged: tuple[int, str, str],
    pending: tuple[int, str, str],
    settled: tuple[int, str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """One difference, three states of knowledge: exit code, rollback class and reason."""
    state: dict[str, Any] = {
        "columns": list(_TODOS),
        "enums": {("public", "todo_kind"): ["a", "b"]},
        "extension_enums": set(),
        "rev": "rev-1",
        "heads": ["rev-1"],
        "connects": 0,
        **difference,
    }
    alembic_ini = _install_gate_fakes(monkeypatch, tmp_path, state)

    def run(*extra: str) -> tuple[int, str, dict[str, Any]]:
        capsys.readouterr()
        code = _run_delivery_cli(
            monkeypatch,
            ["check-schema", "--database-url", _GATE_URL, "--json", *_GATE_META, *extra],
        )
        report = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        return code, report["rollback_class"], report

    def check(expected: tuple[int, str, str], *extra: str) -> dict[str, Any]:
        code, rollback_class, report = run(*extra)
        assert (code, rollback_class) == expected[:2], report
        reason = report["blocking_reason"]
        assert (reason == "") == (expected[2] == ""), reason
        assert expected[2] in reason, reason
        return report

    seen = [check(unmanaged)]
    state["heads"] = ["rev-2"]
    seen.append(check(pending, "--alembic-config", alembic_ini, "--target-supports-start-schema"))
    state["heads"] = ["rev-1"]
    seen.append(check(settled, "--alembic-config", alembic_ini))

    assert [report["migrations_managed"] for report in seen] == [False, True, True]
    assert [report["migrations_pending"] for report in seen] == [False, True, False]
    assert seen[0]["checked"] == ["tables", "columns", "enum_labels"]
    assert seen[1]["checked"] == ["tables", "columns", "enum_labels", "alembic_heads"]


def test_schema_gate_needs_an_input_and_honors_ignore_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state: dict[str, Any] = {
        "enums": {("public", "todo_kind"): ["a", "b"]},
        "extension_enums": set(),
        "rev": "rev-1",
        "heads": ["rev-1"],
        "connects": 0,
        **_EXTRA_TABLE,
    }
    alembic_ini = _install_gate_fakes(monkeypatch, tmp_path, state)
    base = ["check-schema", "--database-url", _GATE_URL]

    # No metadata and no Alembic configuration: nothing to compare. Exit 3, no connection.
    assert _run_delivery_cli(monkeypatch, base) == 3
    assert state["connects"] == 0
    assert "nothing to compare" in capsys.readouterr().err

    # The extra table blocks. `--ignore-table` takes it out of the comparison.
    assert _run_delivery_cli(monkeypatch, [*base, *_GATE_META, "--json"]) == 1
    capsys.readouterr()
    code = _run_delivery_cli(
        monkeypatch, [*base, *_GATE_META, "--json", "--ignore-table", "public.legacy"]
    )
    report = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert (code, report["rollback_class"], report["dropped_tables"]) == (0, "A", [])

    # A table that the code declares: `--ignore-table` removes it from the two sides.
    # The report names it in no list.
    managed = [*base, *_GATE_META, "--alembic-config", alembic_ini, "--json"]
    state["columns"] = _MISSING_COLUMN["columns"]
    assert _run_delivery_cli(monkeypatch, managed) == 1
    capsys.readouterr()
    code = _run_delivery_cli(monkeypatch, [*managed, "--ignore-table", "public.todos"])
    report = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert (code, report["new_tables"], report["additive_columns"]) == (0, [], [])

    # A name that is not SCHEMA.TABLE is an input error: exit 3.
    assert _run_delivery_cli(monkeypatch, [*base, *_GATE_META, "--ignore-table", "bad name"]) == 3
    assert "invalid table name" in capsys.readouterr().err


_AUDIT_ROW = ("app", "audit", "id", "integer", False, False)
_OLD_ROW = ("app", "old", "id", "integer", False, False)
#: (metadata, database, table to ignore, exit code, a text of the blocking reason).
#: The ignored table is equal in the code and in the database.
_IGNORE_SCOPE_CASES: list[tuple[str, dict[str, Any], str, int, str]] = [
    # The only declared table is ignored: an unknown table of its schema still blocks.
    ("METADATA", _EXTRA_TABLE, "public.todos", 1, "public.legacy"),
    # The only declared table of schema `app` is ignored: `app` stays in the comparison.
    (
        "TWO_SCHEMAS",
        {
            "columns": [*_TODOS, _AUDIT_ROW, _OLD_ROW],
            "enums": {("public", "todo_kind"): ["a", "b"], ("app", "e"): ["x"]},
        },
        "app.audit",
        1,
        "app.old",
    ),
    # No declared table stays: a schema that the code does not use does not enter.
    ("APP_ONLY", {"columns": [_AUDIT_ROW], "enums": {("other", "e"): ["x"]}}, "app.audit", 0, ""),
]


@pytest.mark.parametrize(
    ("metadata", "database", "ignored", "exit_code", "reason"),
    _IGNORE_SCOPE_CASES,
    ids=[case[0] for case in _IGNORE_SCOPE_CASES],
)
def test_schema_gate_ignore_table_keeps_the_scope(
    metadata: str,
    database: dict[str, Any],
    ignored: str,
    exit_code: int,
    reason: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`--ignore-table` on a table that is in sync changes no line of the report."""
    state: dict[str, Any] = {
        "enums": {("public", "todo_kind"): ["a", "b"]},
        "extension_enums": set(),
        "rev": "rev-1",
        "heads": ["rev-1"],
        "connects": 0,
        **database,
    }
    alembic_ini = _install_gate_fakes(monkeypatch, tmp_path, state)
    base = ["check-schema", "--database-url", _GATE_URL, "--json", "--metadata"]

    def run(*extra: str) -> tuple[int, dict[str, Any]]:
        capsys.readouterr()
        code = _run_delivery_cli(monkeypatch, [*base, f"gate_meta:{metadata}", *extra])
        return code, json.loads(capsys.readouterr().out.strip().splitlines()[-1])

    for state["heads"], managed in (
        (["rev-1"], ()),
        (["rev-2"], ("--alembic-config", alembic_ini)),
        (["rev-1"], ("--alembic-config", alembic_ini)),
    ):
        plain = run(*managed)
        assert run(*managed, "--ignore-table", ignored) == plain
        if not managed:
            assert plain[0] == exit_code, plain[1]
            assert (plain[1]["blocking_reason"] == "") == (reason == "")
            assert reason in plain[1]["blocking_reason"]


def test_doctor_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    capsys.readouterr()
    rc_ok = _run_delivery_cli(
        monkeypatch,
        [
            "doctor",
            "--cwd",
            str(repo_root),
            "--env-manifest",
            "canary/todo/env.manifest.json",
            "--hooks-manifest",
            "canary/todo/runtime-hooks.manifest.json",
            "--json",
        ],
    )
    assert rc_ok == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is True
    assert {c["id"] for c in payload["checks"]} == {
        "env_manifest",
        "hooks_manifest",
        "hooks_train_slots",
        "hooks_budgets",
        "hooks_scripts",
    }

    # Missing smoke id, retired env var, budget overflow, and missing script are all caught.
    (tmp_path / "env.manifest.json").write_text(
        json.dumps(
            {
                "contract_version": 3,
                "source": "demo/app",
                "fields": [{"field": "app_env", "env": "APP_ENV", "required": False}],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "runtime-hooks.manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 3,
                "service": "demo/app",
                "checks": [
                    {
                        "id": "health_check",
                        "argv": ["python3", "missing_gate.py"],
                        "needs": ["code", "running_service"],
                        "timeout_seconds": 9999,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    assert _run_delivery_cli(monkeypatch, ["doctor", "--cwd", str(tmp_path), "--json"]) == 1
    bad = json.loads(capsys.readouterr().out)
    assert bad["passed"] is False
    by_id = {c["id"]: c for c in bad["checks"]}
    assert not by_id["env_manifest"]["ok"]
    assert "retired" in by_id["env_manifest"]["detail"]
    assert not by_id["hooks_train_slots"]["ok"]
    assert "id='smoke'" in by_id["hooks_train_slots"]["detail"]
    assert not by_id["hooks_budgets"]["ok"]
    assert "max resolved cell budget" in by_id["hooks_budgets"]["detail"]
    assert not by_id["hooks_scripts"]["ok"]
    assert "missing_gate.py" in by_id["hooks_scripts"]["detail"]

    # check-hooks --strict-train fails when any train slot is empty.
    assert (
        _run_delivery_cli(
            monkeypatch,
            ["check-hooks", str(tmp_path / "runtime-hooks.manifest.json"), "--strict-train"],
        )
        == 1
    )
    assert "id='smoke'" in capsys.readouterr().err


def test_explicit_cells_list_and_deprecated_phantom_cell_stripping() -> None:
    # Explicit cells list resolves directly in stages.yaml order.
    explicit = CheckRow(id="unit", argv=("true",), needs=("code",), cells=["ci.pre", "local.pre"])
    assert explicit.resolve_cells() == ("local.pre", "ci.pre")

    # Explicit list rejects retired phantom cells, and CheckRow(cells={...}) also fails closed.
    with pytest.raises(ValueError, match="unknown cells"):
        CheckRow(id="unit", argv=("true",), cells=["ci.pre", "local.post"])
    with pytest.raises(ValueError, match="unknown cells"):
        CheckRow(
            id="unit",
            argv=("true",),
            needs=("code",),
            cells={"remove": {"local.post": {"reason": "retired phantom cell"}}},
        )

    # Smoke check with explicit *.operation cells is allowed.
    explicit_smoke = CheckRow(
        id="smoke",
        argv=("true",),
        needs=("running_service",),
        cells=["prod.operation", "staging.operation"],
    )
    assert explicit_smoke.resolve_cells() == (
        "staging.operation",
        "prod.operation",
    )

    # Explicit empty list fails closed in RuntimeHooksManifest.
    with pytest.raises(ValueError, match="resolves to no delivery cells"):
        RuntimeHooksManifest(
            service="demo",
            checks=(CheckRow(id="unit", argv=("true",), cells=[]),),
        )

    # Explicit list enforces unknown cells, platform ownership, writes in prod, and capabilities.
    with pytest.raises(ValueError, match="unknown cells"):
        CheckRow(id="unit", argv=("true",), cells=["nowhere.pre"]).resolve_cells()
    with pytest.raises(ValueError, match="platform-owned"):
        CheckRow(id="unit", argv=("true",), cells=["staging.pre"]).resolve_cells()
    with pytest.raises(ValueError, match="writes=True and cannot run in prod"):
        CheckRow(
            id="mutator",
            argv=("true",),
            needs=("code", "running_service"),
            writes=True,
            cells=["prod.post"],
        ).resolve_cells()
    with pytest.raises(ValueError, match="lacks"):
        CheckRow(
            id="svc",
            argv=("true",),
            needs=("running_service",),
            cells=["ci.pre"],
        ).resolve_cells()


def test_runner_hook_env_prepends_active_venv_bin_to_path(tmp_path: Path) -> None:
    venv_bin = str(Path(os.path.abspath(sys.executable)).parent)
    code, out, res = _delivery(
        tmp_path,
        [
            _py(
                "import os, shutil; print(os.environ['PATH'].split(os.pathsep)[0]); "
                "print(shutil.which('python3'))",
                "venv_path",
            )
        ],
        "run",
        "ci.pre",
        env={"PATH": "/usr/bin:/bin"},
    )
    assert code == 0, out
    lines = res["checks"][1]["stdout_tail"].strip().splitlines()  # type: ignore[index]
    assert lines[0] == venv_bin
    assert Path(lines[1]).parent == Path(venv_bin)


def test_explicit_cells_retired_override_stripping_tolerant_read_and_aggregate_budgets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Explicit CheckRow.cells sequence orders by stages.yaml and validates constraints.
    ordered_row = CheckRow(
        id="gate",
        argv=("true",),
        needs=("code", "running_service"),
        cells=("prod.post", "preview.post"),
    )
    assert ordered_row.resolve_cells() == ("preview.post", "prod.post")
    assert (
        CheckRow(
            id="gate",
            argv=("true",),
            needs=("code", "running_service"),
            cells=("preview.post",),
            off={"reason": "disabled"},
        ).resolve_cells()
        == ()
    )

    for bad_kwargs in (
        {"cells": ("unknown.cell",)},
        {"cells": ("local.pre", "local.pre")},
        {"cells": ("ci.post",)},
        {"cells": ("staging.pre",)},
        {"cells": ("preview.pre",)},
        {"cells": ("preview.operation",)},
        {"writes": True, "needs": ("running_service",), "cells": ("prod.post",)},
        {"needs": ("real_llm",), "cells": ("local.pre",)},
    ):
        with pytest.raises(ValueError):
            CheckRow(id="bad", argv=("true",), **bad_kwargs)  # type: ignore[arg-type]

    # Legacy manifest/rollback tolerant mode strips retired list-form cells cleanly.
    retired_list_manifest = {
        "schema_version": 3,
        "service": "demo/app",
        "checks": [
            {
                "id": "smoke",
                "argv": ["true"],
                "needs": ["running_service"],
                "cells": ["preview.pre", "preview.operation", "staging.operation"],
            },
            {
                "id": "legacy_only",
                "argv": ["true"],
                "needs": ["code"],
                "cells": ["preview.pre"],
            },
        ],
    }
    stripped_manifest = RuntimeHooksManifest.from_dict(retired_list_manifest, strict=False)
    assert stripped_manifest.checks[0].resolve_cells() == ("staging.operation",)
    assert stripped_manifest.checks[1].off is not None
    assert stripped_manifest.checks[1].resolve_cells() == ()
    with pytest.raises(ValueError):
        RuntimeHooksManifest.from_dict(retired_list_manifest)

    # strict=False strips retired cells in dict & list forms; the default rejects both.
    retired_dict_manifest = {
        "schema_version": 3,
        "service": "demo/app",
        "checks": [
            {
                "id": "unit",
                "argv": ["true"],
                "needs": ["code"],
                "cells": {
                    "add": {"local.post": {"reason": "legacy"}},
                    "remove": {"ci.post": {"reason": "legacy"}},
                },
            }
        ],
    }
    stripped_dict = RuntimeHooksManifest.from_dict(retired_dict_manifest, strict=False)
    assert stripped_dict.checks[0].resolve_cells() == ("local.pre", "ci.pre")
    with pytest.raises(ValueError, match="unknown cells"):
        RuntimeHooksManifest.from_dict(retired_dict_manifest)
    with pytest.raises(ValueError, match="unknown cells"):
        CheckRow(
            id="unit",
            argv=("true",),
            cells={"remove": {"nowhere.cell": {"reason": "bad"}}},
        )

    # Invariant 1: a read is strict by default; `strict=False` is the read of a manifest that
    # another repository wrote with another SDK version.
    valid_manifest = RuntimeHooksManifest(
        service="demo/app",
        schema_check={"metadata": "app.db:METADATA"},
        checks=(ordered_row,),
    )
    future_payload = valid_manifest.to_dict()
    future_payload["future_attr"] = "x"
    future_payload["schema_check"]["future_attr"] = "x"
    future_payload["checks"][0]["future_attr"] = "x"
    future_file = tmp_path / "runtime-hooks.manifest.json"
    future_file.write_text(json.dumps(future_payload), encoding="utf-8")
    with pytest.raises(ValueError, match="Extra inputs"):
        RuntimeHooksManifest.from_dict(future_payload)
    with pytest.raises(ValueError, match="Extra inputs"):
        RuntimeHooksManifest.from_file(future_file)
    assert RuntimeHooksManifest.from_dict(future_payload, strict=False) == valid_manifest
    assert RuntimeHooksManifest.from_file(future_file, strict=False) == valid_manifest

    # Every CLI (`check-hooks`, `doctor`, `run`) rejects unknown fields.
    assert _run_delivery_cli(monkeypatch, ["check-hooks", str(future_file)]) == 1
    capsys.readouterr()
    (tmp_path / "env.manifest.json").write_text(
        json.dumps({"contract_version": 3, "source": "demo/app", "fields": []}),
        encoding="utf-8",
    )
    assert _run_delivery_cli(monkeypatch, ["doctor", "--cwd", str(tmp_path), "--json"]) == 1
    doc_extra = json.loads(capsys.readouterr().out)
    assert not next(c for c in doc_extra["checks"] if c["id"] == "hooks_manifest")["ok"]

    run_future = tmp_path / "run-hooks.json"
    run_future.write_text(
        json.dumps(
            {
                "schema_version": 3,
                "service": "demo/app",
                "future_attr": "x",
                "checks": [
                    {
                        "id": "unit",
                        "argv": [sys.executable, "-c", "print('ok')"],
                        "cells": ["local.pre"],
                        "timeout_seconds": 10,
                        "future_attr": "x",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    assert (
        _run_delivery_cli(
            monkeypatch, ["run", "local.pre", "--cwd", str(tmp_path), "--manifest", run_future.name]
        )
        == 1
    )
    assert "future_attr" in capsys.readouterr().err

    # Doctor per-cell aggregate budget sum check catches overflow even when each check fits alone.
    sum_overflow = {
        "schema_version": 3,
        "service": "demo/app",
        "inherit": "sdk",
        "checks": [
            {"id": "c1", "argv": ["true"], "timeout_seconds": 20, "cells": ["local.pre"]},
            {"id": "c2", "argv": ["true"], "timeout_seconds": 20, "cells": ["local.pre"]},
            {
                "id": "gate",
                "argv": ["true"],
                "needs": ["code", "running_service"],
                "timeout_seconds": 30,
                "cells": ["preview.post", "staging.post", "prod.post", "scheduled_audit"],
            },
        ],
    }
    future_file.write_text(json.dumps(sum_overflow), encoding="utf-8")
    assert _run_delivery_cli(monkeypatch, ["doctor", "--cwd", str(tmp_path), "--json"]) == 1
    sum_res = json.loads(capsys.readouterr().out)
    budgets = next(c for c in sum_res["checks"] if c["id"] == "hooks_budgets")
    assert not budgets["ok"]
    assert "aggregate timeout_seconds=40s exceeds cell budget 30s" in budgets["detail"]

    # Individual check exceeding one cell's budget (40 > 30 in local.pre) also fails.
    indiv_overflow = {
        **sum_overflow,
        "checks": [
            {
                "id": "c1",
                "argv": ["true"],
                "timeout_seconds": 40,
                "cells": ["local.pre", "ci.pre"],
            },
            sum_overflow["checks"][2],
        ],
    }
    future_file.write_text(json.dumps(indiv_overflow), encoding="utf-8")
    assert _run_delivery_cli(monkeypatch, ["doctor", "--cwd", str(tmp_path), "--json"]) == 1
    indiv_res = json.loads(capsys.readouterr().out)
    budgets2 = next(c for c in indiv_res["checks"] if c["id"] == "hooks_budgets")
    assert not budgets2["ok"]
    assert "exceeds cell 'local.pre' budget 30s" in budgets2["detail"]


def test_surface_cli_probes_components_sha_digest_status_and_heartbeats(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state: dict[str, Any] = {
        "base_calls": 0,
        "base_use_health_fallback": False,
        "mcp_status": 401,
        "base_payloads": [],
        "comp_payload": {
            "status": "healthy",
            "version": "v4.16.4",
            "git_sha": "abc1234def",
            "image_digest": "sha256:deadbeef",
        },
    }

    class _SurfaceHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/api/health":
                if state["base_use_health_fallback"]:
                    self.send_response(404)
                    self.end_headers()
                    return
                state["base_calls"] += 1
                code, body = (
                    state["base_payloads"].pop(0)
                    if state["base_payloads"]
                    else (
                        200,
                        {
                            "ok": True,
                            "status": "healthy",
                            "version": "v4.16.4",
                            "git_sha": "abc1234def",
                            "image_digest": "sha256:deadbeef",
                        },
                    )
                )
            elif self.path == "/health":
                code, body = (
                    200,
                    {"status": "healthy", "version": "v4.16.4", "git_sha": "abc1234def"},
                )
            elif self.path == "/comp/api/health":
                code, body = 200, state["comp_payload"]
            elif self.path in ("/frontend-version.json", "/custom-meta"):
                code, body = (
                    200,
                    {"version": "v4.16.4", "git_sha": "abc1234def"},
                )
            else:
                code, body = 404, {"error": "not found"}
            raw = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            code = state["mcp_status"] if self.path == "/api/mcp/" else 404
            self.send_response(code)
            self.end_headers()

        def log_message(self, *_a: object) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _SurfaceHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{srv.server_port}"
    try:
        # 503 then pass -> stdout heartbeat, --component, SHA/digest fields, and status check.
        state["base_payloads"] = [
            (503, {"status": "not_ready"}),
            (
                200,
                {
                    "ok": True,
                    "status": "healthy",
                    "version": "v4.16.4",
                    "git_sha": "abc1234def",
                    "image_digest": "sha256:deadbeef",
                },
            ),
        ]
        capsys.readouterr()
        rc_ok = _run_delivery_cli(
            monkeypatch,
            [
                "surface",
                "--url",
                base_url,
                "--component",
                f"engine={base_url}/comp",
                "--component",
                f"frontend={base_url}/frontend-version.json",
                "--component",
                f"custom={base_url}/custom-meta",
                "--expected-version",
                "v4.16.4",
                "--expected-sha",
                "abc1234",
                "--expected-digest",
                "sha256:deadbeef",
                "--expect-status",
                "POST:/api/mcp/=401",
                "--timeout-seconds",
                "2.0",
                "--interval-seconds",
                "0.02",
            ],
        )
        cap_ok = capsys.readouterr()
        assert rc_ok == 0, cap_ok.out + cap_ok.err
        lines = cap_ok.out.strip().splitlines()
        assert any("surface: attempt 1 waiting" in ln for ln in lines[:-1])
        payload_ok = json.loads(lines[-1])
        assert payload_ok["ok"] is True
        assert payload_ok["targets"]["base"]["ok"] is True
        assert payload_ok["targets"]["engine"]["ok"] is True
        assert payload_ok["targets"]["frontend"]["ok"] is True
        assert payload_ok["targets"]["frontend"]["url"].endswith("/frontend-version.json")
        assert payload_ok["targets"]["custom"]["ok"] is True
        assert payload_ok["targets"]["custom"]["url"].endswith("/custom-meta")
        assert payload_ok["status_checks"][0]["ok"] is True
        assert payload_ok["status_checks"][0]["status_code"] == 401

        # Digest-only surface check rejects component without ok/status/image_digest.
        assert (
            _run_delivery_cli(
                monkeypatch,
                [
                    "surface",
                    "--url",
                    base_url,
                    "--component",
                    f"frontend={base_url}/frontend-version.json",
                    "--expected-digest",
                    "sha256:deadbeef",
                    "--json",
                    "--timeout-seconds",
                    "0.06",
                    "--interval-seconds",
                    "0.02",
                ],
            )
            == 1
        )
        assert (
            "missing positive health indicator"
            in json.loads(capsys.readouterr().out)["targets"]["frontend"]["detail"]
        )

        # Base /health rejects JSON without ok/status even when component version JSON passes.
        state["base_payloads"] = [(200, {"version": "v4.16.4"})] * 5
        assert (
            _run_delivery_cli(
                monkeypatch,
                [
                    "surface",
                    "--url",
                    base_url,
                    "--expected-version",
                    "v4.16.4",
                    "--json",
                    "--timeout-seconds",
                    "0.06",
                    "--interval-seconds",
                    "0.02",
                ],
            )
            == 1
        )
        assert "missing positive health indicator" in json.loads(capsys.readouterr().out)["detail"]
        state["base_payloads"] = []

        # Mismatched --expected-digest fails closed.
        state["base_payloads"] = []
        rc_bad_digest = _run_delivery_cli(
            monkeypatch,
            [
                "surface",
                "--url",
                base_url,
                "--expected-digest",
                "sha256:00000000",
                "--json",
                "--timeout-seconds",
                "0.08",
                "--interval-seconds",
                "0.02",
            ],
        )
        assert rc_bad_digest == 1
        assert json.loads(capsys.readouterr().out)["ok"] is False

        # Non-hex --expected-sha fails closed immediately.
        assert (
            _run_delivery_cli(
                monkeypatch,
                ["surface", "--url", base_url, "--expected-sha", "tag-v1"],
            )
            == 1
        )
        assert "7-64 char hex string" in capsys.readouterr().err

        # /api/health 404 falls back to /health cleanly with --json.
        state["base_use_health_fallback"] = True
        rc_fb = _run_delivery_cli(
            monkeypatch,
            [
                "surface",
                "--url",
                base_url,
                "--expected-sha",
                "abc1234",
                "--json",
                "--timeout-seconds",
                "1.0",
                "--interval-seconds",
                "0.02",
            ],
        )
        fb_out = capsys.readouterr()
        assert rc_fb == 0
        fb_json = json.loads(fb_out.out)
        assert fb_json["targets"]["base"]["url"].endswith("/health")
        state["base_use_health_fallback"] = False

        # Expected HTTP status mismatch fails.
        state["base_payloads"] = []
        state["mcp_status"] = 200
        rc_bad_mcp = _run_delivery_cli(
            monkeypatch,
            [
                "surface",
                "--url",
                base_url,
                "--expect-status",
                "POST:/api/mcp/=401",
                "--json",
                "--timeout-seconds",
                "0.08",
                "--interval-seconds",
                "0.02",
            ],
        )
        assert rc_bad_mcp == 1
        assert "expected 401" in json.loads(capsys.readouterr().out)["detail"]

        # Secrets in URL/errors are redacted.
        monkeypatch.setenv("API_SECRET_TOKEN", "sk-surface-secret-888")
        rc_sec = _run_delivery_cli(
            monkeypatch,
            [
                "surface",
                "--url",
                "http://127.0.0.1:1?token=sk-surface-secret-888",
                "--json",
                "--timeout-seconds",
                "0.05",
                "--interval-seconds",
                "0.02",
            ],
        )
        sec_cap = capsys.readouterr()
        assert rc_sec == 1
        assert "sk-surface-secret-888" not in sec_cap.out + sec_cap.err
    finally:
        srv.shutdown()
        srv.server_close()


def test_check_schema_manifest_defaults_and_additive_not_null_rollback_c(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state: dict[str, Any] = {
        "columns": [_TODOS[0]],
        "enums": {},
        "extension_enums": set(),
        "rev": "rev-1",
        "heads": ["rev-2"],
        "connects": 0,
    }
    alembic_ini = _install_gate_fakes(monkeypatch, tmp_path, state)

    # Create a real SQLAlchemy-like column metadata module with nullable/server_default.
    (tmp_path / "sa_meta.py").write_text(
        "\n".join(
            [
                "from dataclasses import dataclass",
                "@dataclass(frozen=True)",
                "class _T: name: str; enums: tuple = (); native_enum: bool = False",
                "@dataclass(frozen=True)",
                "class _C:",
                "    name: str",
                "    type: _T",
                "    nullable: bool = True",
                "    server_default: object = None",
                "    primary_key: bool = False",
                "@dataclass(frozen=True)",
                "class _Tbl: name: str; columns: tuple; schema: str | None = None",
                "@dataclass(frozen=True)",
                "class _M: tables: dict",
                "_ID = _C('id', _T('integer'), False, None, True)",
                "_BAD = _C('title', _T('text'), False, None, False)",
                "_OK = _C('title', _T('text'), False, 'untitled', False)",
                "UNSAFE = _M(tables={'todos': _Tbl('todos', (_ID, _BAD))})",
                "SAFE_DEFAULT = _M(tables={'todos': _Tbl('todos', (_ID, _OK))})",
            ]
        ),
        encoding="utf-8",
    )

    manifest_path = tmp_path / "runtime-hooks.manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "schema_version": 3,
                "service": "demo/app",
                "schema_check": {
                    "metadata": "sa_meta:UNSAFE",
                    "alembic_config": Path(alembic_ini).name,
                    "ignore_tables": [],
                    "image_repository": "ghcr.io/example/demo",
                },
                "checks": [{"id": "unit", "argv": ["true"]}],
            }
        ),
        encoding="utf-8",
    )

    # --manifest reads schema_check; pending additive NOT NULL without server_default -> Class C.
    capsys.readouterr()
    rc_unsafe = _run_delivery_cli(
        monkeypatch,
        [
            "check-schema",
            "--database-url",
            _GATE_URL,
            "--manifest",
            str(manifest_path),
            "--json",
        ],
    )
    unsafe_report = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert rc_unsafe == 1
    assert unsafe_report["migrations_pending"] is True
    assert unsafe_report["rollback_class"] == "C"
    assert "non-null" in unsafe_report["blocking_reason"].lower()

    # Explicit CLI --metadata overrides manifest default; SAFE_DEFAULT -> Class A, exit 0.
    rc_safe = _run_delivery_cli(
        monkeypatch,
        [
            "check-schema",
            "--database-url",
            _GATE_URL,
            "--manifest",
            str(manifest_path),
            "--metadata",
            "sa_meta:SAFE_DEFAULT",
            "--target-supports-start-schema",
            "--json",
        ],
    )
    safe_report = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert rc_safe == 0
    assert safe_report["migrations_pending"] is True
    assert safe_report["rollback_class"] == "A"


def test_schema_gate_hooks_manifest_and_n_minus_1_not_null_column(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hooks_dir = tmp_path / "hooks_sa"
    hooks_dir.mkdir()
    state: dict[str, Any] = {
        "columns": [
            ("public", "todos", "id", "integer", False, False),
            ("public", "todos", "title", "text", True, False),
        ],
        "enums": {},
        "extension_enums": set(),
        "rev": "rev-1",
        "heads": ["rev-2"],
        "connects": 0,
    }
    alembic_ini = _install_gate_fakes(monkeypatch, hooks_dir, state)

    # Real SQLAlchemy MetaData adding a NOT NULL column without server_default or identity.
    (hooks_dir / "sa_hooks_meta.py").write_text(
        "from sqlalchemy import Column, Identity, Integer, MetaData, String, Table, text\n"
        "MD_BAD = MetaData()\n"
        "Table('todos', MD_BAD,\n"
        "    Column('id', Integer, primary_key=True),\n"
        "    Column('title', String, nullable=False),\n"
        "    Column('author', String, nullable=False),\n"
        ")\n"
        "MD_SAFE_DEFAULT = MetaData()\n"
        "Table('todos', MD_SAFE_DEFAULT,\n"
        "    Column('id', Integer, primary_key=True),\n"
        "    Column('title', String, nullable=False),\n"
        "    Column('author', String, nullable=False, server_default=text(\"'anon'\")),\n"
        ")\n"
        "MD_SAFE_IDENTITY = MetaData()\n"
        "Table('todos', MD_SAFE_IDENTITY,\n"
        "    Column('id', Integer, primary_key=True),\n"
        "    Column('title', String, nullable=False),\n"
        "    Column('seq', Integer, Identity(), nullable=False),\n"
        ")\n"
        "MD_SYNC = MetaData()\n"
        "Table('todos', MD_SYNC,\n"
        "    Column('id', Integer, primary_key=True),\n"
        "    Column('title', String, nullable=False),\n"
        ")\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(hooks_dir))
    hooks_file = hooks_dir / "runtime-hooks.manifest.json"
    hooks_file.write_text(
        json.dumps(
            {
                "schema_version": 3,
                "service": "sa-app",
                "schema_check": {
                    "metadata": "sa_hooks_meta:MD_BAD",
                    "alembic_config": alembic_ini,
                    "ignore_tables": [],
                },
                "checks": [{"id": "unit", "argv": ["true"]}],
            }
        ),
        encoding="utf-8",
    )

    # Pending migration adding NOT NULL column without server_default -> Class C (EXIT_BLOCKED).
    capsys.readouterr()
    rc_bad = _run_delivery_cli(
        monkeypatch,
        [
            "check-schema",
            "--database-url",
            _GATE_URL,
            "--hooks-manifest",
            str(hooks_file),
            "--json",
        ],
    )
    assert rc_bad == 1
    bad_report = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert bad_report["rollback_class"] == "C"
    assert (
        "a pending migration adds non-null column(s) without server_default: public.todos.author"
        in bad_report["blocking_reason"]
    )

    # Explicit CLI --metadata overrides manifest default;
    # server_default & identity are rollback-safe.
    for safe_attr in ("MD_SAFE_DEFAULT", "MD_SAFE_IDENTITY"):
        rc_safe = _run_delivery_cli(
            monkeypatch,
            [
                "check-schema",
                "--database-url",
                _GATE_URL,
                "--hooks-manifest",
                str(hooks_file),
                "--metadata",
                f"sa_hooks_meta:{safe_attr}",
                "--target-supports-start-schema",
                "--json",
            ],
        )
        assert rc_safe == 0
        safe_report = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert safe_report["rollback_class"] == "A"

    # --hooks-manifest without schema_check and without --metadata/--alembic-config fails cleanly.
    no_schema_hooks = hooks_dir / "no-schema-hooks.json"
    no_schema_hooks.write_text(
        json.dumps(
            {
                "schema_version": 3,
                "service": "no-schema",
                "checks": [{"id": "unit", "argv": ["true"]}],
            }
        ),
        encoding="utf-8",
    )
    connects_before = state["connects"]
    rc_missing_target = _run_delivery_cli(
        monkeypatch,
        [
            "check-schema",
            "--database-url",
            _GATE_URL,
            "--hooks-manifest",
            str(no_schema_hooks),
        ],
    )
    assert rc_missing_target == 3
    assert state["connects"] == connects_before
    assert "has no schema_check" in capsys.readouterr().err

    # Missing --hooks-manifest file returns EXIT_NOT_EVALUATED (3).
    assert (
        _run_delivery_cli(
            monkeypatch,
            [
                "check-schema",
                "--database-url",
                _GATE_URL,
                "--hooks-manifest",
                str(hooks_dir / "missing-hooks.json"),
            ],
        )
        == 3
    )
    capsys.readouterr()

    # --hooks-manifest without schema_check succeeds when explicit --metadata is passed.
    state["heads"] = ["rev-1"]
    rc_override = _run_delivery_cli(
        monkeypatch,
        [
            "check-schema",
            "--database-url",
            _GATE_URL,
            "--hooks-manifest",
            str(no_schema_hooks),
            "--metadata",
            "sa_hooks_meta:MD_SYNC",
            "--alembic-config",
            alembic_ini,
            "--json",
        ],
    )
    assert rc_override == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["rollback_class"] == "A"


def test_surface_cli_treats_the_unknown_sentinel_as_missing_and_has_no_sha_field_option(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    payload_ref: dict[str, Any] = {"body": {"status": "ok", "git_sha": "  Unknown  "}}

    class _UnknownShaHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            raw = json.dumps(payload_ref["body"]).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_a: object) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _UnknownShaHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{srv.server_port}"
    try:
        # A mixed-case padded "unknown" is no sha: the expected sha is reported missing.
        rc_unknown = _run_delivery_cli(
            monkeypatch,
            [
                "surface",
                "--url",
                base_url,
                "--expected-sha",
                "abc1234",
                "--json",
                "--timeout-seconds",
                "0.05",
                "--interval-seconds",
                "0.01",
            ],
        )
        assert rc_unknown == 1
        out_unknown = json.loads(capsys.readouterr().out)
        assert out_unknown["targets"]["base"]["detail"] == "missing sha for expected 'abc1234'"

        # The same holds for an image digest.
        payload_ref["body"] = {"status": "ok", "image_digest": "UNKNOWN"}
        rc_digest = _run_delivery_cli(
            monkeypatch,
            [
                "surface",
                "--url",
                base_url,
                "--expected-digest",
                "sha256:deadbeef",
                "--json",
                "--timeout-seconds",
                "0.05",
                "--interval-seconds",
                "0.01",
            ],
        )
        assert rc_digest == 1
        assert json.loads(capsys.readouterr().out)["targets"]["base"]["detail"] == (
            "missing image_digest for expected 'sha256:deadbeef'"
        )

        # The option removed in 4.17 is refused by argparse (exit 2); nothing is probed.
        # The name is built from parts: the removal is checked by a grep over src, docs and tests.
        removed = "--" + "sha-" + "field"
        capsys.readouterr()
        assert (
            _run_delivery_cli(monkeypatch, ["surface", "--url", base_url, removed, "git_sha"]) == 2
        )
        assert f"unrecognized arguments: {removed}" in capsys.readouterr().err
    finally:
        srv.shutdown()
        srv.server_close()


class _CatalogDb:
    """A fake database that answers the catalog queries of `check-schema --write-snapshot`."""

    def __init__(self) -> None:
        #: (schema, name) -> (relkind, [(column, type, not null, default)])
        self.relations: dict[tuple[str, str], tuple[str, list[tuple[str, str, bool, str]]]] = {
            ("public", "orders"): (
                "r",
                [
                    ("id", "bigint", True, "nextval('orders_id_seq'::regclass)"),
                    ("note", "text", False, ""),
                ],
            ),
            ("public", "order_notes"): ("v", [("note", "text", False, "")]),
            ("staging", "raw_orders"): ("r", [("id", "bigint", True, "")]),
        }
        #: (schema, table, constraint) -> definition
        self.checks: dict[tuple[str, str, str], str] = {
            ("public", "orders", "orders_note_check"): "CHECK ((length(note) < 100))"
        }
        #: the `options` of each connection that the command opened
        self.connect_options: list[str] = []
        #: (kind, schema, object, role, privilege)
        self.grants: set[tuple[str, str, str, str, str]] = {
            ("schema", "staging", "", "app_runtime", "USAGE"),
            ("table", "public", "orders", "app_runtime", "SELECT"),
            ("view", "public", "order_notes", "app_runtime", "SELECT"),
        }

    def rows(self, sql: str) -> list[tuple[Any, ...]]:
        if "pg_attrdef" in sql:
            return [
                (schema, name, kind, *(column if column else (None,) * 4))
                for (schema, name), (kind, columns) in self.relations.items()
                for column in (columns or [None])
            ]
        if "pg_constraint" in sql:
            return [(*key, definition) for key, definition in self.checks.items()]
        if "aclexplode" in sql:
            return sorted(self.grants)
        return []  # enums, columns that need a value: nothing to compare here


def _install_catalog_db(monkeypatch: pytest.MonkeyPatch, db: _CatalogDb) -> None:
    class _Cur(AbstractContextManager["_Cur"]):
        def __init__(self) -> None:
            self._rows: list[tuple[Any, ...]] = []

        def __exit__(self, *args: object) -> bool:
            return False

        def execute(self, sql: str, *_a: Any) -> None:
            self._rows = db.rows(sql)

        def fetchall(self) -> list[tuple[Any, ...]]:
            return self._rows

    class _Conn(AbstractContextManager["_Conn"]):
        def __exit__(self, *args: object) -> bool:
            return False

        def cursor(self) -> _Cur:
            return _Cur()

        def rollback(self) -> None:
            return None

        def close(self) -> None:
            return None

    def _connect(*_a: Any, **kwargs: Any) -> _Conn:
        db.connect_options.append(str(kwargs.get("options", "")))
        return _Conn()

    monkeypatch.setattr(psycopg, "connect", _connect)


def test_the_schema_gate_rounds_its_connect_timeout_up_to_a_whole_second(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:pw@db:5432/appdb")
    seen: list[dict[str, Any]] = []

    def _connect(_dsn: str, **kwargs: Any) -> None:
        seen.append(kwargs)
        raise RuntimeError("database is down")

    monkeypatch.setattr(psycopg, "connect", _connect)
    argv = ["check-schema", "--write-snapshot", str(tmp_path / "base.json"), "--timeout", "2.1"]
    assert _run_delivery_cli(monkeypatch, argv) != 0
    assert seen[0]["connect_timeout"] == 3
    assert "-c statement_timeout=3000" in seen[0]["options"]


def test_schema_gate_snapshot_names_what_the_older_release_loses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`check-schema --write-snapshot` and `--against` judge a migration by the catalog."""
    db = _CatalogDb()
    _install_catalog_db(monkeypatch, db)
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:pw@db:5432/appdb")
    snapshot_path = tmp_path / "base.json"

    assert (
        _run_delivery_cli(monkeypatch, ["check-schema", "--write-snapshot", str(snapshot_path)])
        == 0
    )
    assert (
        capsys.readouterr().out.strip()
        == f"SNAPSHOT: {snapshot_path} relations=3 checks=1 grants=3"
    )
    # The snapshot reads through a read-only connection: no command can change the database.
    assert "default_transaction_read_only=on" in db.connect_options[-1]
    written = json.loads(snapshot_path.read_text(encoding="utf-8"))
    assert written["format"] == 1
    assert [r["name"] for r in written["relations"]] == ["orders", "order_notes", "raw_orders"]
    assert written["relations"][0]["columns"][0] == {
        "name": "id",
        "type": "bigint",
        "not_null": True,
        "default": "nextval('orders_id_seq'::regclass)",
    }

    # The database that the snapshot came from, and one that only gained things: class A.
    against = ["check-schema", "--against", str(snapshot_path), "--json"]
    assert _run_delivery_cli(monkeypatch, against) == 0
    assert "default_transaction_read_only=on" in db.connect_options[-1]
    same = json.loads(capsys.readouterr().out)
    assert same["rollback_class"] == "A" and same["checked"] == ["catalog_snapshot"]
    assert same["catalog_changes"] == [] and same["catalog_review"] == []
    db.relations[("public", "audits")] = ("r", [("id", "bigint", True, "")])
    db.relations[("public", "orders")][1].append(("status", "text", True, "'open'::text"))
    db.relations[("public", "orders")][1].append(("tag", "text", False, ""))
    assert _run_delivery_cli(monkeypatch, against) == 0
    assert json.loads(capsys.readouterr().out)["catalog_changes"] == []

    # What the older release loses: each one names its object, and a lost object is named once.
    db.relations[("public", "orders")][1].remove(("note", "text", False, ""))
    db.relations[("public", "orders")][1][0] = ("id", "uuid", True, "gen_random_uuid()")
    db.relations[("public", "orders")][1].append(("owner_id", "bigint", True, ""))
    del db.relations[("public", "order_notes")]
    del db.relations[("staging", "raw_orders")]
    db.grants -= {
        ("schema", "staging", "", "app_runtime", "USAGE"),
        ("table", "public", "orders", "app_runtime", "SELECT"),
        ("view", "public", "order_notes", "app_runtime", "SELECT"),
    }
    db.checks[("public", "orders", "orders_note_check")] = "CHECK ((length(note) < 10))"
    db.checks[("public", "audits", "audits_id_check")] = "CHECK ((id > 0))"
    assert _run_delivery_cli(monkeypatch, against) == 1
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert report["rollback_class"] == "C"
    assert report["catalog_changes"] == [
        "lost view public.order_notes",
        "type of public.orders.id: bigint -> uuid",
        "lost column public.orders.note",
        "new NOT NULL column without default public.orders.owner_id",
        "lost table staging.raw_orders",
        "revoked USAGE on schema staging from app_runtime",
    ]
    assert report["catalog_review"] == [
        "CHECK orders_note_check of public.orders changed",
        "CHECK audits_id_check of public.audits is new",
        "revoked SELECT on table public.orders from app_runtime",
    ]
    assert "the database lost what the older release needs" in report["blocking_reason"]
    assert "BLOCKED:" in captured.err

    # The text output lists the lines for review too, not only `--json`.
    assert _run_delivery_cli(monkeypatch, against[:-1]) == 1
    text = capsys.readouterr().out
    assert "ROLLBACK_CLASS: C" in text
    assert "REVIEW: CHECK orders_note_check of public.orders changed" in text

    # `--ignore-table` leaves a table out of both sides.
    ignored = [*against, "--ignore-table", "public.orders", "--ignore-table", "staging.raw_orders"]
    assert _run_delivery_cli(monkeypatch, ignored) == 1
    assert json.loads(capsys.readouterr().out)["catalog_changes"] == [
        "lost view public.order_notes",
        "revoked USAGE on schema staging from app_runtime",
    ]


def test_schema_gate_snapshot_refuses_what_it_cannot_judge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = _CatalogDb()
    _install_catalog_db(monkeypatch, db)
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:pw@db:5432/appdb")
    snapshot = tmp_path / "base.json"
    assert _run_delivery_cli(monkeypatch, ["check-schema", "--write-snapshot", str(snapshot)]) == 0
    capsys.readouterr()

    # No snapshot file, a file that is no snapshot, a snapshot of another format, or one that lacks
    # a key (it would load as an empty catalog and pass every comparison): exit 3.
    bad_files = (
        None,
        "not json",
        '{"format": 2}',
        '{"relations": [{"name": "x"}]}',
        "{}",
        '{"format": 1}',
        '{"format": 1, "relations": [], "checks": []}',
    )
    for content in bad_files:
        target = tmp_path / "other.json"
        target.unlink(missing_ok=True)
        if content is not None:
            target.write_text(content, encoding="utf-8")
        assert _run_delivery_cli(monkeypatch, ["check-schema", "--against", str(target)]) == 3
        assert f"snapshot {target} cannot be read" in capsys.readouterr().err

    # A snapshot of no table or view compares nothing, so it is refused when it is read ...
    empty = tmp_path / "empty.json"
    empty.write_text('{"format": 1, "relations": [], "checks": [], "grants": []}', encoding="utf-8")
    assert _run_delivery_cli(monkeypatch, ["check-schema", "--against", str(empty)]) == 3
    assert f"snapshot {empty} holds no table or view" in capsys.readouterr().err
    # ... and when it would be written, for a database that holds none (wrong database).
    saved = dict(db.relations)
    db.relations.clear()
    target = tmp_path / "wrong.json"
    assert _run_delivery_cli(monkeypatch, ["check-schema", "--write-snapshot", str(target)]) == 3
    assert "holds no user table or view" in capsys.readouterr().err
    assert not target.exists()
    db.relations.update(saved)

    # A writer takes no metadata, Alembic config, manifest or import: it compares nothing.
    for extra in (["--metadata", "m:M"], ["--alembic-config", "a.ini"], ["--manifest", "m.json"]):
        write = ["check-schema", "--write-snapshot", str(target), *extra]
        assert _run_delivery_cli(monkeypatch, write) == 2
        assert "--write-snapshot compares nothing" in capsys.readouterr().err

    # Without psycopg the writer says "not evaluated" (3), not "blocked" (1) after a traceback.
    with monkeypatch.context() as no_psycopg:
        no_psycopg.setitem(sys.modules, "psycopg", None)
        write = ["check-schema", "--write-snapshot", str(target)]
        assert _run_delivery_cli(no_psycopg, write) == 3
        assert "infra2-sdk[postgres]" in capsys.readouterr().err

    # A manifest whose schema_check names only `sql_migrations_dir` (still a valid field) has
    # nothing to compare: exit 3, and the field is not read by the gate.
    sql_only = tmp_path / "sql-only.json"
    sql_only.write_text(
        json.dumps(
            {
                "schema_version": 3,
                "service": "demo/app",
                "schema_check": {
                    "image_repository": "ghcr.io/example/demo",
                    "sql_migrations_dir": "db/migrations",
                },
                "checks": [{"id": "unit", "argv": ["true"]}],
            }
        ),
        encoding="utf-8",
    )
    assert _run_delivery_cli(monkeypatch, ["check-schema", "--manifest", str(sql_only)]) == 3
    assert "give --metadata, --alembic-config, or --against" in capsys.readouterr().err

    # No database, no comparison.
    monkeypatch.delenv("DATABASE_URL")
    assert _run_delivery_cli(monkeypatch, ["check-schema", "--against", str(snapshot)]) == 3
    assert "DATABASE_URL is required" in capsys.readouterr().err
    assert _run_delivery_cli(monkeypatch, ["check-schema", "--write-snapshot", str(snapshot)]) == 3
    assert "DATABASE_URL is required" in capsys.readouterr().err

    # A snapshot cannot be written where no file can be.
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:pw@db:5432/appdb")
    missing_dir = tmp_path / "missing" / "base.json"
    assert (
        _run_delivery_cli(monkeypatch, ["check-schema", "--write-snapshot", str(missing_dir)]) == 3
    )
    assert f"snapshot {missing_dir} cannot be written" in capsys.readouterr().err

    # Nothing to compare: the gate says so and does not pass.
    assert _run_delivery_cli(monkeypatch, ["check-schema"]) == 3
    assert "give --metadata, --alembic-config, or --against" in capsys.readouterr().err

    # The two snapshot options exclude each other, and the text scan of 4.17 is gone (exit 2).
    both = ["--write-snapshot", str(snapshot), "--against", str(snapshot)]
    assert _run_delivery_cli(monkeypatch, ["check-schema", *both]) == 2
    assert "not allowed with argument" in capsys.readouterr().err
    removed = "--sql-" + "migrations-dir"
    assert _run_delivery_cli(monkeypatch, ["check-schema", removed, str(tmp_path)]) == 2
    assert f"unrecognized arguments: {removed}" in capsys.readouterr().err


def test_surface_cli_env_defaults_override_and_fail_closed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`delivery surface` reads APP_URL, APP_VERSION_REF, APP_COMMIT_SHA; CLI flags win."""

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            raw = json.dumps(
                {
                    "ok": True,
                    "status": "healthy",
                    "version": "v4.16.9",
                    "git_sha": "deadbeef1234",
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_a: object) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{srv.server_port}"
    try:
        # Missing both --url and $APP_URL fails closed.
        for key in ("APP_URL", "APP_VERSION_REF", "APP_COMMIT_SHA"):
            monkeypatch.delenv(key, raising=False)
        capsys.readouterr()
        assert _run_delivery_cli(monkeypatch, ["surface", "--json"]) == 1
        assert "give --url or at least one --component" in capsys.readouterr().err

        # Defaults from APP_URL, APP_VERSION_REF, APP_COMMIT_SHA (and actually enforces them).
        monkeypatch.setenv("APP_URL", base_url)
        monkeypatch.setenv("APP_VERSION_REF", "v4.16.9")
        monkeypatch.setenv("APP_COMMIT_SHA", "deadbeef")
        assert (
            _run_delivery_cli(
                monkeypatch,
                ["surface", "--json", "--timeout-seconds", "0.5", "--interval-seconds", "0.02"],
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out)["ok"] is True

        monkeypatch.setenv("APP_VERSION_REF", "v0.0.0")
        assert (
            _run_delivery_cli(
                monkeypatch,
                ["surface", "--json", "--timeout-seconds", "0.05", "--interval-seconds", "0.01"],
            )
            == 1
        )
        assert "version mismatch" in json.loads(capsys.readouterr().out)["detail"]

        monkeypatch.setenv("APP_VERSION_REF", "local")
        monkeypatch.setenv("APP_COMMIT_SHA", "0000000")
        assert (
            _run_delivery_cli(
                monkeypatch,
                ["surface", "--json", "--timeout-seconds", "0.05", "--interval-seconds", "0.01"],
            )
            == 1
        )
        assert "sha mismatch" in json.loads(capsys.readouterr().out)["detail"]

        # APP_VERSION_REF="local" does not inject expected_version when APP_COMMIT_SHA is absent.
        monkeypatch.delenv("APP_COMMIT_SHA", raising=False)
        assert (
            _run_delivery_cli(
                monkeypatch,
                ["surface", "--json", "--timeout-seconds", "0.5", "--interval-seconds", "0.02"],
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out)["ok"] is True

        # Explicit --url never inherits APP_VERSION_REF or APP_COMMIT_SHA from the environment.
        monkeypatch.setenv("APP_VERSION_REF", "v0.0.0")
        monkeypatch.setenv("APP_COMMIT_SHA", "0000000")
        assert (
            _run_delivery_cli(
                monkeypatch,
                [
                    "surface",
                    "--url",
                    base_url,
                    "--json",
                    "--timeout-seconds",
                    "0.5",
                    "--interval-seconds",
                    "0.02",
                ],
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out)["ok"] is True

        # Explicit CLI flags win over conflicting env vars.
        monkeypatch.setenv("APP_URL", "http://127.0.0.1:1")
        assert (
            _run_delivery_cli(
                monkeypatch,
                [
                    "surface",
                    "--url",
                    base_url,
                    "--expected-version",
                    "v4.16.9",
                    "--expected-sha",
                    "deadbeef",
                    "--json",
                    "--timeout-seconds",
                    "0.5",
                    "--interval-seconds",
                    "0.02",
                ],
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out)["ok"] is True
    finally:
        srv.shutdown()
        srv.server_close()


def test_no_cut_or_change_of_the_caller_shows_a_part_of_a_value(tmp_path: Path) -> None:
    """Reviews of the runner (#426): ``describe`` read the output as written, then the output
    that the pattern rules had not read. It reads the redacted end of each output now."""
    key = "-----BEGIN KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n-----END KEY-----"
    token = "opaque-token-abcdefgh"
    code = (
        f"import sys; print('before'); print({key!r}); print('after'); "
        f"print('boom ' + {token!r}, file=sys.stderr); sys.exit(1)"
    )
    for describe in (
        lambda err, out: out.splitlines()[1],
        lambda err, out: err[:20],
        lambda err, out: err.strip().upper(),
    ):
        (row,) = _checks(tmp_path, _step(code), secrets=(key, token), describe=describe)
        shown = row.detail + row.stdout_tail + row.stderr_tail
        assert "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC" not in shown, row.detail
        assert "opaque-token" not in shown.lower(), row.detail
        assert "describe raised" not in row.detail
    # What the pattern rules hide is hidden before the caller cuts a line.
    database = "postgresql://app:s3cretpw99@db.internal:5432/appdb"
    lines = (
        "connect failed: postgresql://app:hunter2hunter2@db:5432/app\n"
        "Authorization: Bearer abcdefghijklmnop1234\n"
        "auth failed (s3cretpw99)\n"
    )
    leak = f"import sys; print({lines!r}, file=sys.stderr); sys.exit(1)"
    for describe in (
        lambda err, out: (err + out).strip().splitlines()[0][:200],
        lambda err, out: err.splitlines()[1].split()[-1],
        lambda err, out: err.upper(),
    ):
        (row,) = _checks(tmp_path, _step(leak), secrets=(database,), describe=describe)
        for part in ("hunter2hunter2", "abcdefghijklmnop1234", "s3cretpw99"):
            assert part.lower() not in row.detail.lower(), row.detail
    # A cut of the answer ends at a line end: a URL without its host still holds its password.
    url = "https://admin:pa|ssw0rdXYZ@db.example.com/x"
    (cut,) = _checks(
        tmp_path, _step("import sys; sys.exit(1)"), describe=lambda err, out: "d" * 7970 + " " + url
    )
    assert cut.detail == "exited with code 1"


def test_overlapping_values_and_a_key_of_a_variable_go_as_one_mark(tmp_path: Path) -> None:
    code = "print('token-abc-123-xyz-long'); print('password=pw-12345678 and pw-12345678')"
    (row,) = _checks(
        tmp_path,
        _step(code),
        secrets=("token-abc-123", "abc-123-xyz-long"),
        env={"PATH": os.environ["PATH"], "DB_PASSWORD": "pw-12345678"},
    )
    assert row.stdout_tail == "[REDACTED]\npassword=[REDACTED] and [REDACTED:DB_PASSWORD]\n"
    # The detail of the caller reads the marks, and no rule reads into one.
    (failed,) = _checks(
        tmp_path,
        _step(code + "; import sys; sys.exit(1)"),
        env={"PATH": os.environ["PATH"], "DB_PASSWORD": "pw-12345678"},
        describe=lambda err, out: out.splitlines()[1],
    )
    assert failed.detail == "password=[REDACTED] and [REDACTED:DB_PASSWORD]"
    # A variable and a value of the caller that overlap give one mark, with no name.
    (both,) = _checks(
        tmp_path,
        _step("print('tok-1234567890-more')"),
        secrets=("1234567890-more",),
        env={"PATH": os.environ["PATH"], "API_TOKEN": "tok-1234567890"},
    )
    assert both.stdout_tail == "[REDACTED]\n"


def test_a_describe_that_raises_keeps_the_rows_of_the_run(tmp_path: Path) -> None:
    seen: list[str] = []
    rows = _checks(
        tmp_path,
        _step("import sys; sys.exit(3)", "a"),
        _step("print('ok')", "b"),
        describe=lambda err, out: 1 / 0,
        on_result=lambda row: seen.append(row.id),
    )
    assert seen == ["a", "b"]
    assert rows[0].detail == "exited with code 3; describe raised ZeroDivisionError"
    assert rows[1].passed


def test_a_cut_of_a_long_output_keeps_the_words_before_a_token(tmp_path: Path) -> None:
    """Second review of #426: the window started at a space between ``Bearer`` and its token,
    so no rule saw the token. It starts at a line now."""
    code = "print('w ' * 600 + 'x' * 7500 + 'Bearer abcdefghijklmnop1234'); print('ok\\n' * 300)"
    (row,) = _checks(tmp_path, _step(code))
    assert "abcdefghijklmnop1234" not in row.stdout_tail
    assert row.stdout_tail.endswith("ok\n\n")


def test_values_that_touch_or_repeat_go_as_one_mark(tmp_path: Path) -> None:
    code = "print('abcd1234efgh5678'); print('ababab')"
    (row,) = _checks(tmp_path, _step(code), secrets=("abcd1234", "efgh5678", "abab"))
    assert row.stdout_tail == "[REDACTED]\n[REDACTED]\n"


def test_a_value_in_a_url_query_keeps_its_mark(tmp_path: Path) -> None:
    """``redact_url`` encodes the query again: a placeholder must come through it."""
    code = "print('callback https://api.example.com/cb?state=opaque-state-12345&x=1')"
    (row,) = _checks(tmp_path, _step(code), secrets=("opaque-state-12345",))
    assert "opaque-state-12345" not in row.stdout_tail
    assert "%EE" not in row.stdout_tail and "REDACTEDHOLD" not in row.stdout_tail
    assert "REDACTED" in row.stdout_tail


def test_the_tail_is_cut_after_the_marks_go_back(tmp_path: Path) -> None:
    secret = "opaque-" + "q" * 30
    code = f"print('start ' + {secret!r} + ' ' + 'b' * 1990)"
    (row,) = _checks(tmp_path, _step(code), secrets=(secret,))
    assert row.stdout_tail == ("start [REDACTED] " + "b" * 1990 + "\n")[-2000:]


def test_the_answer_of_describe_goes_through_the_pattern_rules(tmp_path: Path) -> None:
    """``describe`` may add text that no output held (a file it reads, a client it calls)."""
    (row,) = _checks(
        tmp_path,
        _step("import sys; sys.exit(1)"),
        describe=lambda err, out: "Authorization: Bearer abcdefghijklmnop1234",
    )
    assert "abcdefghijklmnop1234" not in row.detail
    assert row.detail.startswith("Authorization:")


def test_text_that_looks_like_a_placeholder_is_kept(tmp_path: Path) -> None:
    """The placeholder carries a random nonce: printed text that names one stays as it is."""
    code = "print('REDACTEDHOLDN0X and opaque-secret-123')"
    (row,) = _checks(tmp_path, _step(code), secrets=("opaque-secret-123",))
    assert row.stdout_tail == "REDACTEDHOLDN0X and [REDACTED]\n"


def test_a_weak_value_does_not_hide_a_key_from_the_rules(tmp_path: Path) -> None:
    """Third review of #426: a value held before the rules broke the key or scheme that a
    rule reads, and the credential after it showed."""
    cases = [
        ({"JWT_SECRET": "secret"}, (), "client_secret=abc123XYZtopsecret", "abc123XYZtop"),
        ({"REDIS_PASSWORD": "redis"}, (), "rediss://default:R3disPw999@cache:6380/0", "R3disPw999"),
        ({"DB_PASSWORD": "password"}, (), "db_password: hunter2hunter2", "hunter2hunter2"),
        ({}, ("pass",), "password=hunter2hunter2", "hunter2hunter2"),
        ({"MY_TOKEN": "myid:"}, (), "id myid:ghp_abcdefghijklmnop1234", "abcdefghijklmnop1234"),
    ]
    for env, secrets, line, hidden in cases:
        code = f"import sys; print({line!r}); print({line!r}, file=sys.stderr); sys.exit(1)"
        (row,) = _checks(
            tmp_path,
            _step(code),
            env={"PATH": os.environ["PATH"], **env},
            secrets=secrets,
            describe=lambda err, out: err.strip(),
        )
        assert hidden not in row.stdout_tail + row.stderr_tail + row.detail, (line, row.detail)


def test_the_rules_see_a_key_on_the_line_before_the_window(tmp_path: Path) -> None:
    code = (
        "import sys; print('x' * 500 + ' password:'); print('  hunter2hunter2'); "
        "print('o' * 7840); sys.exit(1)"
    )
    # ``describe`` reads the start of the window, where the value is.
    (row,) = _checks(tmp_path, _step(code), describe=lambda err, out: out[:600])
    assert "hunter2hunter2" not in row.detail
    assert "password:" in row.detail


def test_a_window_never_starts_inside_a_line(tmp_path: Path) -> None:
    """The window would start between ``Bearer `` and its token if it started mid-line."""
    token = "abcdefghijklmnop1234"
    line = "w " * 1200 + "Bearer " + token
    rest = "o" * (8000 - len(token) - 2) + "\n"
    code = f"import sys; sys.stdout.write({line!r} + chr(10) + {rest!r}); sys.exit(1)"
    # ``describe`` reads the start of the window, where the token would be.
    (row,) = _checks(tmp_path, _step(code), describe=lambda err, out: out[:100])
    assert token not in row.detail
    assert row.detail == rest[:100]


def test_text_of_an_answer_that_looks_like_a_held_mark_is_kept(tmp_path: Path) -> None:
    """The marks of an answer are held under a random nonce while the rules run."""
    (row,) = _checks(
        tmp_path,
        _step("import sys; sys.exit(1)"),
        describe=lambda err, out: "MARKN0X stays",
    )
    assert row.detail == "MARKN0X stays"


def test_the_rest_of_a_value_next_to_a_rules_mark_goes_too(tmp_path: Path) -> None:
    """Fourth review of #426: a rule's match can end inside a value and leave the rest."""
    cases = [
        ({"DB_PASSWORD": "Xy7;kP2&mQ9z"}, "password=Xy7;kP2&mQ9z", "kP2&mQ9z"),
        ({"API_TOKEN": "abcd!efgh5678"}, "auth: Bearer abcd!efgh5678", "efgh5678"),
        (
            {"API_KEY": "AbC1+dEf/GhI2=="},
            "get https://api.example.com/x?cursor=AbC1+dEf/GhI2==&n=1",
            "GhI2",
        ),
    ]
    for env, line, hidden in cases:
        code = f"import sys; print({line!r}); sys.exit(1)"
        (row,) = _checks(
            tmp_path,
            _step(code),
            env={"PATH": os.environ["PATH"], **env},
            describe=lambda err, out: out.strip(),
        )
        assert hidden not in row.stdout_tail + row.detail, (line, row.stdout_tail)


def test_a_value_inside_a_rules_mark_is_left_there(tmp_path: Path) -> None:
    code = "print('password=hunter2hunter2 REDACTED')"
    (row,) = _checks(tmp_path, _step(code), secrets=("REDACTED",))
    assert row.stdout_tail == "password=[REDACTED] [REDACTED]\n"


def test_a_cut_of_an_answer_never_lands_inside_a_value_before_another(
    tmp_path: Path,
) -> None:
    """Two values: the first ends on the line where the second starts."""
    first = "AAAA-first-line-secret\n" + "a" * 4000 + "\nAAAA-last"
    # The cut first falls inside the second; moving before its line lands inside the first.
    second = "BBBB-start\n" + "b" * 4400
    (row,) = _checks(
        tmp_path,
        _step("import sys; sys.exit(1)"),
        secrets=(first, second),
        describe=lambda err, out: "x" * 100 + "\n" + first + " " + second,
    )
    assert "AAAA" not in row.detail and "BBBB" not in row.detail
    assert row.detail == "x" * 100


def test_an_answer_that_names_a_value_is_redacted(tmp_path: Path) -> None:
    token = "opaque-token-abcdefgh"
    (row,) = _checks(
        tmp_path,
        _step("import sys; sys.exit(1)"),
        secrets=(token,),
        describe=lambda err, out: f"token {token} refused",
    )
    assert row.detail == "token [REDACTED] refused"


def test_a_value_that_a_rule_hides_whole_gives_no_name_to_other_marks(
    tmp_path: Path,
) -> None:
    code = "print('password=xyz123456')"
    (row,) = _checks(
        tmp_path,
        _step(code),
        env={"PATH": os.environ["PATH"], "API_TOKEN": "sk-abcdefghijklmnop"},
    )
    assert row.stdout_tail == "password=[REDACTED]\n"


def test_run_checks_hides_split_secrets_long_values_hosts_and_long_prev_line(
    tmp_path: Path,
) -> None:
    """#438: raw-text span union leaves no fragment of split secrets or mixed-case URL hosts."""
    long_secret = "1|" + "Q" * 800
    pem_secret = "-----BEGIN RSA PRIVATE KEY-----\nMIIE_DELIVERY_999\n-----END RSA PRIVATE KEY-----"
    env = {
        "PATH": os.environ["PATH"],
        "API_TOKEN": "1|AbcDefSecret999",
        "QUERY_SECRET": "Xk2#p9Lm",
        "PRIV_KEY": pem_secret,
        "EMAIL_SECRET": "k9!x@a.bc",
        "LONG_TOKEN": long_secret,
        "HOST_SECRET": "MySecretHost99",
    }
    cases = (
        ("Authorization: Bearer 1|AbcDefSecret999", ("AbcDefSecret999",)),
        ("https://example.com/cb?key=Xk2#p9Lm", ("Xk2", "p9Lm")),
        (f"PRIVATE_KEY={pem_secret}", ("RSA", "MIIE_DELIVERY_999")),
        ("k9!x@a.bc", ("k9!", "a.bc")),
        (f"Authorization: Bearer {long_secret}", ("Q" * 20,)),
        ("https://MySecretHost99.internal/path", ("mysecrethost99",)),
    )
    for line, forbidden in cases:
        code = f"import sys; print({line!r}); print({line!r}, file=sys.stderr); sys.exit(1)"
        (row,) = _checks(
            tmp_path,
            _step(code),
            env=env,
            describe=lambda err, out: err.strip(),
        )
        shown = row.stdout_tail + row.stderr_tail + row.detail
        for part in forbidden:
            assert part.lower() not in shown.lower(), (line[:60], shown[:120])

    # A key at the end of a 3,000-character line immediately before the 8,000-character window
    # still redacts the value at the start of the window.
    prev_line_code = (
        "import sys; print('x' * 3000 + ' password:'); print('  hunter2hunter2'); "
        "print('o' * 7840); sys.exit(1)"
    )
    (row,) = _checks(tmp_path, _step(prev_line_code), describe=lambda err, out: out[:100])
    assert "hunter2hunter2" not in row.detail


_FAILS = [sys.executable, "-c", "raise SystemExit(3)"]
_PASSES = [sys.executable, "-c", "print('ran')"]
_WHY = {"reason": "new check, first week"}


def test_a_failing_report_only_check_is_reported_and_does_not_block(tmp_path: Path) -> None:
    checks = [
        {
            "id": "probe",
            "argv": _FAILS,
            "needs": ["code"],
            "cells": ["local.pre"],
            "report_only": _WHY,
        },
        {"id": "unit", "argv": _PASSES, "needs": ["code"], "cells": ["local.pre"]},
    ]
    code, out, result = _delivery(tmp_path, checks, "run", "local.pre")
    assert code == 0, out
    assert result["passed"] is True
    assert result["report_failures"] == ["probe"]
    # `local.pre` stops at the first failure: a report-only check runs last, so it stops nothing.
    assert [row["id"] for row in result["checks"]] == ["hooks", "unit", "probe"]
    assert [row["passed"] for row in result["checks"]] == [True, True, False]
    assert "FAIL probe" in out and "(report only)" in out


def test_a_blocking_failure_still_fails_a_cell_with_a_report_only_check(tmp_path: Path) -> None:
    checks = [
        {"id": "unit", "argv": _FAILS, "needs": ["code"], "cells": ["local.pre"]},
        {
            "id": "probe",
            "argv": _PASSES,
            "needs": ["code"],
            "cells": ["local.pre"],
            "report_only": _WHY,
        },
    ]
    code, out, result = _delivery(tmp_path, checks, "run", "local.pre")
    assert code == 1, out
    assert result["passed"] is False
    assert result["report_failures"] == ["probe"]  # not run after the stop, and said so


def test_a_cell_whose_checks_are_all_report_only_is_red(tmp_path: Path) -> None:
    """Nothing would block: a pass would say that a check ran that could not fail the cell."""
    checks = [
        {
            "id": "probe",
            "argv": _PASSES,
            "needs": ["code"],
            "cells": ["local.pre"],
            "report_only": _WHY,
        }
    ]
    code, out, result = _delivery(tmp_path, checks, "run", "local.pre")
    assert code == 1, out
    assert "every check of local.pre is report_only" in out


def test_report_only_is_ignored_in_a_cell_that_only_reports(tmp_path: Path) -> None:
    """`scheduled_audit` blocks no release: hiding a failure there would leave nothing to read."""
    checks = [
        {
            "id": "audit",
            "argv": _FAILS,
            "needs": ["code"],
            "cells": {"add": {"scheduled_audit": {"reason": "test"}}},
            "report_only": _WHY,
        }
    ]
    code, out, result = _delivery(
        tmp_path, checks, "run", "scheduled_audit", "--app-url", "http://127.0.0.1:9"
    )
    assert code == 1, out
    assert result["passed"] is False
    assert result["report_failures"] == []


def test_a_report_only_check_without_its_variable_is_not_run_and_does_not_pass(
    tmp_path: Path,
) -> None:
    """The program would exit 0 without the variable: a pass would have checked nothing."""
    checks = [
        {"id": "unit", "argv": _PASSES, "needs": ["code"], "cells": ["local.pre"]},
        {
            "id": "probe",
            "argv": _PASSES,
            "needs": ["code"],
            "cells": ["local.pre"],
            "report_only": _WHY,
            "required_env": ["REPORT_ONLY_PROBE_VALUE"],
        },
    ]
    code, out, result = _delivery(tmp_path, checks, "run", "local.pre")
    assert code == 0, out
    assert result["report_failures"] == ["probe"]
    [row] = [row for row in result["checks"] if row["id"] == "probe"]
    assert (row["passed"], row["ran"], row["report_only"]) == (False, False, True)
    assert "missing required hook env: REPORT_ONLY_PROBE_VALUE" in row["detail"]

    code, out, result = _delivery(
        tmp_path, checks, "run", "local.pre", env={"REPORT_ONLY_PROBE_VALUE": "set"}
    )
    assert (code, result["report_failures"]) == (0, []), out


def test_an_expired_report_only_blocks_again(tmp_path: Path) -> None:
    expired = {"reason": "one week", "expires_at": "2026-01-01T00:00:00Z"}
    checks = [
        {"id": "unit", "argv": _PASSES, "needs": ["code"], "cells": ["local.pre"]},
        {
            "id": "probe",
            "argv": _FAILS,
            "needs": ["code"],
            "cells": ["local.pre"],
            "report_only": expired,
        },
    ]
    code, out, result = _delivery(tmp_path, checks, "run", "local.pre")
    assert code == 1, out
    assert result["report_failures"] == []


@pytest.mark.parametrize("value", [True, {}, {"reason": "  "}])
def test_report_only_needs_a_reason_like_off(value: object) -> None:
    with pytest.raises(ValueError):
        CheckRow(id="probe", argv=("echo", "x"), report_only=value)


def test_a_train_cell_with_only_report_only_checks_is_a_hook_problem(tmp_path: Path) -> None:
    manifest = tmp_path / "runtime-hooks.manifest.json"
    row = {"id": "smoke", "argv": ["true"], "needs": ["running_service"], "report_only": _WHY}
    manifest.write_text(
        json.dumps({"schema_version": 3, "service": "demo-app", "checks": [row]}), encoding="utf-8"
    )
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "infra2_sdk.delivery",
            "check-hooks",
            str(manifest),
            "--strict-train",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 1
    assert "has only report_only checks" in done.stdout + done.stderr


def test_a_report_only_check_cannot_declare_a_bootstrap() -> None:
    with pytest.raises(ValueError, match="cannot declare a bootstrap"):
        CheckRow(id="probe", argv=("echo", "x"), report_only=_WHY, bootstrap="true")


def test_staging_post_holds_a_browser_journey_and_a_real_model_flow_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # An App gates Staging with both: health, a worker check, its browser journeys and one
    # document of each type through the real model, each with the time that it was measured at.
    rows = {"health": 30, "worker": 120, "browser_journeys": 450, "model_flows": 450}
    manifest = {
        "schema_version": 3,
        "service": "demo/app",
        "checks": [
            {
                "id": check_id,
                "argv": ["true"],
                "needs": ["code", "running_service"],
                "timeout_seconds": seconds,
                "cells": ["staging.post"],
            }
            for check_id, seconds in rows.items()
        ],
    }
    (tmp_path / "runtime-hooks.manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    _run_delivery_cli(monkeypatch, ["doctor", "--cwd", str(tmp_path), "--json"])
    report = json.loads(capsys.readouterr().out)
    budgets = next(c for c in report["checks"] if c["id"] == "hooks_budgets")
    assert budgets["ok"], budgets["detail"]


def _write_real_alembic_project(root: Path, revisions: Sequence[str] = ("0001_init",)) -> str:
    """Create a real Alembic config and linear migration scripts under ``root``."""
    versions = root / "migrations" / "versions"
    versions.mkdir(parents=True, exist_ok=True)
    ini = root / "alembic.ini"
    ini.write_text(
        "[alembic]\nscript_location = %(here)s/migrations\npath_separator = os\n",
        encoding="utf-8",
    )
    prev: str | None = None
    for rev in revisions:
        down = "None" if prev is None else repr(prev)
        (versions / f"{rev}.py").write_text(
            f"revision = {rev!r}\ndown_revision = {down}\n"
            "branch_labels = None\ndepends_on = None\n"
            "def upgrade():\n    pass\ndef downgrade():\n    pass\n",
            encoding="utf-8",
        )
        prev = rev
    return str(ini)


def _install_start_schema_db(
    monkeypatch: pytest.MonkeyPatch, state: dict[str, Any]
) -> list[tuple[list[str], str]]:
    """Install a fake Postgres connection and capture ``subprocess.run`` upgrade calls."""
    import subprocess as sp

    class _Cur(AbstractContextManager["_Cur"]):
        def __init__(self) -> None:
            self._rows: list[tuple[Any, ...]] = []

        def __exit__(self, *args: object) -> bool:
            return False

        def execute(self, sql: str) -> None:
            pg_deparsed = state.get("pg_deparsed")
            if pg_deparsed and sql.startswith("ALTER TABLE") and "CHECK (" in sql:
                raw_expr = sql.split("CHECK (", 1)[1].rsplit(")", 1)[0]
                self._last_check_raw = raw_expr
                self._rows = []
            elif pg_deparsed and "pg_get_constraintdef" in sql:
                val = pg_deparsed.get(getattr(self, "_last_check_raw", ""))
                self._rows = [(val,)] if val else []
            elif "pg_enum" in sql:
                self._rows = [
                    (schema, name, label, False)
                    for (schema, name), labels in state["enums"].items()
                    for label in labels
                ]
            elif "contype = 'u'" in sql:
                self._rows = list(state.get("unique_constraints", []))
            elif "contype = 'f'" in sql:
                self._rows = list(state.get("foreign_keys", []))
            elif "pg_index" in sql:
                self._rows = list(state.get("unique_indexes", []))
            elif "contype = 'c'" in sql:
                self._rows = list(state.get("checks", []))
            elif "format_type" in sql:
                self._rows = list(state["columns"])
            elif "to_regclass" in sql:
                self._rows = [("public.alembic_version",)] if state["has_ver_table"] else [(None,)]
            elif "alembic_version" in sql:
                self._rows = [(rev,) for rev in state["revs"]]
            else:
                self._rows = [(1,)]

        def fetchall(self) -> list[tuple[Any, ...]]:
            return list(self._rows)

        def fetchone(self) -> tuple[Any, ...]:
            return self._rows[0]

    class _Conn(AbstractContextManager["_Conn"]):
        def __exit__(self, *args: object) -> bool:
            return False

        def cursor(self) -> _Cur:
            return _Cur()

        def rollback(self) -> None:
            return None

        def close(self) -> None:
            return None

    monkeypatch.setattr(psycopg, "connect", lambda *_a, **_k: _Conn())

    calls: list[tuple[list[str], str]] = []

    def _fake_popen(argv: list[str], *, env: Mapping[str, str]) -> Any:
        calls.append((list(argv), env.get("DATABASE_URL", "")))
        rc = int(state.get("upgrade_rc", 0))

        class _Proc:
            def __init__(self) -> None:
                self.returncode: int | None = None

            def poll(self) -> int | None:
                return self.returncode

            def wait(self) -> int:
                self.returncode = rc
                return rc

            def send_signal(self, _signum: int) -> None:
                return None

        return _Proc()

    monkeypatch.setattr(sp, "Popen", _fake_popen)
    return calls


def test_start_schema_upgrades_when_revision_is_empty_or_known(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    alembic_ini = _write_real_alembic_project(tmp_path, ("0001_init", "0002_next"))
    state: dict[str, Any] = {
        "has_ver_table": False,
        "revs": [],
        "columns": list(_TODOS),
        "enums": {("public", "todo_kind"): ["a", "b"]},
        "upgrade_rc": 0,
    }
    calls = _install_start_schema_db(monkeypatch, state)
    base = ["start-schema", "--database-url", _GATE_URL, "--alembic-config", alembic_ini]

    # Missing alembic_version table -> runs upgrade head.
    capsys.readouterr()
    assert _run_delivery_cli(monkeypatch, [*base, "--json"]) == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["action"] == "upgraded"
    assert len(calls) == 1
    assert calls[0][0][-4:] == ["-c", alembic_ini, "upgrade", "head"]
    assert calls[0][1] == _GATE_URL

    # Empty alembic_version table -> runs upgrade head.
    state["has_ver_table"] = True
    state["revs"] = []
    assert _run_delivery_cli(monkeypatch, base) == 0
    assert "ran alembic upgrade head (was: empty)" in capsys.readouterr().out
    assert len(calls) == 2

    # Known non-head revision -> runs upgrade head.
    state["revs"] = ["0001_init"]
    assert _run_delivery_cli(monkeypatch, base) == 0
    assert "ran alembic upgrade head (was: 0001_init)" in capsys.readouterr().out
    assert len(calls) == 3

    # Known head revision -> still runs upgrade head and propagates non-zero exit code.
    state["revs"] = ["0002_next"]
    state["upgrade_rc"] = 255
    assert _run_delivery_cli(monkeypatch, [*base, "--json"]) == 255
    fail_out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert fail_out["action"] == "upgrade_failed" and fail_out["exit_code"] == 255
    assert len(calls) == 4


def test_start_schema_unknown_revision_allows_additive_and_blocks_incompatible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    alembic_ini = _write_real_alembic_project(tmp_path, ("0001_init",))
    (tmp_path / "gate_meta.py").write_text(_GATE_META_MODULE, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))

    manifest = tmp_path / "runtime-hooks.manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "schema_version": 3,
                "service": "demo/app",
                "schema_check": {
                    "metadata": "gate_meta:METADATA",
                    "alembic_config": "alembic.ini",
                },
                "checks": [{"id": "unit", "argv": ["true"]}],
            }
        ),
        encoding="utf-8",
    )

    state: dict[str, Any] = {
        "has_ver_table": True,
        "revs": ["0002_users_additive"],
        "columns": [
            *_TODOS,
            ("public", "todos", "owner_id", "text", False, False),
            ("public", "users", "id", "integer", True, False),
            ("public", "users", "email", "text", True, False),
        ],
        "enums": {("public", "todo_kind"): ["a", "b"]},
    }
    calls = _install_start_schema_db(monkeypatch, state)
    cmd = ["start-schema", "--database-url", _GATE_URL, "--manifest", str(manifest)]

    # Unknown additive revision (nullable column + new unrelated table with NOT NULL cols):
    # skips upgrade and exits 0.
    capsys.readouterr()
    assert _run_delivery_cli(monkeypatch, cmd) == 0
    skip_out = capsys.readouterr().out
    assert "skipping alembic upgrade head" in skip_out
    assert "0002_users_additive" in skip_out
    assert calls == []

    # JSON output also reports skipped_compatible with unknown_revisions.
    assert _run_delivery_cli(monkeypatch, [*cmd, "--json"]) == 0
    ok_payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert ok_payload["action"] == "skipped_compatible"
    assert ok_payload["unknown_revisions"] == ["0002_users_additive"]
    assert calls == []

    # Counter-example 1: dropped column of the image -> exits 1 and names the column.
    state["columns"] = [row for row in _TODOS if row[2] != "title"]
    assert _run_delivery_cli(monkeypatch, cmd) == 1
    err = capsys.readouterr().err
    assert "public.todos.title" in err
    assert "0002_users_additive" in err
    assert calls == []

    # Counter-example 2: database of another App (missing table) -> exits 1 and names the table.
    state["columns"] = [("public", "other_app_items", "id", "integer", True, False)]
    assert _run_delivery_cli(monkeypatch, cmd) == 1
    err = capsys.readouterr().err
    assert "public.todos" in err
    assert calls == []

    # Counter-example 3: extra NOT NULL column with no default -> exits 1 and names the column.
    state["columns"] = [*_TODOS, ("public", "todos", "tenant_id", "text", True, False)]
    assert _run_delivery_cli(monkeypatch, cmd) == 1
    err = capsys.readouterr().err
    assert "public.todos.tenant_id" in err
    assert calls == []

    # Counter-example 4: unknown extra enum label -> exits 1 and names the enum.
    state["columns"] = list(_TODOS)
    state["enums"] = {("public", "todo_kind"): ["a", "b", "c"]}
    assert _run_delivery_cli(monkeypatch, cmd) == 1
    err = capsys.readouterr().err
    assert "enum public.todo_kind" in err
    assert calls == []

    # Unknown revision with no --metadata fails closed (exit 3) without running upgrade.
    state["enums"] = {("public", "todo_kind"): ["a", "b"]}
    assert (
        _run_delivery_cli(
            monkeypatch,
            ["start-schema", "--database-url", _GATE_URL, "--alembic-config", alembic_ini],
        )
        == 3
    )
    assert "--metadata is required" in capsys.readouterr().err
    assert calls == []

    # Missing DATABASE_URL / --alembic-config fail closed (exit 3).
    assert _run_delivery_cli(monkeypatch, ["start-schema", "--database-url", ""]) == 3
    assert "DATABASE_URL is required" in capsys.readouterr().err
    assert _run_delivery_cli(monkeypatch, ["start-schema", "--database-url", _GATE_URL]) == 3
    assert "--alembic-config is required" in capsys.readouterr().err
    assert calls == []


def test_check_schema_refuses_automatic_rollback_without_start_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state: dict[str, Any] = {
        "columns": list(_TODOS),
        "enums": {("public", "todo_kind"): ["a", "b"]},
        "extension_enums": set(),
        "rev": "rev-1",
        "heads": ["rev-2"],
        "connects": 0,
    }
    alembic_ini = _install_gate_fakes(monkeypatch, tmp_path, state)
    base = [
        "check-schema",
        "--database-url",
        _GATE_URL,
        *_GATE_META,
        "--alembic-config",
        alembic_ini,
        "--json",
    ]

    # Pending migration + flag omitted (fail-closed default) -> exit 0, Class C (no auto-rollback).
    capsys.readouterr()
    rc_default = _run_delivery_cli(monkeypatch, base)
    report_default = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert rc_default == 0
    assert report_default["migrations_pending"] is True
    assert report_default["rollback_class"] == "C"
    assert report_default["blocking_reason"] == ""

    # Pending migration + older release lacks start-schema -> exit 0, Class C (no auto-rollback).
    capsys.readouterr()
    rc = _run_delivery_cli(monkeypatch, [*base, "--no-target-supports-start-schema"])
    captured = capsys.readouterr()
    report = json.loads(captured.out.strip().splitlines()[-1])
    assert rc == 0
    assert report["migrations_pending"] is True
    assert report["rollback_class"] == "C"
    assert report["blocking_reason"] == ""

    # Pending migration + older release supports start-schema -> Class A, exit 0.
    rc_ok = _run_delivery_cli(monkeypatch, [*base, "--target-supports-start-schema"])
    report_ok = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert rc_ok == 0
    assert report_ok["rollback_class"] == "A"

    # No pending migration + older release lacks start-schema -> Class A, exit 0.
    state["heads"] = ["rev-1"]
    rc_settled = _run_delivery_cli(monkeypatch, [*base, "--no-target-supports-start-schema"])
    report_settled = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert rc_settled == 0
    assert report_settled["rollback_class"] == "A"


def test_start_schema_edge_cases_empty_metadata_signal_and_blocked_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    alembic_ini = _write_real_alembic_project(tmp_path, ("0001_init",))
    empty_meta = tmp_path / "empty_meta.py"
    empty_meta.write_text("from sqlalchemy import MetaData\nEMPTY = MetaData()\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))

    # (a) Empty MetaData on unknown revision -> EXIT_NOT_EVALUATED (3).
    state: dict[str, Any] = {
        "has_ver_table": True,
        "revs": ["0002_future"],
        "columns": list(_TODOS),
        "enums": {("public", "todo_kind"): ["a", "b"]},
    }
    calls = _install_start_schema_db(monkeypatch, state)
    capsys.readouterr()
    rc_empty = _run_delivery_cli(
        monkeypatch,
        [
            "start-schema",
            "--database-url",
            _GATE_URL,
            "--alembic-config",
            alembic_ini,
            "--metadata",
            "empty_meta:EMPTY",
        ],
    )
    assert rc_empty == 3
    assert "defines no tables" in capsys.readouterr().err
    assert calls == []

    # (b) Child killed by SIGTERM (-15) -> POSIX exit code 143.
    state["revs"] = ["0001_init"]
    state["upgrade_rc"] = -15
    rc_sig = _run_delivery_cli(
        monkeypatch,
        ["start-schema", "--database-url", _GATE_URL, "--alembic-config", alembic_ini, "--json"],
    )
    sig_out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert rc_sig == 143
    assert sig_out["action"] == "upgrade_failed"
    assert sig_out["exit_code"] == 143

    # (c) Blocked start-schema JSON blocking_reason names unknown Alembic revision(s),
    #     not "no migration is pending".
    state["revs"] = ["0002_future"]
    state["columns"] = [row for row in _TODOS if row[2] != "title"]
    capsys.readouterr()
    rc_blk = _run_delivery_cli(
        monkeypatch,
        [
            "start-schema",
            "--database-url",
            _GATE_URL,
            "--alembic-config",
            alembic_ini,
            *_GATE_META,
            "--json",
        ],
    )
    blk_out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert rc_blk == 1
    assert "unknown Alembic revision(s) 0002_future" in blk_out["blocking_reason"]
    assert "no migration is pending" not in blk_out["blocking_reason"]


def test_start_schema_blocks_write_refusing_drift_and_allows_compatible_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#489 / #587: all 6 write-refusing drift cases exit 1; 4 counter-examples exit 0."""
    alembic_ini = _write_real_alembic_project(tmp_path, ("0001_init",))
    (tmp_path / "drift_meta.py").write_text(
        "\n".join(
            [
                "from sqlalchemy import (",
                "    BigInteger, Boolean, CheckConstraint, Column, DateTime,",
                "    Enum, Index, Integer, MetaData, Numeric, String, Table, Text,",
                "    UniqueConstraint, func,",
                ")",
                "METADATA = MetaData()",
                "ITEMS = Table(",
                "    'items',",
                "    METADATA,",
                "    Column('id', Integer, primary_key=True),",
                "    Column('title', Text, nullable=False),",
                "    Column('code', String(20), nullable=False),",
                "    Column('short_code', String(3), nullable=False),",
                "    Column('note', Text, nullable=True),",
                "    Column('count', BigInteger, nullable=False),",
                "    Column('active', Boolean, nullable=False),",
                "    Column('amount', Numeric(10, 2), nullable=False),",
                "    Column('created_at', DateTime(timezone=True), nullable=False),",
                "    Column('slug', String(32), unique=True, nullable=False),",
                "    Column('email', String(255), unique=True, index=True, nullable=True),",
                "    Column('status', Enum('Open', 'Closed', name='item_status'), nullable=False),",
                "    Column('role_tag', String(32), nullable=True),",
                "    Column('price', Integer, nullable=False),",
                "    UniqueConstraint('code', 'short_code', name='uq_items_codes'),",
                "    CheckConstraint('price >= 0', name='ck_items_price'),",
                "    CheckConstraint(\"status IN ('Open', 'Closed')\", name='ck_items_status'),",
                "    CheckConstraint(",
                "        \"role_tag IN ('a  b', '(admin)')\", name='ck_items_role_tag'",
                "    ),",
                "    Index('ix_items_active_price', 'price'),",
                ")",
                "Index('ix_items_lower_title', func.lower(ITEMS.c.title), unique=True)",
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))

    base_cols: list[tuple[Any, ...]] = [
        ("public", "items", "id", "integer", False, False),
        ("public", "items", "title", "text", True, False),
        ("public", "items", "code", "character varying(20)", True, False),
        ("public", "items", "short_code", "character varying(3)", True, False),
        ("public", "items", "note", "text", False, False),
        ("public", "items", "count", "int8", True, False),
        ("public", "items", "active", "bool", True, False),
        ("public", "items", "amount", "numeric(10, 2)", True, False),
        ("public", "items", "created_at", "timestamptz", True, False),
        ("public", "items", "slug", "character varying(32)", True, False),
        ("public", "items", "email", "character varying(255)", False, False),
        ("public", "items", "status", "public.item_status", True, False),
        ("public", "items", "role_tag", "character varying(32)", False, False),
        ("public", "items", "price", "int4", True, False),
    ]
    # Constraints declared by the older metadata itself (with auto-generated PG names).
    base_unique_constraints = [
        ("public", "items", "items_slug_key", ("slug",), "UNIQUE (slug)"),
        (
            "public",
            "items",
            "items_short_code_code_key",
            ("short_code", "code"),
            "UNIQUE (short_code, code)",
        ),
    ]
    base_unique_indexes = [
        (
            "public",
            "items",
            "auto_ix_email_uniq",
            ("email",),
            "CREATE UNIQUE INDEX auto_ix_email_uniq ON public.items USING btree (email)",
            "",
        ),
        (
            "public",
            "items",
            "auto_ix_lower_title",
            ("lower((title)::text)",),
            "CREATE UNIQUE INDEX auto_ix_lower_title ON public.items (lower((title)::text))",
            "",
        ),
    ]
    base_checks = [
        ("public", "items", "items_price_ck", "CHECK ((price >= (0)::numeric(10, 2)))"),
        (
            "public",
            "items",
            "items_status_ck",
            "CHECK (((status)::text = ANY "
            "(ARRAY[('Open'::character varying)::text, ('Closed'::character varying)::text])))",
        ),
        (
            "public",
            "items",
            "items_role_tag_ck",
            "CHECK (((role_tag)::text = ANY (ARRAY['a  b'::text, '(admin)'::text])))",
        ),
        # PG auto-generated NOT NULL check constraint on non-nullable column must be ignored.
        ("public", "items", "items_title_not_null", "CHECK ((title IS NOT NULL))"),
    ]

    def run_case(
        *,
        columns: list[tuple[Any, ...]] | None = None,
        unique_constraints: list[tuple[Any, ...]] | None = None,
        unique_indexes: list[tuple[Any, ...]] | None = None,
        checks: list[tuple[Any, ...]] | None = None,
    ) -> tuple[int, dict[str, Any], str]:
        state: dict[str, Any] = {
            "has_ver_table": True,
            "revs": ["r2newer"],
            "columns": list(base_cols if columns is None else columns),
            "enums": {("public", "item_status"): ["Open", "Closed"]},
            "unique_constraints": list(
                base_unique_constraints if unique_constraints is None else unique_constraints
            ),
            "unique_indexes": list(
                base_unique_indexes if unique_indexes is None else unique_indexes
            ),
            "checks": list(base_checks if checks is None else checks),
        }
        calls = _install_start_schema_db(monkeypatch, state)
        capsys.readouterr()
        rc = _run_delivery_cli(
            monkeypatch,
            [
                "start-schema",
                "--database-url",
                _GATE_URL,
                "--alembic-config",
                alembic_ini,
                "--metadata",
                "drift_meta:METADATA",
                "--json",
            ],
        )
        captured = capsys.readouterr()
        assert calls == []
        payload = json.loads(captured.out.strip().splitlines()[-1])
        return rc, payload, captured.err

    def replace_col(col_name: str, new_type: str, needs_val: bool) -> list[tuple[Any, ...]]:
        return [
            ("public", "items", col_name, new_type, needs_val, False) if r[2] == col_name else r
            for r in base_cols
        ]

    # Baseline with Postgres/SQLite alias normalization + own declared constraints exits 0.
    rc, payload, _ = run_case()
    assert rc == 0 and payload["action"] == "skipped_compatible"

    # --- 6 BLOCKED WRITE-REFUSING DRIFT CASES ---

    # 1a. Column type changed: text -> integer.
    rc, payload, err = run_case(columns=replace_col("title", "integer", True))
    assert rc == 1 and "public.items.title" in err and "integer" in err

    # 1b. Incompatible timestamp / numeric precision narrowing.
    rc, _, err = run_case(columns=replace_col("created_at", "timestamp without time zone", True))
    assert rc == 1 and "public.items.created_at" in err
    rc, _, err = run_case(columns=replace_col("amount", "numeric(10, 4)", True))
    assert rc == 1 and "public.items.amount" in err

    # 2. Column string length narrowed: text -> varchar(3) and varchar(20) -> varchar(3).
    rc, _, err = run_case(columns=replace_col("title", "character varying(3)", True))
    assert rc == 1 and "public.items.title" in err and "narrowed" in err
    rc, _, err = run_case(columns=replace_col("code", "character varying(3)", True))
    assert rc == 1 and "public.items.code" in err and "narrowed" in err

    # 3. Nullable column changed to NOT NULL without a server_default.
    rc, _, err = run_case(columns=replace_col("note", "text", True))
    assert rc == 1 and "public.items.note" in err and "NOT NULL" in err

    # 4. New UNIQUE constraint added on an older table (and NULLS NOT DISTINCT upgrade).
    rc, _, err = run_case(
        unique_constraints=[
            *base_unique_constraints,
            ("public", "items", "uq_items_title_new", ("title",), "UNIQUE (title)"),
        ]
    )
    assert rc == 1 and "uq_items_title_new" in err and "public.items" in err
    rc, _, err = run_case(
        unique_constraints=[
            ("public", "items", "items_slug_nnd", ("slug",), "UNIQUE NULLS NOT DISTINCT (slug)"),
            base_unique_constraints[1],
        ]
    )
    assert rc == 1 and "items_slug_nnd" in err

    # 5. New unique index added on an older table (plain + partial + expression).
    for idx_row in (
        (
            "public",
            "items",
            "ix_items_note_uniq",
            ("note",),
            "CREATE UNIQUE INDEX ix_items_note_uniq ON public.items USING btree (note)",
            "",
        ),
        (
            "public",
            "items",
            "ix_items_title_partial",
            ("title",),
            "CREATE UNIQUE INDEX ix_items_title_partial ON public.items (title) WHERE active",
            "active",
        ),
        (
            "public",
            "items",
            "ix_items_code_lower",
            ("lower((code)::text)",),
            "CREATE UNIQUE INDEX ix_items_code_lower ON public.items (lower((code)::text))",
            "",
        ),
    ):
        rc, _, err = run_case(unique_indexes=[*base_unique_indexes, idx_row])
        assert rc == 1 and idx_row[2] in err and "public.items" in err

    # 6. New CHECK constraint added on an older table (including custom *_not_null,
    # PG-named <table>_<col>_not_null on a NULLABLE column, and altered literal whitespace/parens).
    for chk_row in (
        ("public", "items", "ck_items_title_len", "CHECK ((char_length(title) >= 5))"),
        ("public", "items", "ck_items_note_not_null", "CHECK ((note IS NOT NULL))"),
        ("public", "items", "items_note_not_null", "CHECK ((note IS NOT NULL))"),
        (
            "public",
            "items",
            "items_role_tag_ws_ck",
            "CHECK (((role_tag)::text = ANY (ARRAY['a b'::text, 'admin'::text])))",
        ),
    ):
        rc, _, err = run_case(checks=[*base_checks, chk_row])
        assert rc == 1 and chk_row[2] in err and "public.items" in err

    # ReDoS regression: unclosed ARRAY[...] literal must fail fast (< 50 ms).
    redos_expr = "x = any(array[" + "'a'" * 30
    started = time.perf_counter()
    rc, _, err = run_case(checks=[*base_checks, ("public", "items", "ck_redos", redos_expr)])
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    assert rc == 1 and "ck_redos" in err and elapsed_ms < 50.0, f"elapsed={elapsed_ms:.1f}ms"

    # --- 4 ALLOWED COUNTER-EXAMPLES ---

    # Counter-example 1: Added nullable column and NOT NULL column WITH server_default.
    rc, payload, _ = run_case(
        columns=[
            *base_cols,
            ("public", "items", "extra_nullable", "text", False, False),
            ("public", "items", "extra_defaulted", "text", False, False),
        ]
    )
    assert rc == 0 and payload["action"] == "skipped_compatible"

    # Counter-example 2: Added new table (even with its own UNIQUE, unique index, CHECK).
    rc, payload, _ = run_case(
        columns=[
            *base_cols,
            ("public", "new_table", "id", "integer", True, False),
            ("public", "new_table", "code", "text", True, False),
        ],
        unique_constraints=[
            *base_unique_constraints,
            ("public", "new_table", "uq_new_code", ("code",), "UNIQUE (code)"),
        ],
        unique_indexes=[
            *base_unique_indexes,
            (
                "public",
                "new_table",
                "ix_new_code",
                ("code",),
                "CREATE UNIQUE INDEX ix_new_code ON public.new_table (code)",
                "",
            ),
        ],
        checks=[
            *base_checks,
            ("public", "new_table", "ck_new_id", "CHECK ((id > 0))"),
        ],
    )
    assert rc == 0 and payload["action"] == "skipped_compatible"

    # Counter-example 3: Added non-unique index (excluded by pg_index indisunique query).
    rc, payload, _ = run_case(unique_indexes=base_unique_indexes)
    assert rc == 0 and payload["action"] == "skipped_compatible"

    # Counter-example 4: Widened column string length (varchar(3)->varchar(20), varchar(20)->text)
    # and widened numeric(10,2)->numeric(12,4).
    widened_cols = [
        ("public", "items", "short_code", "character varying(20)", True, False)
        if r[2] == "short_code"
        else ("public", "items", "code", "text", True, False)
        if r[2] == "code"
        else ("public", "items", "amount", "numeric(12, 4)", True, False)
        if r[2] == "amount"
        else r
        for r in base_cols
    ]
    rc, payload, _ = run_case(columns=widened_cols)
    assert rc == 0 and payload["action"] == "skipped_compatible"


def test_start_schema_canonicalizes_unmatched_checks_via_pg_savepoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """PRRT_kwDOTY84x87KRTyd: unmatched declared CHECKs are deparsed by PG in rolled-back
    pg_temp savepoints; read-only/privilege errors fall back cleanly without exit 3.
    """
    alembic_ini = _write_real_alembic_project(tmp_path, ("0001_init",))
    (tmp_path / "pg_chk_meta.py").write_text(
        "\n".join(
            [
                "from sqlalchemy import (",
                "    CheckConstraint, Column, Enum, Integer, MetaData, String, Table, Text,",
                ")",
                "METADATA = MetaData()",
                "Table(",
                "    'orders',",
                "    METADATA,",
                "    Column('id', Integer, primary_key=True),",
                "    Column('kind', Enum('stock', 'limit', name='order_kind'), nullable=False),",
                "    Column('amount', Integer, nullable=False),",
                "    Column('title', String(80), nullable=False),",
                "    Column('note', Text, nullable=True),",
                "    CheckConstraint(\"note is null or note in ('a', 'b')\", name='note_values'),",
                "    CheckConstraint(",
                "        \"kind <> 'stock' or amount between 1 and 10\", name='stock_amount'",
                "    ),",
                "    CheckConstraint(\"title <> '' and length(title) <= 80\", name='title_len'),",
                ")",
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))

    pg_deparsed = {
        "note is null or note in ('a', 'b')": (
            "CHECK (((note IS NULL) OR (note = ANY (ARRAY['a'::text, 'b'::text]))))"
        ),
        "kind <> 'stock' or amount between 1 and 10": (
            "CHECK (((kind <> 'stock'::public.order_kind) OR ((amount >= 1) AND (amount <= 10))))"
        ),
        "title <> '' and length(title) <= 80": (
            "CHECK ((((title)::text <> ''::text) AND (length((title)::text) <= 80)))"
        ),
    }

    def run_pg_case(
        live_checks: list[tuple[str, str, str, str]],
        *,
        temp_table_error: Exception | None = None,
    ) -> tuple[int, dict[str, Any], str, dict[str, Any]]:
        trace: dict[str, Any] = {
            "connect_options": [],
            "canon_sql": [],
            "rollbacks": 0,
            "commits": 0,
            "closes": 0,
        }

        class _Cur(AbstractContextManager["_Cur"]):
            def __init__(self, *, is_canon: bool) -> None:
                self._is_canon = is_canon
                self._rows: list[tuple[Any, ...]] = []
                self._last_check_raw = ""

            def __exit__(self, *args: object) -> bool:
                return False

            def execute(self, sql: str) -> None:
                if self._is_canon:
                    trace["canon_sql"].append(sql)
                    if sql.startswith("CREATE TEMP TABLE") and temp_table_error is not None:
                        raise temp_table_error
                    if sql.startswith("ALTER TABLE") and "CHECK (" in sql:
                        self._last_check_raw = sql.split("CHECK (", 1)[1].rsplit(")", 1)[0]
                    elif "pg_get_constraintdef" in sql:
                        self._rows = [(pg_deparsed[self._last_check_raw],)]
                    else:
                        self._rows = []
                    return
                if "pg_enum" in sql:
                    self._rows = [
                        ("public", "order_kind", "stock", False),
                        ("public", "order_kind", "limit", False),
                    ]
                elif "contype = 'u'" in sql or "contype = 'f'" in sql or "pg_index" in sql:
                    self._rows = []
                elif "contype = 'c'" in sql:
                    self._rows = list(live_checks)
                elif "format_type" in sql:
                    self._rows = [
                        ("public", "orders", "id", "integer", False, False),
                        ("public", "orders", "kind", "public.order_kind", True, False),
                        ("public", "orders", "amount", "integer", True, False),
                        ("public", "orders", "title", "character varying(80)", True, False),
                        ("public", "orders", "note", "text", False, False),
                    ]
                elif "to_regclass" in sql:
                    self._rows = [("public.alembic_version",)]
                elif "alembic_version" in sql:
                    self._rows = [("r2newer",)]
                else:
                    self._rows = [(1,)]

            def fetchall(self) -> list[tuple[Any, ...]]:
                return list(self._rows)

            def fetchone(self) -> tuple[Any, ...]:
                return self._rows[0]

        class _Conn(AbstractContextManager["_Conn"]):
            def __init__(self, *, is_canon: bool) -> None:
                self._is_canon = is_canon

            def __exit__(self, *args: object) -> bool:
                return False

            def cursor(self) -> _Cur:
                return _Cur(is_canon=self._is_canon)

            def rollback(self) -> None:
                if self._is_canon:
                    trace["rollbacks"] += 1

            def commit(self) -> None:
                if self._is_canon:
                    trace["commits"] += 1

            def close(self) -> None:
                if self._is_canon:
                    trace["closes"] += 1

        def _connect(*_args: object, **kwargs: object) -> _Conn:
            opts = str(kwargs.get("options", ""))
            trace["connect_options"].append(opts)
            is_canon = "default_transaction_read_only=on" not in opts
            return _Conn(is_canon=is_canon)

        monkeypatch.setattr(psycopg, "connect", _connect)
        capsys.readouterr()
        rc = _run_delivery_cli(
            monkeypatch,
            [
                "start-schema",
                "--database-url",
                _GATE_URL,
                "--alembic-config",
                alembic_ini,
                "--metadata",
                "pg_chk_meta:METADATA",
                "--json",
            ],
        )
        captured = capsys.readouterr()
        return rc, json.loads(captured.out.strip().splitlines()[-1]), captured.err, trace

    base_live_checks = [
        ("public", "orders", "note_values", pg_deparsed["note is null or note in ('a', 'b')"]),
        (
            "public",
            "orders",
            "stock_amount",
            pg_deparsed["kind <> 'stock' or amount between 1 and 10"],
        ),
        ("public", "orders", "title_len", pg_deparsed["title <> '' and length(title) <= 80"]),
    ]

    # All 3 PG 16 deparsed checks match via rolled-back pg_temp savepoints -> exit 0.
    rc, payload, _err, trace = run_pg_case(base_live_checks)
    assert rc == 0 and payload["action"] == "skipped_compatible"
    assert len(trace["connect_options"]) == 3
    assert "default_transaction_read_only=on" in trace["connect_options"][0]
    assert "default_transaction_read_only=on" in trace["connect_options"][1]
    assert "default_transaction_read_only=on" not in trace["connect_options"][2]
    assert trace["commits"] == 0 and trace["rollbacks"] == 1 and trace["closes"] == 1
    assert any(
        s == 'CREATE TEMP TABLE pg_temp."_sdk_check_cmp" (LIKE "public"."orders") ON COMMIT DROP'
        for s in trace["canon_sql"]
    )
    assert trace["canon_sql"].count("SAVEPOINT _sdk_check_sp") == 3
    assert trace["canon_sql"].count("ROLLBACK TO SAVEPOINT _sdk_check_sp") == 3
    assert trace["canon_sql"].count("SET LOCAL search_path TO pg_catalog") == 3

    # Genuinely new extra CHECK constraint still blocks (and does not blame the 3 matched checks).
    rc, _payload, err, _trace = run_pg_case(
        [*base_live_checks, ("public", "orders", "ck_orders_extra", "CHECK ((amount < 5))")]
    )
    assert rc == 1 and "ck_orders_extra" in err
    for matched in ("note_values", "stock_amount", "title_len"):
        assert matched not in err

    # ReadOnlySqlTransaction / InsufficientPrivilege fall back gracefully (exit 1, not exit 3).
    for exc in (
        psycopg.errors.ReadOnlySqlTransaction("read-only transaction"),
        psycopg.errors.InsufficientPrivilege("permission denied to create temporary tables"),
    ):
        rc, _payload, err, trace = run_pg_case(base_live_checks, temp_table_error=exc)
        assert rc == 1 and "note_values" in err
        assert trace["commits"] == 0 and trace["rollbacks"] == 1 and trace["closes"] == 1


def test_start_schema_blocks_new_foreign_keys_and_dropped_server_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#489: block new FKs on model tables, NO ACTION/RESTRICT FKs from extra tables,
    and dropped server defaults (including serial PK defaults) on NOT NULL columns.
    """
    alembic_ini = _write_real_alembic_project(tmp_path, ("0001_init",))
    (tmp_path / "fk_def_meta.py").write_text(
        "\n".join(
            [
                "from sqlalchemy import (",
                "    BigInteger, CheckConstraint, Column, Computed, ForeignKey,",
                "    ForeignKeyConstraint, Identity, Integer, MetaData, String, Table, Text, text,",
                ")",
                "METADATA = MetaData()",
                "USERS = Table(",
                "    'users',",
                "    METADATA,",
                "    Column('id', Integer, primary_key=True),",
                "    Column('email', String(80), nullable=False),",
                "    Column('role', String(20), nullable=False, server_default=text(\"'user'\")),",
                "    Column('score', Integer, nullable=False),",
                "    Column('note', Text, nullable=True),",
                "    CheckConstraint(",
                "        \"note IS NULL OR note IN ('a', 'b')\", name='ck_users_note'",
                "    ),",
                "    CheckConstraint('score BETWEEN 0 AND 100', name='ck_users_score'),",
                "    CheckConstraint('length(email) <= 80', name='ck_users_email_len'),",
                ")",
                "POSTS = Table(",
                "    'posts',",
                "    METADATA,",
                "    Column('id', BigInteger, Identity(), primary_key=True),",
                "    Column('user_id', Integer, ForeignKey('users.id'), nullable=False),",
                "    Column('title', Text, nullable=False),",
                "    Column('title_len', Integer, Computed('length(title)'), nullable=False),",
                ")",
                "TAGS = Table(",
                "    'tags',",
                "    METADATA,",
                "    Column('id', Integer, primary_key=True, autoincrement=False),",
                "    Column('a', Integer, nullable=False),",
                "    Column('b', Integer, nullable=False),",
                "    ForeignKeyConstraint(['a', 'b'], ['users.id', 'users.score']),",
                ")",
                "USER_ROLES = Table(",
                "    'user_roles',",
                "    METADATA,",
                "    Column('user_id', Integer, ForeignKey('users.id'), primary_key=True),",
                "    Column('role_id', Integer, primary_key=True),",
                ")",
                "USER_PROFILES = Table(",
                "    'user_profiles',",
                "    METADATA,",
                "    Column('user_id', Integer, ForeignKey('users.id'), primary_key=True),",
                ")",
                "AUTH_USERS = Table(",
                "    'auth_users',",
                "    METADATA,",
                "    Column('id', Integer, primary_key=True),",
                "    schema='auth',",
                ")",
                "AUTH_TOKENS = Table(",
                "    'auth_tokens',",
                "    METADATA,",
                "    Column('id', Integer, primary_key=True),",
                "    Column('auth_user_id', Integer, ForeignKey('auth_users.id'), nullable=False),",
                "    Column('owner_id', Integer, ForeignKey(USERS.c.id), nullable=False),",
                "    schema='auth',",
                ")",
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))

    base_cols: list[tuple[Any, ...]] = [
        ("public", "users", "id", "integer", False, False),
        ("public", "users", "email", "character varying(80)", True, False),
        ("public", "users", "role", "character varying(20)", False, False),
        ("public", "users", "score", "integer", True, False),
        ("public", "users", "note", "text", False, False),
        ("public", "posts", "id", "bigint", False, False),
        ("public", "posts", "user_id", "integer", True, False),
        ("public", "posts", "title", "text", True, False),
        ("public", "posts", "title_len", "integer", False, False),
        # No false positive for autoincrement=False, composite PK, or FK PK with needs_value=True.
        ("public", "tags", "id", "integer", True, False),
        ("public", "tags", "a", "integer", True, False),
        ("public", "tags", "b", "integer", True, False),
        ("public", "user_roles", "user_id", "integer", True, False),
        ("public", "user_roles", "role_id", "integer", True, False),
        ("public", "user_profiles", "user_id", "integer", True, False),
        ("auth", "auth_users", "id", "integer", False, False),
        ("auth", "auth_tokens", "id", "integer", False, False),
        ("auth", "auth_tokens", "auth_user_id", "integer", True, False),
        ("auth", "auth_tokens", "owner_id", "integer", True, False),
    ]
    base_fks: list[tuple[Any, ...]] = [
        ("public", "posts", "posts_user_id_fkey", ("user_id",), "public", "users", ("id",), "a"),
        (
            "public",
            "tags",
            "tags_a_b_fkey",
            ("a", "b"),
            "public",
            "users",
            ("id", "score"),
            "a",
        ),
        (
            "public",
            "user_roles",
            "user_roles_user_id_fkey",
            ("user_id",),
            "public",
            "users",
            ("id",),
            "a",
        ),
        (
            "public",
            "user_profiles",
            "user_profiles_user_id_fkey",
            ("user_id",),
            "public",
            "users",
            ("id",),
            "a",
        ),
        (
            "auth",
            "auth_tokens",
            "auth_tokens_auth_user_id_fkey",
            ("auth_user_id",),
            "auth",
            "auth_users",
            ("id",),
            "a",
        ),
        (
            "auth",
            "auth_tokens",
            "auth_tokens_owner_id_fkey",
            ("owner_id",),
            "public",
            "users",
            ("id",),
            "a",
        ),
    ]
    base_checks: list[tuple[Any, ...]] = [
        (
            "public",
            "users",
            "ck_users_note",
            "CHECK (((note IS NULL) OR (note = ANY (ARRAY['a'::text, 'b'::text]))))",
        ),
        ("public", "users", "ck_users_score", "CHECK (((score >= 0) AND (score <= 100)))"),
        ("public", "users", "ck_users_email_len", "CHECK ((length((email)::text) <= 80))"),
    ]
    pg_deparsed = {
        "note IS NULL OR note IN ('a', 'b')": (
            "CHECK (((note IS NULL) OR (note = ANY (ARRAY['a'::text, 'b'::text]))))"
        ),
        "score BETWEEN 0 AND 100": "CHECK (((score >= 0) AND (score <= 100)))",
        "length(email) <= 80": "CHECK ((length((email)::text) <= 80))",
    }

    def run_case(
        *,
        columns: list[tuple[Any, ...]] | None = None,
        foreign_keys: list[tuple[Any, ...]] | None = None,
        checks: list[tuple[Any, ...]] | None = None,
        extra_args: Sequence[str] = (),
    ) -> tuple[int, dict[str, Any], str]:
        state: dict[str, Any] = {
            "has_ver_table": True,
            "revs": ["0005_api_keys"],
            "columns": list(base_cols if columns is None else columns),
            "enums": {},
            "unique_constraints": [],
            "unique_indexes": [],
            "checks": list(base_checks if checks is None else checks),
            "foreign_keys": list(base_fks if foreign_keys is None else foreign_keys),
            "pg_deparsed": pg_deparsed,
        }
        calls = _install_start_schema_db(monkeypatch, state)
        capsys.readouterr()
        rc = _run_delivery_cli(
            monkeypatch,
            [
                "start-schema",
                "--database-url",
                _GATE_URL,
                "--alembic-config",
                alembic_ini,
                "--metadata",
                "fk_def_meta:METADATA",
                "--json",
                *extra_args,
            ],
        )
        captured = capsys.readouterr()
        assert calls == []
        return rc, json.loads(captured.out.strip().splitlines()[-1]), captured.err

    # Models + nullable column + ON DELETE CASCADE api_keys child table + IN/BETWEEN/length CHECKs.
    rc, payload, _ = run_case(
        columns=[
            *base_cols,
            ("public", "users", "bio", "text", False, False),
            ("public", "api_keys", "id", "integer", False, False),
            ("public", "api_keys", "user_id", "integer", True, False),
            ("public", "api_key_logs", "id", "integer", False, False),
            ("public", "api_key_logs", "api_key_id", "integer", True, False),
        ],
        foreign_keys=[
            *base_fks,
            (
                "public",
                "api_keys",
                "api_keys_user_id_fkey",
                ("user_id",),
                "public",
                "users",
                ("id",),
                "c",
            ),
            # SET NULL from extra child table is also allowed.
            (
                "public",
                "api_keys",
                "api_keys_post_id_fkey",
                ("post_id",),
                "public",
                "posts",
                ("id",),
                "n",
            ),
            # NO ACTION FK between two extra tables does not block deletes on model tables.
            (
                "public",
                "api_key_logs",
                "api_key_logs_api_key_id_fkey",
                ("api_key_id",),
                "public",
                "api_keys",
                ("id",),
                "a",
            ),
        ],
    )
    assert rc == 0 and payload["action"] == "skipped_compatible"
    assert "foreign_keys" in payload["report"]["checked"]
    assert "server_defaults" in payload["report"]["checked"]

    # (a) New FK on a model table (single, composite, self-ref, wrong column order) -> blocked.
    for new_fk, expected_fragment in (
        (
            (
                "public",
                "posts",
                "fk_posts_reviewer",
                ("reviewer_id",),
                "public",
                "users",
                ("id",),
                "c",
            ),
            "fk_posts_reviewer on public.posts (reviewer_id) -> public.users (id)",
        ),
        (
            (
                "public",
                "users",
                "fk_users_parent",
                ("parent_id",),
                "public",
                "users",
                ("id",),
                "a",
            ),
            "fk_users_parent on public.users (parent_id) -> public.users (id)",
        ),
        (
            (
                "public",
                "tags",
                "fk_tags_swapped",
                ("a", "b"),
                "public",
                "users",
                ("score", "id"),
                "a",
            ),
            "fk_tags_swapped on public.tags (a, b) -> public.users (score, id)",
        ),
    ):
        rc, _, err = run_case(foreign_keys=[*base_fks, new_fk])
        assert rc == 1 and expected_fragment in err

    # (b) NO ACTION ('a') or RESTRICT ('r') FK from an extra table (same/other schema) -> blocked.
    for action in ("a", "r"):
        rc, _, err = run_case(
            columns=[*base_cols, ("audit", "events", "user_id", "integer", True, False)],
            foreign_keys=[
                *base_fks,
                (
                    "audit",
                    "events",
                    f"fk_events_user_{action}",
                    ("user_id",),
                    "public",
                    "users",
                    ("id",),
                    action,
                ),
            ],
        )
        assert rc == 1
        assert (
            f"fk_events_user_{action} on audit.events referencing public.users blocks deletes"
            in err
        )

    # --ignore-table skips FKs originating from the ignored extra table.
    rc, payload, _ = run_case(
        columns=[*base_cols, ("audit", "events", "user_id", "integer", True, False)],
        foreign_keys=[
            *base_fks,
            ("audit", "events", "fk_events_user_a", ("user_id",), "public", "users", ("id",), "a"),
        ],
        extra_args=("--ignore-table", "audit.events"),
    )
    assert rc == 0 and payload["action"] == "skipped_compatible"

    # (c) Dropped server default on NOT NULL column: server_default, serial PK, Identity, Computed.
    for schema, table, col in (
        ("public", "users", "role"),
        ("public", "users", "id"),
        ("public", "posts", "id"),
        ("public", "posts", "title_len"),
    ):
        mutated = [
            (s, t, c, typ, True, ext)
            if (s, t, c) == (schema, table, col)
            else (s, t, c, typ, n, ext)
            for s, t, c, typ, n, ext in base_cols
        ]
        rc, _, err = run_case(columns=mutated)
        assert rc == 1
        assert f"dropped server default on NOT NULL column {schema}.{table}.{col}" in err

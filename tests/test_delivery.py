"""Black-box tests for `infra2_sdk.delivery` policies, hooks, polling, and check-schema CLI."""

from __future__ import annotations

import json
import runpy
import sys
import threading
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import psycopg
import pytest

from infra2_sdk import delivery
from infra2_sdk.delivery import CELL_POLICIES, CellPolicy, CheckRow, RuntimeHooksManifest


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
    assert {"preview.operation", "staging.operation", "prod.operation"} <= set(smoke_cells)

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


def test_check_hooks_cli_and_invalid_subcommand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert "CellOverrides" not in dir(delivery) and "OverrideReason" not in dir(delivery)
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
    assert _run_delivery_cli(monkeypatch, ["run-cell"]) == 2
    capsys.readouterr()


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
                "abcdef1",
                "--timeout-seconds",
                "2.0",
                "--interval-seconds",
                "0.02",
            ],
        )
        assert rc_ok == 0
        assert json.loads(capsys.readouterr().out)["ok"] is True

        # Reject 200 HTML SSO login page, empty JSON {}, and unhealthy status.
        for bad_body, bad_ctype in (
            (b"<html><body>SSO Login</body></html>", "text/html"),
            (b"{}", "application/json"),
            (b'{"status":"unhealthy"}', "application/json"),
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
            assert json.loads(bad_out)["ok"] is False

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
            if "pg_enum" in sql:
                self._rows = [
                    ("public", CANARY_CAPABILITY_ENUM_NAME, lbl) for lbl in state["enum_labels"]
                ]
            elif "pg_class" in sql and "format_type" in sql:
                self._rows = [
                    ("public", "todos", "id", "integer"),
                    ("public", "todos", "title", "text"),
                    ("public", "todos", "completed", "boolean"),
                    ("public", "todos", "capability", CANARY_CAPABILITY_ENUM_NAME),
                    ("public", "todos", "created_at", "timestamp with time zone"),
                    ("other_app", "unrelated", "id", "integer"),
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
"""


def _gate_state() -> dict[str, Any]:
    return {
        "columns": [
            ("public", "todos", "id", "integer"),
            ("public", "todos", "title", "text"),
            ("public", "todos", "done", "boolean"),
            ("public", "todos", "kind", "todo_kind"),
        ],
        "enums": {("public", "todo_kind"): ["a", "b"]},
        "rev": "rev-1",
        "heads": ["rev-1"],
        "connects": 0,
    }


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
            if "pg_enum" in sql:
                self._rows = [
                    (schema, name, label)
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


_GATE_URL = "postgresql://u:p@127.0.0.1:5432/db"
_GATE_META = ["--metadata", "gate_meta:METADATA"]


def test_schema_gate_decision_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The five rules of `check-schema`: exit code, rollback class and blocking reason."""
    state = _gate_state()
    alembic_ini = _install_gate_fakes(monkeypatch, tmp_path, state)
    managed = ["--alembic-config", alembic_ini]

    def run(*extra: str) -> tuple[int, dict[str, Any]]:
        capsys.readouterr()
        code = _run_delivery_cli(
            monkeypatch, ["check-schema", "--database-url", _GATE_URL, "--json", *extra]
        )
        out = capsys.readouterr().out.strip().splitlines()
        return code, (json.loads(out[-1]) if out else {})

    # Rule 1: no metadata and no Alembic configuration. Nothing to compare: exit 3, no connection.
    code, _ = run()
    assert code == 3
    assert state["connects"] == 0

    # Rule 5: the database agrees with the code. Class A, exit 0. The report says what it compared.
    code, report = run(*_GATE_META)
    assert (code, report["rollback_class"], report["blocking_reason"]) == (0, "A", "")
    assert report["migrations_managed"] is False
    assert report["checked"] == ["tables", "columns", "enum_labels"]

    # Rule 5: a table that the code does not know, and no migration to run. Reported, not blocked.
    state["columns"].append(("public", "legacy", "id", "integer"))
    code, report = run(*_GATE_META)
    assert (code, report["rollback_class"]) == (0, "A")
    assert report["dropped_tables"] == [["public", "legacy"]]

    # Rule 2: the same table and a pending migration. The migration can remove it: class C, exit 1.
    state["heads"] = ["rev-2"]
    code, report = run(*_GATE_META, *managed)
    assert (code, report["rollback_class"]) == (1, "C")
    assert "public.legacy" in report["blocking_reason"]
    assert report["checked"] == ["tables", "columns", "enum_labels", "alembic_heads"]

    # `--ignore-table` takes the table out of the comparison.
    code, report = run(*_GATE_META, *managed, "--ignore-table", "public.legacy")
    assert (code, report["rollback_class"], report["dropped_tables"]) == (0, "A", [])
    state["columns"].pop()
    state["heads"] = ["rev-1"]

    # Rule 4: the database lacks a column that the code needs.
    state["columns"].remove(("public", "todos", "title", "text"))
    code, report = run(*_GATE_META)
    assert code == 0, "an application with no migration tool makes its own schema"
    code, report = run(*_GATE_META, *managed)
    assert (code, report["rollback_class"]) == (1, "A")
    assert "public.todos.title" in report["blocking_reason"]
    state["heads"] = ["rev-2"]
    code, report = run(*_GATE_META, *managed)
    assert (code, report["blocking_reason"]) == (0, ""), "the pending migration adds the column"
    state["heads"] = ["rev-1"]
    state["columns"].insert(1, ("public", "todos", "title", "text"))

    # Rule 3: the database lacks an enum label that the code needs.
    state["enums"][("public", "todo_kind")] = ["a"]
    code, report = run(*_GATE_META)
    assert code == 1
    assert "todo_kind" in report["blocking_reason"]
    state["heads"] = ["rev-2"]
    code, report = run(*_GATE_META, *managed)
    assert code == 0, "the pending migration adds the label"
    state["enums"][("public", "todo_kind")] = ["a", "b"]

    # An enum type that no column uses does not block, with or without a pending migration.
    state["enums"][("public", "old_kind")] = ["x"]
    code, report = run(*_GATE_META, *managed)
    assert (code, report["rollback_class"]) == (0, "A")

    # An enum type that a column uses, and that the code does not know, blocks a migration.
    state["columns"][1] = ("public", "todos", "title", "old_kind")
    code, report = run(*_GATE_META, *managed)
    assert (code, report["rollback_class"]) == (1, "C")
    assert "old_kind" in report["blocking_reason"]

"""Black-box tests for the `infra2_sdk.delivery` command line: polling, surface probes, the schema
gate and the declared tasks."""

from __future__ import annotations

import json
import runpy
import socket
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import psycopg
import pytest


def _run_delivery_cli(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> int:
    monkeypatch.setattr(sys, "argv", ["infra2_sdk.delivery", *argv])
    try:
        runpy.run_module("infra2_sdk.delivery", run_name="__main__")
        return 0
    except SystemExit as exc:
        return int(exc.code) if exc.code is not None else 0


@pytest.mark.parametrize(
    ("document", "message"),
    [
        ('{"schema_check": {"metadata": "m:ATTR", "unknown_key": 1}}', "unknown_key"),
        ('{"schema_check": "m:ATTR"}', "valid dictionary"),
        ('{"schema_check": {}}', "requires metadata"),
        ('{"schema_chek": {"metadata": "m:ATTR"}}', "has no schema_check"),
        ('[{"schema_check": {"metadata": "m:ATTR"}}]', "is not a JSON object"),
        ("{", "Expecting"),
    ],
)
def test_check_schema_reads_the_schema_check_of_its_manifest_strictly(
    document: str,
    message: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(document, encoding="utf-8")
    rc = _run_delivery_cli(
        monkeypatch,
        ["check-schema", "--database-url", _GATE_URL, "--manifest", str(manifest_path), "--json"],
    )
    assert rc == 3
    assert message in capsys.readouterr().err


def _task(name: str, **changes: object) -> dict[str, object]:
    """A declared task; a change whose value is ``None`` removes the key."""
    task: dict[str, object] = {
        "name": name,
        "command": ["true"],
        "writes": False,
        "needs": ["running_service"],
        "timeout_seconds": 60,
        **changes,
    }
    return {key: value for key, value in task.items() if value is not None}


def _check_tasks(document: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> int:
    path = tmp_path / "tasks.manifest.json"
    text = document if isinstance(document, str) else json.dumps(document)
    path.write_text(text, encoding="utf-8")

    def _no_network(*_a: object, **_k: object) -> None:
        raise AssertionError("check-tasks opened a socket")

    monkeypatch.setattr(socket, "socket", _no_network)
    return _run_delivery_cli(monkeypatch, ["check-tasks", str(path)])


def test_check_tasks_accepts_the_five_tasks_with_no_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tasks = [
        _task("health_probe"),
        _task("schema_check", needs=["database"]),
        _task("app_verify", writes=True, needs=["running_service", "real_llm"]),
        _task("app_benchmark", writes=True, needs=["dataset", "real_provider"]),
        _task("readonly_smoke", needs=[]),
    ]
    assert _check_tasks({"tasks": tasks}, tmp_path, monkeypatch) == 0
    assert capsys.readouterr().out.strip() == (
        "tasks ok: health_probe, schema_check, app_verify, app_benchmark, readonly_smoke"
    )


@pytest.mark.parametrize(
    ("document", "message"),
    [
        ({"tasks": [_task("deploy")]}, "tasks.0.name"),
        ({"tasks": [_task("health_probe", writes=True)]}, "writes must be false"),
        ({"tasks": [_task("schema_check", writes=True)]}, "writes must be false"),
        ({"tasks": [_task("readonly_smoke", writes=True)]}, "writes must be false"),
        ({"tasks": [_task("app_verify", timeout_seconds=None)]}, "tasks.0.timeout_seconds"),
        ({"tasks": [_task("app_verify", timeout_seconds=0)]}, "tasks.0.timeout_seconds"),
        ({"tasks": [_task("app_verify", timeout_seconds=True)]}, "tasks.0.timeout_seconds"),
        ({"tasks": [_task("app_verify", timeout_seconds="60")]}, "tasks.0.timeout_seconds"),
        ({"tasks": [_task("app_verify", writes=None)]}, "tasks.0.writes"),
        ({"tasks": [_task("app_verify", writes="false")]}, "tasks.0.writes"),
        ({"tasks": [_task("app_verify", needs=None)]}, "tasks.0.needs"),
        ({"tasks": [_task("app_verify", needs=["a_database"])]}, "tasks.0.needs.0"),
        ({"tasks": [_task("app_verify", command=[])]}, "tasks.0.command"),
        ({"tasks": [_task("app_verify", command=["sh", " "])]}, "tasks.0.command.1"),
        ({"tasks": [_task("app_verify", write=True)]}, "tasks.0.write"),
        ({"tasks": [_task("health_probe"), _task("health_probe")]}, "declared twice"),
        ({"tasks": []}, "at least 1 item"),
        ({"task": [_task("health_probe")]}, "Field required"),
        ("{", "Invalid JSON"),
    ],
)
def test_check_tasks_refuses_a_wrong_declaration(
    document: object,
    message: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _check_tasks(document, tmp_path, monkeypatch) == 1
    assert message in capsys.readouterr().err


def test_check_tasks_refuses_a_file_that_is_not_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run_delivery_cli(monkeypatch, ["check-tasks", str(tmp_path / "absent.json")]) == 1
    assert "absent.json" in capsys.readouterr().err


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

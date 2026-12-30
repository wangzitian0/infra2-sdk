"""Black-box tests for the `infra2_sdk.delivery` command line: polling, surface probes and the
schema gate."""

from __future__ import annotations

import json
import runpy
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
            elif pg_deparsed and "pg_temp" in sql and "pg_get_constraintdef" in sql:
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
                lambda _c: type(
                    "_S",
                    (),
                    {"get_heads": lambda self: ["rev-2"], "walk_revisions": lambda self: ()},
                )()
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
            elif pg_deparsed and "pg_temp" in sql and "pg_get_constraintdef" in sql:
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
                lambda _cfg: type(
                    "_Script",
                    (),
                    {
                        "get_heads": lambda self: state["heads"],
                        "walk_revisions": lambda self: [
                            type("_R", (), {"revision": rev})() for rev in state["heads"]
                        ],
                    },
                )()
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


def test_the_schema_gate_rounds_its_connect_timeout_up_to_a_whole_second(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:pw@db:5432/appdb")
    seen: list[dict[str, Any]] = []

    def _connect(_dsn: str, **kwargs: Any) -> None:
        seen.append(kwargs)
        raise RuntimeError("database is down")

    (tmp_path / "gate_meta.py").write_text(_GATE_META_MODULE, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(psycopg, "connect", _connect)
    argv = ["check-schema", *_GATE_META, "--timeout", "2.1"]
    assert _run_delivery_cli(monkeypatch, argv) != 0
    assert seen[0]["connect_timeout"] == 3
    assert "-c statement_timeout=3000" in seen[0]["options"]


def test_schema_gate_refuses_removed_snapshot_and_sql_dir_flags_and_missing_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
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
    assert (
        _run_delivery_cli(
            monkeypatch,
            ["check-schema", "--database-url", _GATE_URL, "--manifest", str(sql_only)],
        )
        == 3
    )
    assert "give --metadata or --alembic-config" in capsys.readouterr().err

    # Nothing to compare: the gate says so and does not pass.
    assert _run_delivery_cli(monkeypatch, ["check-schema", "--database-url", _GATE_URL]) == 3
    assert "give --metadata or --alembic-config" in capsys.readouterr().err

    # Removed options are refused by argparse (exit 2).
    snapshot = tmp_path / "base.json"
    for removed, value in (
        ("--write-" + "snapshot", str(snapshot)),
        ("--" + "against", str(snapshot)),
        ("--sql-" + "migrations-dir", str(tmp_path)),
    ):
        assert _run_delivery_cli(monkeypatch, ["check-schema", removed, value]) == 2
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
            elif pg_deparsed and "pg_temp" in sql and "pg_get_constraintdef" in sql:
                val = pg_deparsed.get(getattr(self, "_last_check_raw", ""))
                self._rows = [(val,)] if val else []
            elif "pg_enum" in sql:
                self._rows = [
                    (schema, name, label, False)
                    for (schema, name), labels in state["enums"].items()
                    for label in labels
                ]
            elif "contype = 'f'" in sql:
                self._rows = list(state.get("blocking_fks", []))
            elif "nulls not distinct" in sql.lower():
                self._rows = list(state.get("nnd_unique", []))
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


def _stub_compare_metadata_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub SQLAlchemy engine creation and Alembic compare_metadata for fake-cursor tests."""
    import alembic.autogenerate
    import alembic.migration
    import sqlalchemy

    class _DummyConn(AbstractContextManager["_DummyConn"]):
        def __exit__(self, *args: object) -> bool:
            return False

    class _DummyEngine:
        def connect(self) -> _DummyConn:
            return _DummyConn()

        def dispose(self) -> None:
            return None

    monkeypatch.setattr(sqlalchemy, "create_engine", lambda *_a, **_k: _DummyEngine())
    monkeypatch.setattr(
        alembic.migration.MigrationContext, "configure", staticmethod(lambda *_a, **_k: object())
    )
    monkeypatch.setattr(alembic.autogenerate, "compare_metadata", lambda *_a, **_k: [])


def test_compare_metadata_translation_blocks_drift_and_allows_widening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#489 / #587: run real ``alembic.autogenerate.compare_metadata`` through start-schema CLI."""
    import sqlalchemy

    alembic_ini = _write_real_alembic_project(tmp_path, ("0001_init",))
    (tmp_path / "cmp_meta.py").write_text(
        "\n".join(
            [
                "from sqlalchemy import (",
                "    CHAR, Column, DateTime, ForeignKey, Integer, MetaData,",
                "    Numeric, String, Table, Text, UniqueConstraint,",
                ")",
                "METADATA = MetaData()",
                "ITEMS = Table(",
                "    'items',",
                "    METADATA,",
                "    Column('id', Integer, primary_key=True),",
                "    Column('title', Text, nullable=False),",
                "    Column('code', String(20), nullable=False),",
                "    Column('short_code', String(3), nullable=False),",
                "    Column('fixed', CHAR(4), nullable=False),",
                "    Column('note', Text, nullable=True),",
                "    Column('amount', Numeric(10, 2), nullable=False),",
                "    Column('created_at', DateTime(timezone=False), nullable=False),",
                "    Column('slug', String(32), unique=True, nullable=False),",
                "    UniqueConstraint('code', 'short_code', name='uq_items_codes'),",
                ")",
                "USERS = Table('users', METADATA, Column('id', Integer, primary_key=True))",
                "POSTS = Table(",
                "    'posts',",
                "    METADATA,",
                "    Column('id', Integer, primary_key=True),",
                "    Column('user_id', Integer, ForeignKey('users.id'), nullable=False),",
                "    Column('reviewer_id', Integer, nullable=True),",
                ")",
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
        ("public", "items", "fixed", "character(4)", True, False),
        ("public", "items", "note", "text", False, False),
        ("public", "items", "amount", "numeric(10, 2)", True, False),
        ("public", "items", "created_at", "timestamp", True, False),
        ("public", "items", "slug", "character varying(32)", True, False),
        ("public", "users", "id", "integer", False, False),
        ("public", "posts", "id", "integer", False, False),
        ("public", "posts", "user_id", "integer", True, False),
        ("public", "posts", "reviewer_id", "integer", False, False),
    ]
    base_ddl = [
        """CREATE TABLE items (
            id INTEGER PRIMARY KEY,
            title TEXT NOT NULL,
            code VARCHAR(20) NOT NULL,
            short_code VARCHAR(3) NOT NULL,
            fixed CHAR(4) NOT NULL,
            note TEXT,
            amount NUMERIC(10, 2) NOT NULL,
            created_at DATETIME NOT NULL,
            slug VARCHAR(32) NOT NULL UNIQUE,
            UNIQUE (code, short_code)
        )""",
        "CREATE TABLE users (id INTEGER PRIMARY KEY)",
        "CREATE TABLE posts ("
        "id INTEGER PRIMARY KEY, "
        "user_id INTEGER NOT NULL REFERENCES users(id), "
        "reviewer_id INTEGER)",
        # Extra table & non-unique index must be ignored.
        "CREATE TABLE extra_tbl (id INTEGER PRIMARY KEY, item_id INTEGER REFERENCES items(id))",
        "CREATE INDEX ix_non_unique_note ON items (note)",
    ]

    orig_create_engine = sqlalchemy.create_engine

    def run_sqlite_case(
        ddl: Sequence[str],
        *,
        columns: list[tuple[Any, ...]] | None = None,
    ) -> tuple[int, dict[str, Any], str]:
        engine = orig_create_engine("sqlite://")
        try:
            with engine.begin() as conn:
                for stmt in ddl:
                    conn.execute(sqlalchemy.text(stmt))
            state: dict[str, Any] = {
                "has_ver_table": True,
                "revs": ["0002_future"],
                "columns": list(base_cols if columns is None else columns),
                "enums": {},
                "nnd_unique": [],
                "checks": [],
                "blocking_fks": [],
            }
            _install_start_schema_db(monkeypatch, state)
            with monkeypatch.context() as mp:
                mp.setattr(sqlalchemy, "create_engine", lambda *_a, **_k: engine)
                capsys.readouterr()
                rc = _run_delivery_cli(
                    mp,
                    [
                        "start-schema",
                        "--database-url",
                        _GATE_URL,
                        "--alembic-config",
                        alembic_ini,
                        "--metadata",
                        "cmp_meta:METADATA",
                        "--json",
                    ],
                )
            captured = capsys.readouterr()
            return rc, json.loads(captured.out.strip().splitlines()[-1]), captured.err
        finally:
            engine.dispose()

    # Equal baseline (despite extra table and non-unique index) exits 0.
    rc, payload, _ = run_sqlite_case(base_ddl)
    assert rc == 0 and payload["action"] == "skipped_compatible"

    # Widened varchar(3)->varchar(20), varchar(20)->text, numeric(10,2)->numeric(12,4) allowed.
    widened_ddl = [
        base_ddl[0]
        .replace("short_code VARCHAR(3)", "short_code VARCHAR(20)")
        .replace("code VARCHAR(20)", "code TEXT")
        .replace("amount NUMERIC(10, 2)", "amount NUMERIC(12, 4)"),
        *base_ddl[1:],
    ]
    assert run_sqlite_case(widened_ddl)[0] == 0

    # Extra nullable column allowed.
    assert (
        run_sqlite_case(
            [*base_ddl, "ALTER TABLE items ADD COLUMN extra_opt TEXT"],
            columns=[*base_cols, ("public", "items", "extra_opt", "text", False, False)],
        )[0]
        == 0
    )

    # 1. Type change, length narrowing, numeric precision narrowing, CHAR narrowing.
    rc, _, err = run_sqlite_case(
        [
            base_ddl[0]
            .replace("title TEXT", "title INTEGER")
            .replace("code VARCHAR(20)", "code VARCHAR(3)")
            .replace("amount NUMERIC(10, 2)", "amount NUMERIC(10, 4)")
            .replace("fixed CHAR(4)", "fixed CHAR(2)"),
            *base_ddl[1:],
        ]
    )
    assert rc == 1
    for col in ("title", "code", "amount", "fixed"):
        assert f"public.items.{col}" in err

    # 2. Nullable -> NOT NULL without default (only blocked when DB marks needs_value).
    nn_ddl = [base_ddl[0].replace("note TEXT,", "note TEXT NOT NULL,"), *base_ddl[1:]]
    assert run_sqlite_case(nn_ddl)[0] == 0
    nn_cols = [
        (s, t, c, typ, True, ext) if c == "note" else (s, t, c, typ, n, ext)
        for s, t, c, typ, n, ext in base_cols
    ]
    rc, _, err = run_sqlite_case(nn_ddl, columns=nn_cols)
    assert rc == 1 and "public.items.note" in err and "NOT NULL" in err

    # 3. Extra unique index via real SQLite compare_metadata.
    rc, _, err = run_sqlite_case([*base_ddl, "CREATE UNIQUE INDEX ix_note_uniq ON items (note)"])
    assert rc == 1 and "ix_note_uniq" in err

    # 4. Undeclared FOREIGN KEY on a model table.
    fk_ddl = [
        base_ddl[0],
        base_ddl[1],
        base_ddl[2].replace("reviewer_id INTEGER)", "reviewer_id INTEGER REFERENCES users(id))"),
        *base_ddl[3:],
    ]
    rc, _, err = run_sqlite_case(fk_ddl)
    assert rc == 1 and "FOREIGN KEY" in err and "reviewer_id" in err


def test_start_schema_canonicalizes_unmatched_checks_via_pg_savepoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """PRRT_kwDOTY84x87KRTyd: unmatched declared CHECKs are deparsed by PG in rolled-back
    pg_temp savepoints; read-only/privilege errors fall back cleanly without exit 3.
    """
    _stub_compare_metadata_empty(monkeypatch)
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
                elif "contype = 'f'" in sql or "nulls not distinct" in sql.lower():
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

    # ReDoS regression: unclosed ARRAY[...] literal must fail fast (< 50 ms).
    redos_expr = "x = any(array[" + "'a'" * 30
    started = time.perf_counter()
    rc, _payload, err, _trace = run_pg_case(
        [*base_live_checks, ("public", "orders", "ck_redos", redos_expr)]
    )
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    assert rc == 1 and "ck_redos" in err and elapsed_ms < 50.0, f"elapsed={elapsed_ms:.1f}ms"

    # ReadOnlySqlTransaction / InsufficientPrivilege fall back gracefully (exit 1, not exit 3).
    for exc in (
        psycopg.errors.ReadOnlySqlTransaction("read-only transaction"),
        psycopg.errors.InsufficientPrivilege("permission denied to create temporary tables"),
    ):
        rc, _payload, err, trace = run_pg_case(base_live_checks, temp_table_error=exc)
        assert rc == 1 and "note_values" in err
        assert trace["commits"] == 0 and trace["rollbacks"] == 1 and trace["closes"] == 1


def test_start_schema_supplementary_checks_nnd_blocking_fks_checks_and_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#489: supplementary checks complement compare_metadata for NULLS NOT DISTINCT,
    CHECK constraints, NO ACTION/RESTRICT extra-table FKs, and dropped server defaults.
    """
    _stub_compare_metadata_empty(monkeypatch)
    alembic_ini = _write_real_alembic_project(tmp_path, ("0001_init",))
    (tmp_path / "fk_def_meta.py").write_text(
        "\n".join(
            [
                "from sqlalchemy import (",
                "    BigInteger, CheckConstraint, Column, Computed, ForeignKey,",
                "    Identity, Integer, MetaData, String, Table, Text, UniqueConstraint, text,",
                ")",
                "METADATA = MetaData()",
                "USERS = Table(",
                "    'users',",
                "    METADATA,",
                "    Column('id', Integer, primary_key=True),",
                "    Column('email', String(80), nullable=False),",
                "    Column('role', String(20), nullable=False, server_default=text(\"'user'\")),",
                "    Column('note', Text, nullable=True),",
                "    UniqueConstraint('email', name='uq_users_email'),",
                "    CheckConstraint(",
                "        \"note IS NULL OR note IN ('a', 'b')\", name='ck_users_note'",
                "    ),",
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
        ("public", "users", "note", "text", False, False),
        ("public", "posts", "id", "bigint", False, False),
        ("public", "posts", "user_id", "integer", True, False),
        ("public", "posts", "title", "text", True, False),
        ("public", "posts", "title_len", "integer", False, False),
        # No false positive for autoincrement=False PK with needs_value=True.
        ("public", "tags", "id", "integer", True, False),
    ]
    base_checks: list[tuple[Any, ...]] = [
        (
            "public",
            "users",
            "ck_users_note",
            "CHECK (((note IS NULL) OR (note = ANY (ARRAY['a'::text, 'b'::text]))))",
        ),
        # PG auto-generated NOT NULL check on non-nullable column is ignored.
        ("public", "users", "users_email_not_null", "CHECK ((email IS NOT NULL))"),
    ]
    pg_deparsed = {
        "note IS NULL OR note IN ('a', 'b')": (
            "CHECK (((note IS NULL) OR (note = ANY (ARRAY['a'::text, 'b'::text]))))"
        ),
    }

    def run_case(
        *,
        columns: list[tuple[Any, ...]] | None = None,
        blocking_fks: list[tuple[Any, ...]] = (),  # type: ignore[assignment]
        nnd_unique: list[tuple[Any, ...]] = (),  # type: ignore[assignment]
        checks: list[tuple[Any, ...]] | None = None,
        extra_args: Sequence[str] = (),
    ) -> tuple[int, dict[str, Any], str]:
        state: dict[str, Any] = {
            "has_ver_table": True,
            "revs": ["0005_api_keys"],
            "columns": list(base_cols if columns is None else columns),
            "enums": {},
            "nnd_unique": list(nnd_unique),
            "checks": list(base_checks if checks is None else checks),
            "blocking_fks": list(blocking_fks),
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

    # Baseline with nullable extra column passes.
    rc, payload, _ = run_case(
        columns=[*base_cols, ("public", "users", "bio", "text", False, False)]
    )
    assert rc == 0 and payload["action"] == "skipped_compatible"
    assert "foreign_keys" in payload["report"]["checked"]
    assert "server_defaults" in payload["report"]["checked"]

    # NULLS NOT DISTINCT upgrade on existing UNIQUE constraint is blocked.
    rc, _, err = run_case(nnd_unique=[("public", "users", "users_email_nnd", ("email",), "")])
    assert rc == 1 and "users_email_nnd" in err

    # Extra CHECK constraint (including PG-named *_not_null on nullable column) is blocked.
    for chk_row in (
        ("public", "users", "ck_users_email_len", "CHECK ((char_length(email) >= 5))"),
        ("public", "users", "users_note_not_null", "CHECK ((note IS NOT NULL))"),
    ):
        rc, _, err = run_case(checks=[*base_checks, chk_row])
        assert rc == 1 and chk_row[2] in err

    # NO ACTION / RESTRICT FK from an extra table (same or cross-schema) is blocked.
    for action in ("a", "r"):
        rc, _, err = run_case(
            columns=[*base_cols, ("audit", "events", "user_id", "integer", True, False)],
            blocking_fks=[
                (
                    "audit",
                    "events",
                    f"fk_events_user_{action}",
                    "public",
                    "users",
                    action,
                )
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
        blocking_fks=[("audit", "events", "fk_events_user_a", "public", "users", "a")],
        extra_args=("--ignore-table", "audit.events"),
    )
    assert rc == 0 and payload["action"] == "skipped_compatible"

    # Dropped server default on NOT NULL column: server_default, serial PK, Identity, Computed.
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


def test_schema_gate_pr5_unit_fixes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#489 (SDK-PR5): black-box CLI checks for CHECK %, btrim, numeric/float/array,
    Sequence/FetchedValue, relispartition, null_on_omit, additive UNIQUE/CHECK,
    and same-name unique indexes.
    """
    import alembic.autogenerate
    import alembic.migration
    import sqlalchemy as sa
    from sqlalchemy.dialects import postgresql as pg

    alembic_ini = _write_real_alembic_project(tmp_path, ("0001_init",))
    (tmp_path / "pr5_meta.py").write_text(
        "\n".join(
            [
                "from sqlalchemy import (",
                "    ARRAY, DECIMAL, CheckConstraint, Column, FetchedValue, Float,",
                "    Index, Integer, MetaData, Numeric, Sequence, Table, Text, func, text,",
                ")",
                "METADATA = MetaData()",
                "T = Table(",
                "    'items', METADATA,",
                "    Column('id', Integer, Sequence('items_id_seq'), primary_key=True),",
                "    Column('mail', Text, nullable=False),",
                "    Column('a', Text, nullable=True),",
                "    Column('b', Text, nullable=True),",
                "    Column('num10', Numeric(10), nullable=True),",
                "    Column('dec20', DECIMAL(20), nullable=True),",
                "    Column('flt10', Float(10), nullable=True),",
                "    Column('mat', ARRAY(Integer, dimensions=2), nullable=True),",
                "    Column('fv', Text, nullable=False, server_default=FetchedValue()),",
                "    Column('role', Text, nullable=False, server_default=text(\"'user'\")),",
                "    CheckConstraint(\"mail LIKE '%@%'\", name='ck_mail_like'),",
                "    Index(",
                "        'ix_u_partial', 'a', unique=True, postgresql_where=text('a IS NOT NULL')",
                "    ),",
                "    Index('ix_plain', 'b', unique=False),",
                ")",
                "Index('uq_b_norm', func.lower(func.trim(T.c.b)), unique=True)",
                "PENDING_FV = MetaData()",
                "Table(",
                "    'items', PENDING_FV,",
                "    Column('id', Integer, Sequence('items_id_seq'), primary_key=True),",
                "    Column('fv', Text, nullable=False, server_default=FetchedValue()),",
                ")",
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))

    # Capture compare_type hook passed to MigrationContext.configure by the real CLI.
    captured_cmp_opts: dict[str, Any] = {}
    pending_diffs: list[Any] = []

    class _DummyConn(AbstractContextManager["_DummyConn"]):
        def __exit__(self, *args: object) -> bool:
            return False

    class _DummyEngine:
        def connect(self) -> _DummyConn:
            return _DummyConn()

        def dispose(self) -> None:
            return None

    def _capture_configure(_conn: Any, *, opts: dict[str, Any]) -> object:
        captured_cmp_opts.update(opts)
        return object()

    monkeypatch.setattr(sa, "create_engine", lambda *_a, **_k: _DummyEngine())
    monkeypatch.setattr(alembic.migration.MigrationContext, "configure", _capture_configure)
    monkeypatch.setattr(alembic.autogenerate, "compare_metadata", lambda *_a, **_k: pending_diffs)

    # 7-tuple live rows: id (seq PK), mail, a, b, num10, dec20, flt10, mat, fv, role.
    base_cols: list[tuple[Any, ...]] = [
        ("public", "items", "id", "integer", True, False, False),
        ("public", "items", "mail", "text", True, False, False),
        ("public", "items", "a", "text", False, False, True),
        ("public", "items", "b", "text", False, False, True),
        ("public", "items", "num10", "numeric(10,0)", False, False, True),
        ("public", "items", "dec20", "numeric(20,0)", False, False, True),
        ("public", "items", "flt10", "real", False, False, True),
        ("public", "items", "mat", "integer[]", False, False, True),
        ("public", "items", "fv", "text", True, False, False),
        ("public", "items", "role", "text", False, False, False),
    ]
    base_idx: list[tuple[Any, ...]] = [
        ("public", "items", "ix_u_partial", ("a",), "(a IS NOT NULL)", False),
        ("public", "items", "uq_b_norm", ("lower(btrim((b)::text))",), "", False),
    ]
    base_checks: list[tuple[Any, ...]] = [
        ("public", "items", "ck_mail_like", "CHECK ((mail ~~ '%@%'::text))"),
    ]

    def run_pr5(
        *,
        columns: list[tuple[Any, ...]] = base_cols,
        indexes: list[tuple[Any, ...]] = base_idx,
        checks: list[tuple[Any, ...]] = base_checks,
        diffs: list[Any] = (),  # type: ignore[assignment]
        fail_insert: bool = False,
        cli_cmd: str = "start-schema",
        metadata_spec: str = "pr5_meta:METADATA",
        alembic_rev: str = "0002_future",
    ) -> tuple[int, str, dict[str, Any]]:
        pending_diffs[:] = list(diffs)
        seen: dict[str, Any] = {"sql": [], "sp_sql": []}

        class _Cur(AbstractContextManager["_Cur"]):
            def __init__(self, is_sp: bool) -> None:
                self._is_sp = is_sp
                self._rows: list[tuple[Any, ...]] = []
                self._last_check_raw = ""
                self._last_idx_ddl = ""

            def __exit__(self, *args: object) -> bool:
                return False

            def execute(self, sql: str) -> None:
                if self._is_sp:
                    seen["sp_sql"].append(sql)
                    if fail_insert and sql.startswith("INSERT INTO"):
                        raise psycopg.errors.CheckViolation("new row violates check")
                    if sql.startswith("ALTER TABLE") and "CHECK (" in sql:
                        self._last_check_raw = sql.split("CHECK (", 1)[1].rsplit(")", 1)[0]
                    elif sql.startswith("CREATE UNIQUE INDEX"):
                        self._last_idx_ddl = sql
                    elif "pg_get_constraintdef" in sql:
                        if self._last_check_raw == "mail LIKE '%@%'":
                            self._rows = [("CHECK ((mail ~~ '%@%'::text))",)]
                        else:
                            self._rows = []
                        return
                    elif "pg_index" in sql:
                        if "lower(trim(b))" in self._last_idx_ddl:
                            self._rows = [(["lower(btrim((b)::text))"], "", False)]
                        elif "a IS NOT NULL" in self._last_idx_ddl:
                            self._rows = [(["a"], "(a IS NOT NULL)", False)]
                        else:
                            self._rows = []
                        return
                    self._rows = []
                    return
                seen["sql"].append(sql)
                if "pg_enum" in sql or "contype = 'f'" in sql:
                    self._rows = []
                elif "nulls not distinct" in sql.lower():
                    self._rows = list(indexes)
                elif "contype = 'c'" in sql:
                    self._rows = list(checks)
                elif "format_type" in sql:
                    self._rows = list(columns)
                elif "to_regclass" in sql:
                    self._rows = [("public.alembic_version",)]
                elif "alembic_version" in sql:
                    self._rows = [(alembic_rev,)]
                else:
                    self._rows = [(1,)]

            def fetchall(self) -> list[tuple[Any, ...]]:
                return list(self._rows)

            def fetchone(self) -> tuple[Any, ...]:
                return self._rows[0]

        class _Conn(AbstractContextManager["_Conn"]):
            def __init__(self, is_sp: bool) -> None:
                self._is_sp = is_sp

            def __exit__(self, *args: object) -> bool:
                return False

            def cursor(self) -> _Cur:
                return _Cur(self._is_sp)

            def rollback(self) -> None:
                return None

            def close(self) -> None:
                return None

        monkeypatch.setattr(
            psycopg,
            "connect",
            lambda *_a, **kw: _Conn(
                "default_transaction_read_only=on" not in str(kw.get("options", ""))
            ),
        )
        capsys.readouterr()
        rc = _run_delivery_cli(
            monkeypatch,
            [
                cli_cmd,
                "--database-url",
                _GATE_URL,
                "--alembic-config",
                alembic_ini,
                "--metadata",
                metadata_spec,
                "--json",
            ],
        )
        cap = capsys.readouterr()
        return rc, cap.err + cap.out, seen

    # 1. Baseline: CHECK '%', lower(trim(b)) vs btrim, Sequence PK (needs_value=True),
    #    FetchedValue (not treated as server_default), and SQL guards all pass.
    rc, out, seen = run_pr5()
    assert rc == 0, out
    assert any("mail LIKE '%@%'" in s for s in seen["sp_sql"])
    assert not any("%%@%%" in s for s in seen["sp_sql"])
    tables_sql = next(s for s in seen["sql"] if "format_type" in s)
    checks_sql = next(s for s in seen["sql"] if "contype = 'c'" in s)
    fks_sql = next(s for s in seen["sql"] if "contype = 'f'" in s)
    idx_sql = next(s for s in seen["sql"] if "nulls not distinct" in s.lower())
    assert "NOT c.relispartition" in tables_sql and "typtype = 'd'" in tables_sql
    assert "NOT c.relispartition" in checks_sql and "k.conkey" in checks_sql
    assert "k.conparentid = 0" in fks_sql
    assert "NOT t.relispartition" in idx_sql and "AS is_nnd" in idx_sql

    # Verify compare_type hook semantics captured from the real CLI call.
    cmp_t = captured_cmp_opts["compare_type"]
    assert cmp_t(None, None, None, sa.Numeric(10, 0), sa.Numeric(10)) is False
    assert cmp_t(None, None, None, sa.Numeric(20, 0), sa.DECIMAL(20)) is False
    assert cmp_t(None, None, None, sa.Numeric(20, 2), sa.DECIMAL(20)) is True
    assert cmp_t(None, None, None, pg.REAL(), sa.Float(10)) is False
    assert cmp_t(None, None, None, pg.DOUBLE_PRECISION(), sa.Float(10)) is True
    assert cmp_t(None, None, None, sa.ARRAY(sa.Integer), sa.ARRAY(sa.Integer, dimensions=2)) is None
    assert cmp_t(None, None, None, sa.Integer(), sa.ARRAY(sa.Integer, dimensions=2)) is True

    # Verify widening / narrowing through modify_type diffs.
    assert (
        run_pr5(
            diffs=[
                (
                    "modify_type",
                    "public",
                    "items",
                    "dec20",
                    None,
                    sa.Numeric(22, 2),
                    sa.DECIMAL(20),
                ),
                (
                    "modify_type",
                    "public",
                    "items",
                    "flt10",
                    None,
                    pg.DOUBLE_PRECISION(),
                    sa.Float(10),
                ),
                (
                    "modify_type",
                    "public",
                    "items",
                    "mat",
                    None,
                    sa.ARRAY(sa.String(20)),
                    sa.ARRAY(sa.String(10), dimensions=2),
                ),
            ]
        )[0]
        == 0
    )
    for col, db_t, mod_t in (
        ("dec20", sa.Numeric(20, 2), sa.DECIMAL(20)),
        ("flt10", pg.REAL(), sa.Float(53)),
        ("mat", sa.Integer(), sa.ARRAY(sa.Integer, dimensions=2)),
    ):
        rc, err, _ = run_pr5(diffs=[("modify_type", "public", "items", col, None, db_t, mod_t)])
        assert rc == 1 and f"public.items.{col}" in err

    # 2. check-schema treats bare FetchedValue() as lacking server_default (Class C).
    rc, out, _ = run_pr5(
        columns=[("public", "items", "id", "integer", True, False, False)],
        cli_cmd="check-schema",
        metadata_spec="pr5_meta:PENDING_FV",
        alembic_rev="0000_old",
    )
    assert rc == 1 and "public.items.fv" in out

    # 3. Additive nullable-without-default column + UNIQUE + compatible scoped CHECK passes.
    extra_null_col = [*base_cols, ("public", "items", "c", "text", False, False, True)]
    assert (
        run_pr5(
            columns=extra_null_col,
            indexes=[*base_idx, ("public", "items", "uq_c", ("c",), "", False)],
            checks=[
                *base_checks,
                ("public", "items", "ck_c_len", "CHECK ((c IS NULL OR length(c) > 0))", ("c",)),
            ],
        )[0]
        == 0
    )
    # Counter-examples: column-less CHECK is NOT skipped by additive probe.
    rc, err, _ = run_pr5(
        columns=extra_null_col,
        checks=[*base_checks, ("public", "items", "ck_colless", "CHECK ((1 = 1))", ())],
    )
    assert rc == 1 and "ck_colless" in err
    rc, err, _ = run_pr5(
        columns=extra_null_col,
        checks=[*base_checks, ("public", "items", "ck_c_nn", "CHECK ((c IS NOT NULL))", ("c",))],
        fail_insert=True,
    )
    assert rc == 1 and "ck_c_nn" in err
    rc, err, _ = run_pr5(
        columns=[*base_cols, ("public", "items", "c", "text", False, False, False)],
        indexes=[*base_idx, ("public", "items", "uq_c", ("c",), "", False)],
    )
    assert rc == 1 and "uq_c" in err
    rc, err, _ = run_pr5(
        columns=extra_null_col,
        indexes=[*base_idx, ("public", "items", "uq_c_nnd", ("c",), "", True)],
    )
    assert rc == 1 and "uq_c_nnd" in err
    rc, err, _ = run_pr5(
        indexes=[
            ("public", "items", "ix_u_partial", ("a",), "", False),
            ("public", "items", "uq_b_norm", ("lower(btrim((b)::text))",), "", False),
        ]
    )
    assert rc == 1 and "ix_u_partial" in err
    rc, err, _ = run_pr5(indexes=[*base_idx, ("public", "items", "ix_plain", ("b",), "", False)])
    assert rc == 1 and "ix_plain" in err


def test_schema_gate_live_postgres_16(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Live PostgreSQL 16 black-box ``start-schema`` CLI test covering all SDK-PR5 cases.

    Gated on ``SCHEMA_GATE_TEST_DATABASE_URL`` or ``DATABASE_URL``; skips when unset.
    """
    import os
    import uuid

    dsn = os.environ.get("SCHEMA_GATE_TEST_DATABASE_URL") or os.environ.get("DATABASE_URL") or ""
    if not dsn:
        pytest.skip("SCHEMA_GATE_TEST_DATABASE_URL / DATABASE_URL not set")

    schema = f"sdk_pr5_{uuid.uuid4().hex[:12]}"
    alembic_ini = _write_real_alembic_project(tmp_path, ("0001_init",))
    (tmp_path / "live_pr5_meta.py").write_text(
        "\n".join(
            [
                "from sqlalchemy import (",
                "    ARRAY, DECIMAL, CheckConstraint, Column, DateTime, FetchedValue, Float,",
                "    Index, Integer, MetaData, Numeric, Sequence, Table, Text, func, text,",
                ")",
                f"SCHEMA = {schema!r}",
                "METADATA = MetaData()",
                "ITEMS = Table(",
                "    'items', METADATA,",
                "    Column(",
                "        'id', Integer, Sequence('items_id_seq', schema=SCHEMA), primary_key=True",
                "    ),",
                "    Column('mail', Text, nullable=False),",
                "    Column('b', Text, nullable=True),",
                "    Column('num10', Numeric(10), nullable=True),",
                "    Column('dec20', DECIMAL(20), nullable=True),",
                "    Column('flt10', Float(10), nullable=True),",
                "    Column('mat', ARRAY(Integer, dimensions=2), nullable=True),",
                "    Column('fv', Text, nullable=False, server_default=FetchedValue()),",
                "    Column('a', Text, nullable=True),",
                "    Column('p', Text, nullable=True),",
                "    CheckConstraint(\"mail LIKE '%@%'\", name='ck_mail_like'),",
                "    CheckConstraint(\"p IN ('open', 'closed')\", name='ck_p_in'),",
                "    CheckConstraint('num10 BETWEEN 0 AND 100', name='ck_num10_between'),",
                "    CheckConstraint('char_length(mail) <= 120', name='ck_mail_len'),",
                "    Index('ix_u_part', 'a', unique=True, postgresql_where=text('a IS NOT NULL')),",
                "    Index('ix_plain_p', 'p', unique=False),",
                "    schema=SCHEMA,",
                ")",
                "Index('uq_b_norm', func.lower(func.trim(ITEMS.c.b)), unique=True)",
                "Table(",
                "    'events', METADATA,",
                "    Column('id', Integer, primary_key=True, autoincrement=False),",
                "    Column('created_at', DateTime(timezone=True), primary_key=True),",
                "    schema=SCHEMA,",
                "    postgresql_partition_by='RANGE (created_at)',",
                ")",
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))

    def _exec(stmts: Sequence[str]) -> None:
        with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
            for stmt in stmts:
                cur.execute(stmt)

    # Snapshot public schema state so we leave the DB exactly as we found it.
    ignore_args: list[str] = []
    saved_revs: list[str] | None = None
    with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public' "
            "AND tablename <> 'alembic_version'"
        )
        for (tbl_name,) in cur.fetchall():
            ignore_args.extend(["--ignore-table", f"public.{tbl_name}"])
        cur.execute("SELECT to_regclass('public.alembic_version')")
        if cur.fetchone()[0] is not None:
            cur.execute("SELECT version_num FROM public.alembic_version")
            saved_revs = [str(r[0]) for r in cur.fetchall()]

    def _run_cli() -> tuple[int, str]:
        capsys.readouterr()
        rc = _run_delivery_cli(
            monkeypatch,
            [
                "start-schema",
                "--database-url",
                dsn,
                "--alembic-config",
                alembic_ini,
                "--metadata",
                "live_pr5_meta:METADATA",
                "--json",
                *ignore_args,
            ],
        )
        cap = capsys.readouterr()
        return rc, cap.err + cap.out

    try:
        _exec(
            [
                "CREATE TABLE IF NOT EXISTS public.alembic_version "
                "(version_num varchar(32) NOT NULL PRIMARY KEY)",
                "DELETE FROM public.alembic_version",
                "INSERT INTO public.alembic_version (version_num) VALUES ('0002_future')",
                f'DROP SCHEMA IF EXISTS "{schema}" CASCADE',
                f'CREATE SCHEMA "{schema}"',
                f'CREATE SEQUENCE "{schema}"."items_id_seq"',
                f'''CREATE TABLE "{schema}"."items" (
                    id integer NOT NULL PRIMARY KEY,
                    mail text NOT NULL,
                    b text,
                    num10 numeric(10, 0),
                    dec20 numeric(20, 0),
                    flt10 real,
                    mat integer[],
                    fv text NOT NULL,
                    a text,
                    p text,
                    CONSTRAINT ck_mail_like CHECK (mail LIKE '%@%'),
                    CONSTRAINT ck_p_in CHECK (p IN ('open', 'closed')),
                    CONSTRAINT ck_num10_between CHECK (num10 BETWEEN 0 AND 100),
                    CONSTRAINT ck_mail_len CHECK (char_length(mail) <= 120)
                )''',
                f'CREATE UNIQUE INDEX uq_b_norm ON "{schema}"."items" (lower(trim(b)))',
                f'CREATE UNIQUE INDEX ix_u_part ON "{schema}"."items" (a) WHERE a IS NOT NULL',
                f'CREATE INDEX ix_plain_p ON "{schema}"."items" (p)',
                f'''CREATE TABLE "{schema}"."events" (
                    id integer NOT NULL,
                    created_at timestamptz NOT NULL,
                    PRIMARY KEY (id, created_at)
                ) PARTITION BY RANGE (created_at)''',
                f'''CREATE TABLE "{schema}"."events_2026"
                    PARTITION OF "{schema}"."events"
                    FOR VALUES FROM ('2026-01-01T00:00:00Z') TO ('2027-01-01T00:00:00Z')''',
            ]
        )

        # Baseline: all 6 reviewer cases + partitioned table pass.
        rc, out = _run_cli()
        assert rc == 0, out

        # Additive nullable-without-default column + UNIQUE + compatible CHECK passes.
        _exec(
            [
                f'ALTER TABLE "{schema}"."items" ADD COLUMN extra_ok text',
                f'CREATE UNIQUE INDEX uq_extra_ok ON "{schema}"."items" (extra_ok)',
                f'ALTER TABLE "{schema}"."items" ADD CONSTRAINT ck_extra_ok '
                "CHECK (extra_ok IS NULL OR length(extra_ok) > 0)",
            ]
        )
        rc, out = _run_cli()
        assert rc == 0, out

        # Counter-example: CHECK (extra_ok IS NOT NULL) blocks.
        _exec(
            [
                f'ALTER TABLE "{schema}"."items" ADD CONSTRAINT ck_extra_nn '
                "CHECK (extra_ok IS NOT NULL)"
            ]
        )
        rc, out = _run_cli()
        assert rc == 1 and "ck_extra_nn" in out
        _exec([f'ALTER TABLE "{schema}"."items" DROP CONSTRAINT ck_extra_nn'])

        # Counter-example: nullable DEFAULT 'x' UNIQUE blocks.
        _exec([f'''ALTER TABLE "{schema}"."items" ADD COLUMN extra_def text DEFAULT 'x' UNIQUE'''])
        rc, out = _run_cli()
        assert rc == 1 and "extra_def" in out
        _exec([f'ALTER TABLE "{schema}"."items" DROP COLUMN extra_def'])

        # Counter-example: nullable UNIQUE NULLS NOT DISTINCT blocks.
        _exec(
            [
                f'CREATE UNIQUE INDEX uq_extra_nnd ON "{schema}"."items" (extra_ok) '
                "NULLS NOT DISTINCT"
            ]
        )
        rc, out = _run_cli()
        assert rc == 1 and "uq_extra_nnd" in out
        _exec([f'DROP INDEX "{schema}"."uq_extra_nnd"'])

        # Counter-example: nullable FK (NO ACTION) from extra table blocks.
        _exec(
            [
                f'''CREATE TABLE "{schema}"."refs" (
                    id integer PRIMARY KEY,
                    item_id integer REFERENCES "{schema}"."items"(id)
                )'''
            ]
        )
        rc, out = _run_cli()
        assert rc == 1 and "refs" in out
        _exec([f'DROP TABLE "{schema}"."refs"'])

        # Counter-example: same-name unique index dropped WHERE blocks.
        _exec(
            [
                f'DROP INDEX "{schema}"."ix_u_part"',
                f'CREATE UNIQUE INDEX ix_u_part ON "{schema}"."items" (a)',
            ]
        )
        rc, out = _run_cli()
        assert rc == 1 and "ix_u_part" in out
        _exec(
            [
                f'DROP INDEX "{schema}"."ix_u_part"',
                f'CREATE UNIQUE INDEX ix_u_part ON "{schema}"."items" (a) WHERE a IS NOT NULL',
            ]
        )

        # Counter-example: same-name plain -> unique index blocks.
        _exec(
            [
                f'DROP INDEX "{schema}"."ix_plain_p"',
                f'CREATE UNIQUE INDEX ix_plain_p ON "{schema}"."items" (p)',
            ]
        )
        rc, out = _run_cli()
        assert rc == 1 and "ix_plain_p" in out
        _exec(
            [
                f'DROP INDEX "{schema}"."ix_plain_p"',
                f'CREATE INDEX ix_plain_p ON "{schema}"."items" (p)',
            ]
        )

        # Counter-example: domain with DEFAULT 'x' + UNIQUE blocks (hidden from pg_attribute).
        _exec(
            [
                f'''CREATE DOMAIN "{schema}"."tag_t" AS text DEFAULT 'x' ''',
                f'ALTER TABLE "{schema}"."items" ADD COLUMN extra_dom "{schema}"."tag_t"',
                f'CREATE UNIQUE INDEX uq_extra_dom ON "{schema}"."items" (extra_dom)',
            ]
        )
        rc, out = _run_cli()
        assert rc == 1 and "uq_extra_dom" in out
        _exec(
            [
                f'ALTER TABLE "{schema}"."items" DROP COLUMN extra_dom',
                f'DROP DOMAIN "{schema}"."tag_t"',
            ]
        )

        # Counter-example: column-less CHECK is NOT probed/skipped by additive CHECK probe.
        _exec(
            [
                f'ALTER TABLE "{schema}"."items" ADD CONSTRAINT ck_colless '
                "CHECK (now() > '2000-01-01'::timestamptz)"
            ]
        )
        rc, out = _run_cli()
        assert rc == 1 and "ck_colless" in out
        _exec([f'ALTER TABLE "{schema}"."items" DROP CONSTRAINT ck_colless'])

        # Counter-example: standalone partition-local FK (conparentid = 0) blocks parent deletes.
        _exec(
            [
                f'''CREATE TABLE "{schema}"."ext_p" (
                    id integer NOT NULL,
                    item_id integer,
                    PRIMARY KEY (id)
                ) PARTITION BY RANGE (id)''',
                f'''CREATE TABLE "{schema}"."ext_p_0" PARTITION OF "{schema}"."ext_p"
                    FOR VALUES FROM (0) TO (100)''',
                f'ALTER TABLE "{schema}"."ext_p_0" ADD CONSTRAINT fk_ext_p0_item '
                f'FOREIGN KEY (item_id) REFERENCES "{schema}"."items"(id)',
            ]
        )
        rc, out = _run_cli()
        assert rc == 1 and "fk_ext_p0_item" in out
        _exec([f'DROP TABLE "{schema}"."ext_p"'])
    finally:
        cleanup = [f'DROP SCHEMA IF EXISTS "{schema}" CASCADE']
        if saved_revs is None:
            cleanup.append("DROP TABLE IF EXISTS public.alembic_version")
        else:
            cleanup.append("DELETE FROM public.alembic_version")
            for rev in saved_revs:
                cleanup.append(f"INSERT INTO public.alembic_version (version_num) VALUES ('{rev}')")
        _exec(cleanup)


def test_schema_gate_live_postgres_16_unique_index_shapes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#641: 30+ unique index shapes built from their own model pass start-schema on PG 16,
    while changed WHERE / expression / added unique indexes still block.
    """
    import os
    import uuid

    import sqlalchemy as sa

    dsn = os.environ.get("SCHEMA_GATE_TEST_DATABASE_URL") or os.environ.get("DATABASE_URL") or ""
    if not dsn:
        pytest.skip("SCHEMA_GATE_TEST_DATABASE_URL / DATABASE_URL not set")

    schema = f"sdk_641_{uuid.uuid4().hex[:12]}"
    alembic_ini = _write_real_alembic_project(tmp_path, ("0001_init",))
    sa_url = dsn.replace("postgresql://", "postgresql+psycopg://", 1)
    engine = sa.create_engine(sa_url)
    mod_file = tmp_path / "live_641_meta.py"
    monkeypatch.syspath_prepend(str(tmp_path))

    ignore_args: list[str] = []
    saved_revs: list[str] | None = None
    with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public' "
            "AND tablename <> 'alembic_version'"
        )
        for (tbl_name,) in cur.fetchall():
            ignore_args.extend(["--ignore-table", f"public.{tbl_name}"])
        cur.execute("SELECT to_regclass('public.alembic_version')")
        if cur.fetchone()[0] is not None:
            cur.execute("SELECT version_num FROM public.alembic_version")
            saved_revs = [str(r[0]) for r in cur.fetchall()]

    shapes: list[tuple[str, str]] = [
        ("desc", "sa.Index('ux_t', t.c.email.desc(), unique=True)"),
        ("asc", "sa.Index('ux_t', t.c.email.asc(), unique=True)"),
        ("desc_nulls_last", "sa.Index('ux_t', t.c.deleted_at.desc().nulls_last(), unique=True)"),
        ("asc_nulls_first", "sa.Index('ux_t', t.c.deleted_at.asc().nulls_first(), unique=True)"),
        ("cast_date", "sa.Index('ux_t', sa.cast(t.c.deleted_at, sa.Date), unique=True)"),
        ("cast_text", "sa.Index('ux_t', sa.cast(t.c.amount, sa.Text), unique=True)"),
        (
            "where_ne",
            "sa.Index('ux_t', t.c.email, unique=True, postgresql_where=(t.c.status != 'gone'))",
        ),
        (
            "where_in_text",
            "sa.Index('ux_t', t.c.email, unique=True, "
            "postgresql_where=t.c.status.in_(['active', 'pending']))",
        ),
        (
            "where_not_in_text",
            "sa.Index('ux_t', t.c.email, unique=True, "
            "postgresql_where=t.c.status.not_in(['deleted', 'banned']))",
        ),
        (
            "where_in_int",
            "sa.Index('ux_t', t.c.email, unique=True, postgresql_where=t.c.amount.in_([1, 2, 3]))",
        ),
        (
            "where_and",
            "sa.Index('ux_t', t.c.email, unique=True, "
            "postgresql_where=sa.and_(t.c.deleted_at.is_(None), t.c.status == 'active'))",
        ),
        (
            "where_or",
            "sa.Index('ux_t', t.c.email, unique=True, "
            "postgresql_where=sa.or_(t.c.status == 'active', t.c.amount > 10))",
        ),
        (
            "where_between",
            "sa.Index('ux_t', t.c.email, unique=True, postgresql_where=t.c.amount.between(1, 5))",
        ),
        (
            "where_like",
            "sa.Index('ux_t', t.c.email, unique=True, postgresql_where=t.c.status.like('a%'))",
        ),
        (
            "where_ilike",
            "sa.Index('ux_t', t.c.email, unique=True, "
            "postgresql_where=t.c.email.ilike('%@example.com'))",
        ),
        (
            "where_is_null",
            "sa.Index('ux_t', t.c.email, unique=True, postgresql_where=t.c.deleted_at.is_(None))",
        ),
        (
            "where_is_not_null",
            "sa.Index('ux_t', t.c.email, unique=True, "
            "postgresql_where=t.c.deleted_at.is_not(None))",
        ),
        (
            "where_bool_true",
            "sa.Index('ux_t', t.c.email, unique=True, postgresql_where=t.c.active.is_(True))",
        ),
        (
            "where_gt",
            "sa.Index('ux_t', t.c.email, unique=True, postgresql_where=(t.c.amount > 0))",
        ),
        (
            "concat_op",
            "sa.Index('ux_t', t.c.email + ':' + t.c.status, unique=True)",
        ),
        ("lower_trim", "sa.Index('ux_t', sa.func.lower(sa.func.trim(t.c.email)), unique=True)"),
        ("lower_col", "sa.Index('ux_t', sa.func.lower(t.c.email), unique=True)"),
        ("upper_col", "sa.Index('ux_t', sa.func.upper(t.c.status), unique=True)"),
        ("coalesce", "sa.Index('ux_t', sa.func.coalesce(t.c.note, ''), unique=True)"),
        ("arith_expr", "sa.Index('ux_t', (t.c.amount + 1), unique=True)"),
        (
            "composite_col_expr",
            "sa.Index('ux_t', t.c.status, sa.func.lower(t.c.email), unique=True)",
        ),
        ("single_uq_constraint", "sa.UniqueConstraint('email', name='uq_t_email')"),
        ("composite_uq_constraint", "sa.UniqueConstraint('email', 'status', name='uq_t_pair')"),
        ("single_idx", "sa.Index('ux_t', t.c.email, unique=True)"),
        ("composite_idx", "sa.Index('ux_t', t.c.email, t.c.status, unique=True)"),
        (
            "nnd_idx",
            "sa.Index('ux_t', t.c.email, unique=True, postgresql_nulls_not_distinct=True)",
        ),
        (
            "ops_pattern",
            "sa.Index('ux_t', t.c.email, unique=True, "
            "postgresql_ops={'email': 'varchar_pattern_ops'})",
        ),
        (
            "include_col",
            "sa.Index('ux_t', t.c.email, unique=True, postgresql_include=['status'])",
        ),
        (
            "text_expr_where",
            "sa.Index('ux_t', sa.text('(email || status)'), unique=True, "
            "postgresql_where=sa.text(\"status <> 'x'\"))",
        ),
    ]

    def _exec(stmts: Sequence[str]) -> None:
        with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
            for stmt in stmts:
                cur.execute(stmt)

    def _load_model(index_stmt: str) -> Any:
        import importlib

        mod_file.write_text(
            "\n".join(
                [
                    "import sqlalchemy as sa",
                    f"SCHEMA = {schema!r}",
                    "METADATA = sa.MetaData()",
                    "t = sa.Table(",
                    "    'users', METADATA,",
                    "    sa.Column('id', sa.Integer, primary_key=True),",
                    "    sa.Column('email', sa.String(200), nullable=False),",
                    "    sa.Column('status', sa.String(20), nullable=False),",
                    "    sa.Column('note', sa.Text, nullable=True),",
                    "    sa.Column('amount', sa.Integer, nullable=True),",
                    "    sa.Column('active', sa.Boolean, nullable=False),",
                    "    sa.Column('deleted_at', sa.DateTime, nullable=True),",
                    "    schema=SCHEMA,",
                    ")",
                    f"_item = {index_stmt}",
                    "if isinstance(_item, sa.Constraint): t.append_constraint(_item)",
                ]
            ),
            encoding="utf-8",
        )
        importlib.invalidate_caches()
        if "live_641_meta" in sys.modules:
            return importlib.reload(sys.modules["live_641_meta"])
        return importlib.import_module("live_641_meta")

    def _run_cli() -> tuple[int, str]:
        capsys.readouterr()
        rc = _run_delivery_cli(
            monkeypatch,
            [
                "start-schema",
                "--database-url",
                dsn,
                "--alembic-config",
                alembic_ini,
                "--metadata",
                "live_641_meta:METADATA",
                "--json",
                *ignore_args,
            ],
        )
        cap = capsys.readouterr()
        return rc, cap.err + cap.out

    try:
        _exec(
            [
                "CREATE TABLE IF NOT EXISTS public.alembic_version "
                "(version_num varchar(32) NOT NULL PRIMARY KEY)",
                "DELETE FROM public.alembic_version",
                "INSERT INTO public.alembic_version (version_num) VALUES ('0002_future')",
            ]
        )
        for name, stmt in shapes:
            _exec([f'DROP SCHEMA IF EXISTS "{schema}" CASCADE', f'CREATE SCHEMA "{schema}"'])
            mod = _load_model(stmt)
            mod.METADATA.create_all(engine)
            rc, out = _run_cli()
            assert rc == 0, f"shape {name} failed: {out}"

        # Counter-examples: changed WHERE predicate must still block.
        _exec([f'DROP SCHEMA IF EXISTS "{schema}" CASCADE', f'CREATE SCHEMA "{schema}"'])
        mod = _load_model(
            "sa.Index('ux_t', t.c.email, unique=True, "
            "postgresql_where=sa.and_(t.c.deleted_at.is_(None), t.c.status == 'active'))"
        )
        mod.METADATA.create_all(engine)
        for alt_ddl in (
            f'CREATE UNIQUE INDEX ux_t ON "{schema}"."users" (email) WHERE deleted_at IS NULL',
            f'CREATE UNIQUE INDEX ux_t ON "{schema}"."users" (email) '
            "WHERE deleted_at IS NULL AND status = 'other'",
        ):
            _exec([f'DROP INDEX "{schema}"."ux_t"', alt_ddl])
            rc, out = _run_cli()
            assert rc == 1 and "ux_t" in out, f"expected block for {alt_ddl}: {out}"

        # Counter-example: changed expression on same-name index must still block.
        _exec([f'DROP SCHEMA IF EXISTS "{schema}" CASCADE', f'CREATE SCHEMA "{schema}"'])
        mod = _load_model("sa.Index('ux_t', t.c.email + ':' + t.c.status, unique=True)")
        mod.METADATA.create_all(engine)
        _exec(
            [
                f'DROP INDEX "{schema}"."ux_t"',
                f'''CREATE UNIQUE INDEX ux_t ON "{schema}"."users" ((email || '/' || status))''',
            ]
        )
        rc, out = _run_cli()
        assert rc == 1 and "ux_t" in out, f"expected block for changed expr: {out}"

        # Counter-example: newly added unique index on existing column must still block.
        _exec([f'DROP SCHEMA IF EXISTS "{schema}" CASCADE', f'CREATE SCHEMA "{schema}"'])
        mod = _load_model("sa.Index('ux_t', t.c.email, unique=True)")
        mod.METADATA.create_all(engine)
        _exec([f'CREATE UNIQUE INDEX ux_added ON "{schema}"."users" (status)'])
        rc, out = _run_cli()
        assert rc == 1 and "ux_added" in out, f"expected block for added unique index: {out}"
    finally:
        engine.dispose()
        cleanup = [f'DROP SCHEMA IF EXISTS "{schema}" CASCADE']
        if saved_revs is None:
            cleanup.append("DROP TABLE IF EXISTS public.alembic_version")
        else:
            cleanup.append("DELETE FROM public.alembic_version")
            for rev in saved_revs:
                cleanup.append(f"INSERT INTO public.alembic_version (version_num) VALUES ('{rev}')")
        _exec(cleanup)


def test_schema_gate_live_postgres_16_enum_default_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#645: unqualified sa.Enum on a non-public table resolves to default_schema ('public'),
    inherit_schema=True resolves to the table's schema, and missing/mismatched enums block.
    """
    import importlib
    import os
    import uuid

    dsn = os.environ.get("SCHEMA_GATE_TEST_DATABASE_URL") or os.environ.get("DATABASE_URL") or ""
    if not dsn:
        pytest.skip("SCHEMA_GATE_TEST_DATABASE_URL / DATABASE_URL not set")

    tag = uuid.uuid4().hex[:10]
    app_schema = f"app_{tag}"
    enum_name = f"kind_{tag}"
    pub_table = f"t_{tag}"
    alembic_ini = _write_real_alembic_project(tmp_path, ("0001_init",))
    mod_file = tmp_path / "live_645_meta.py"
    monkeypatch.syspath_prepend(str(tmp_path))

    ignore_args: list[str] = []
    saved_revs: list[str] | None = None
    with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public' "
            "AND tablename <> 'alembic_version'"
        )
        for (tbl_name,) in cur.fetchall():
            if tbl_name != pub_table:
                ignore_args.extend(["--ignore-table", f"public.{tbl_name}"])
        cur.execute("SELECT to_regclass('public.alembic_version')")
        if cur.fetchone()[0] is not None:
            cur.execute("SELECT version_num FROM public.alembic_version")
            saved_revs = [str(r[0]) for r in cur.fetchall()]

    def _exec(stmts: Sequence[str]) -> None:
        with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
            for stmt in stmts:
                cur.execute(stmt)

    def _write_model(
        *, table_schema: str | None, labels: Sequence[str], inherit_schema: bool = False
    ) -> None:
        tbl_name = pub_table if table_schema is None else "t"
        members = "\n".join(f"    {lbl.upper()} = {lbl!r}" for lbl in labels)
        schema_arg = f", schema={table_schema!r}" if table_schema is not None else ""
        inherit_arg = ", inherit_schema=True" if inherit_schema else ""
        mod_file.write_text(
            "\n".join(
                [
                    "import enum",
                    "import sqlalchemy as sa",
                    "class K(enum.Enum):",
                    members,
                    "METADATA = sa.MetaData()",
                    "sa.Table(",
                    f"    {tbl_name!r}, METADATA,",
                    "    sa.Column('id', sa.Integer, primary_key=True),",
                    f"    sa.Column('kind', sa.Enum(K, name={enum_name!r}{inherit_arg}, "
                    "values_callable=lambda e: [m.value for m in e])),",
                    f"    comment='645'{schema_arg},",
                    ")",
                ]
            ),
            encoding="utf-8",
        )
        importlib.invalidate_caches()
        if "live_645_meta" in sys.modules:
            importlib.reload(sys.modules["live_645_meta"])

    def _run(cmd: str) -> tuple[int, str]:
        capsys.readouterr()
        rc = _run_delivery_cli(
            monkeypatch,
            [
                cmd,
                "--database-url",
                dsn,
                "--alembic-config",
                alembic_ini,
                "--metadata",
                "live_645_meta:METADATA",
                "--json",
                *ignore_args,
            ],
        )
        cap = capsys.readouterr()
        return rc, cap.err + cap.out

    def _set_rev(rev: str) -> None:
        _exec(
            [
                "DELETE FROM public.alembic_version",
                f"INSERT INTO public.alembic_version (version_num) VALUES ('{rev}')",
            ]
        )

    def _reset_db(stmts: Sequence[str]) -> None:
        _exec(
            [
                f'DROP TABLE IF EXISTS public."{pub_table}"',
                f'DROP TYPE IF EXISTS public."{enum_name}" CASCADE',
                f'DROP SCHEMA IF EXISTS "{app_schema}" CASCADE',
                *stmts,
            ]
        )

    def _assert_both(expected_rc: int, must_contain: str = "") -> None:
        _set_rev("0001_init")
        rc, out = _run("check-schema")
        assert rc == expected_rc and must_contain in out, f"check-schema: rc={rc} out={out}"
        _set_rev("0002_future")
        rc, out = _run("start-schema")
        assert rc == expected_rc and must_contain in out, f"start-schema: rc={rc} out={out}"

    try:
        _exec(
            [
                "CREATE TABLE IF NOT EXISTS public.alembic_version "
                "(version_num varchar(32) NOT NULL PRIMARY KEY)"
            ]
        )

        # 1. Non-public table with unqualified Enum matches public.<enum>.
        _write_model(table_schema=app_schema, labels=("a",), inherit_schema=False)
        _reset_db(
            [
                f'CREATE SCHEMA "{app_schema}"',
                f'''CREATE TYPE public."{enum_name}" AS ENUM ('a')''',
                f'CREATE TABLE "{app_schema}"."t" (id serial PRIMARY KEY, '
                f'kind public."{enum_name}")',
            ]
        )
        _assert_both(0)

        # 2. Non-public table with inherit_schema=True matches <app>.<enum>.
        _write_model(table_schema=app_schema, labels=("a",), inherit_schema=True)
        _reset_db(
            [
                f'CREATE SCHEMA "{app_schema}"',
                f'''CREATE TYPE "{app_schema}"."{enum_name}" AS ENUM ('a')''',
                f'CREATE TABLE "{app_schema}"."t" (id serial PRIMARY KEY, '
                f'kind "{app_schema}"."{enum_name}")',
            ]
        )
        _assert_both(0)

        # 3. Missing enum type and label mismatches (missing & extra in DB) block for both schemas.
        for _label, table_schema, inherit_schema, enum_schema in (
            ("public", None, False, "public"),
            ("app_default_public_enum", app_schema, False, "public"),
            ("app_inherit", app_schema, True, app_schema),
        ):
            qual_enum = f'"{enum_schema}"."{enum_name}"'
            tbl_ddl = (
                f'CREATE TABLE public."{pub_table}" (id serial PRIMARY KEY)'
                if table_schema is None
                else f'CREATE TABLE "{app_schema}"."t" (id serial PRIMARY KEY)'
            )
            setup_schema = [f'CREATE SCHEMA "{app_schema}"'] if table_schema is not None else []
            # Missing enum type in DB.
            _write_model(table_schema=table_schema, labels=("a",), inherit_schema=inherit_schema)
            _reset_db([*setup_schema, tbl_ddl])
            _assert_both(1, enum_name)

            # Missing label in DB (code has 'a','b'; DB has 'a').
            _write_model(
                table_schema=table_schema, labels=("a", "b"), inherit_schema=inherit_schema
            )
            col_tbl_ddl = tbl_ddl[:-1] + f", kind {qual_enum})"
            _reset_db([*setup_schema, f"CREATE TYPE {qual_enum} AS ENUM ('a')", col_tbl_ddl])
            _assert_both(1, enum_name)

            # Extra label in DB (code has 'a'; DB has 'a','extra').
            _write_model(table_schema=table_schema, labels=("a",), inherit_schema=inherit_schema)
            _reset_db(
                [*setup_schema, f"CREATE TYPE {qual_enum} AS ENUM ('a', 'extra')", col_tbl_ddl]
            )
            _assert_both(1, enum_name)

            # Unqualified model enum must not match an enum in the non-public table schema.
            if table_schema is not None and not inherit_schema:
                wrong_enum = f'"{app_schema}"."{enum_name}"'
                wrong_col_ddl = tbl_ddl[:-1] + f", kind {wrong_enum})"
                _reset_db([*setup_schema, f"CREATE TYPE {wrong_enum} AS ENUM ('a')", wrong_col_ddl])
                _assert_both(1, enum_name)
    finally:
        cleanup = [
            f'DROP TABLE IF EXISTS public."{pub_table}"',
            f'DROP TYPE IF EXISTS public."{enum_name}" CASCADE',
            f'DROP SCHEMA IF EXISTS "{app_schema}" CASCADE',
        ]
        if saved_revs is None:
            cleanup.append("DROP TABLE IF EXISTS public.alembic_version")
        else:
            cleanup.append("DELETE FROM public.alembic_version")
            for rev in saved_revs:
                cleanup.append(f"INSERT INTO public.alembic_version (version_num) VALUES ('{rev}')")
        _exec(cleanup)


def test_schema_gate_live_postgres_16_jsonb_and_unrenderable_predicates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#646: JSONB/ARRAY unique index predicates compile via psycopg; unadaptable custom types
    never raise CompileError and fail closed as 'predicate not compared' (exit 1).
    """
    import importlib
    import os
    import uuid

    dsn = os.environ.get("SCHEMA_GATE_TEST_DATABASE_URL") or os.environ.get("DATABASE_URL") or ""
    if not dsn:
        pytest.skip("SCHEMA_GATE_TEST_DATABASE_URL / DATABASE_URL not set")

    tag = uuid.uuid4().hex[:10]
    app_schema = f"idx_{tag}"
    alembic_ini = _write_real_alembic_project(tmp_path, ("0001_init",))
    mod_file = tmp_path / "live_646_meta.py"
    monkeypatch.syspath_prepend(str(tmp_path))

    ignore_args: list[str] = []
    saved_revs: list[str] | None = None
    with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public' "
            "AND tablename <> 'alembic_version'"
        )
        for (tbl_name,) in cur.fetchall():
            ignore_args.extend(["--ignore-table", f"public.{tbl_name}"])
        cur.execute("SELECT to_regclass('public.alembic_version')")
        if cur.fetchone()[0] is not None:
            cur.execute("SELECT version_num FROM public.alembic_version")
            saved_revs = [str(r[0]) for r in cur.fetchall()]

    def _exec(stmts: Sequence[str]) -> None:
        with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
            for stmt in stmts:
                cur.execute(stmt)

    def _write_model(source: str) -> None:
        mod_file.write_text(source, encoding="utf-8")
        importlib.invalidate_caches()
        if "live_646_meta" in sys.modules:
            importlib.reload(sys.modules["live_646_meta"])

    def _run(cmd: str) -> tuple[int, str]:
        capsys.readouterr()
        rc = _run_delivery_cli(
            monkeypatch,
            [
                cmd,
                "--database-url",
                dsn,
                "--alembic-config",
                alembic_ini,
                "--metadata",
                "live_646_meta:METADATA",
                "--json",
                *ignore_args,
            ],
        )
        cap = capsys.readouterr()
        return rc, cap.err + cap.out

    def _set_rev(rev: str) -> None:
        _exec(
            [
                "DELETE FROM public.alembic_version",
                f"INSERT INTO public.alembic_version (version_num) VALUES ('{rev}')",
            ]
        )

    def _reset_schema(stmts: Sequence[str]) -> None:
        _exec(
            [
                f'DROP SCHEMA IF EXISTS "{app_schema}" CASCADE',
                f'CREATE SCHEMA "{app_schema}"',
                *stmts,
            ]
        )

    try:
        _exec(
            [
                "CREATE TABLE IF NOT EXISTS public.alembic_version "
                "(version_num varchar(32) NOT NULL PRIMARY KEY)"
            ]
        )

        # 1. Exact #646 repro: JSONB contains predicate matches and detects drift.
        _write_model(
            "\n".join(
                [
                    "import sqlalchemy as sa",
                    "from sqlalchemy.dialects import postgresql as pg",
                    "METADATA = sa.MetaData()",
                    "t = sa.Table(",
                    "    't', METADATA, sa.Column('email', sa.Text),",
                    f"    sa.Column('data', pg.JSONB), schema={app_schema!r},",
                    ")",
                    "sa.Index('ux_t', t.c.email, unique=True, "
                    "postgresql_where=t.c.data.contains({'a': 1}))",
                ]
            )
        )
        _reset_schema(
            [
                f'CREATE TABLE "{app_schema}"."t" (email text, data jsonb)',
                f'CREATE UNIQUE INDEX ux_t ON "{app_schema}"."t" (email) '
                """WHERE data @> '{"a": 1}'""",
            ]
        )
        _set_rev("0001_init")
        rc, out = _run("check-schema")
        assert rc == 0, f"check-schema JSONB match failed: rc={rc} out={out}"
        _set_rev("0002_future")
        rc, out = _run("start-schema")
        assert rc == 0, f"start-schema JSONB match failed: rc={rc} out={out}"

        _exec(
            [
                f'DROP INDEX "{app_schema}"."ux_t"',
                f'CREATE UNIQUE INDEX ux_t ON "{app_schema}"."t" (email) '
                """WHERE data @> '{"a": 2}'""",
            ]
        )
        _set_rev("0002_future")
        rc, out = _run("start-schema")
        assert rc == 1 and "ux_t" in out, f"start-schema JSONB drift failed: rc={rc} out={out}"

        # 2. ARRAY contains predicate with embedded single quote matches and detects drift.
        _write_model(
            "\n".join(
                [
                    "import sqlalchemy as sa",
                    "from sqlalchemy.dialects import postgresql as pg",
                    "METADATA = sa.MetaData()",
                    "t = sa.Table(",
                    "    't', METADATA, sa.Column('email', sa.Text),",
                    f"    sa.Column('tags', pg.ARRAY(sa.Text)), schema={app_schema!r},",
                    ")",
                    "sa.Index('ux_tags', t.c.email, unique=True, "
                    "postgresql_where=t.c.tags.contains(['x', \"y'z\"]))",
                ]
            )
        )
        _reset_schema(
            [
                f'CREATE TABLE "{app_schema}"."t" (email text, tags text[])',
                f'CREATE UNIQUE INDEX ux_tags ON "{app_schema}"."t" (email) '
                """WHERE tags @> ARRAY['x', 'y''z']""",
            ]
        )
        _set_rev("0001_init")
        rc, out = _run("check-schema")
        assert rc == 0, f"check-schema ARRAY match failed: rc={rc} out={out}"
        _set_rev("0002_future")
        rc, out = _run("start-schema")
        assert rc == 0, f"start-schema ARRAY match failed: rc={rc} out={out}"

        _exec(
            [
                f'DROP INDEX "{app_schema}"."ux_tags"',
                f'CREATE UNIQUE INDEX ux_tags ON "{app_schema}"."t" (email) '
                """WHERE tags @> ARRAY['x', 'other']""",
            ]
        )
        _set_rev("0002_future")
        rc, out = _run("start-schema")
        assert rc == 1 and "ux_tags" in out, f"start-schema ARRAY drift failed: rc={rc} out={out}"

        # 3. Unadaptable custom TypeDecorator never raises CompileError and fails closed (exit 1).
        _write_model(
            "\n".join(
                [
                    "import sqlalchemy as sa",
                    "from sqlalchemy.dialects import postgresql as pg",
                    "class UnadaptableJsonb(sa.TypeDecorator):",
                    "    impl = pg.JSONB",
                    "    cache_ok = True",
                    "    def process_bind_param(self, value, dialect):",
                    "        return object()",
                    "METADATA = sa.MetaData()",
                    "t = sa.Table(",
                    "    't', METADATA, sa.Column('email', sa.Text),",
                    f"    sa.Column('data', UnadaptableJsonb), schema={app_schema!r},",
                    ")",
                    "sa.Index('ux_custom', t.c.email, unique=True, "
                    "postgresql_where=t.c.data == {'a': 1})",
                ]
            )
        )
        _reset_schema(
            [
                f'CREATE TABLE "{app_schema}"."t" (email text, data jsonb)',
                f'CREATE UNIQUE INDEX ux_custom ON "{app_schema}"."t" (email) '
                """WHERE data = '{"a": 1}'::jsonb""",
            ]
        )
        _set_rev("0001_init")
        rc, out = _run("check-schema")
        assert rc == 1 and "ux_custom" in out and "predicate not compared" in out, (
            f"check-schema unrenderable failed: rc={rc} out={out}"
        )
        _set_rev("0002_future")
        rc, out = _run("start-schema")
        assert rc == 1 and "ux_custom" in out and "predicate not compared" in out, (
            f"start-schema unrenderable failed: rc={rc} out={out}"
        )
    finally:
        cleanup = [f'DROP SCHEMA IF EXISTS "{app_schema}" CASCADE']
        if saved_revs is None:
            cleanup.append("DROP TABLE IF EXISTS public.alembic_version")
        else:
            cleanup.append("DELETE FROM public.alembic_version")
            for rev in saved_revs:
                cleanup.append(f"INSERT INTO public.alembic_version (version_num) VALUES ('{rev}')")
        _exec(cleanup)


def test_check_tasks_cli_accepts_starter_canary_and_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo_root = Path(__file__).resolve().parents[1]

    for rel, expected in (
        ("starter/tasks.json", ["health_probe", "schema_check", "readonly_smoke"]),
        (
            "canary/todo/tasks.json",
            ["health_probe", "schema_check", "app_verify", "readonly_smoke"],
        ),
    ):
        rc = _run_delivery_cli(monkeypatch, ["check-tasks", str(repo_root / rel)])
        cap = capsys.readouterr()
        assert rc == 0, cap.err
        assert json.loads(cap.out) == {"ok": True, "tasks": expected}

    yaml_file = tmp_path / "tasks.yaml"
    yaml_file.write_text(
        "\n".join(
            [
                "- name: health_probe",
                '  command: "curl -sf http://127.0.0.1:8000/health"',
                "  writes: false",
                "  needs: []",
                "  timeout_seconds: 30",
                "- name: app_benchmark",
                "  command: [python, bench.py]",
                "  writes: true",
                "  needs: [health_probe]",
                "  timeout_seconds: 120.5",
            ]
        ),
        encoding="utf-8",
    )
    rc = _run_delivery_cli(monkeypatch, ["check-tasks", str(yaml_file)])
    cap = capsys.readouterr()
    assert rc == 0, cap.err
    assert json.loads(cap.out) == {"ok": True, "tasks": ["health_probe", "app_benchmark"]}


@pytest.mark.parametrize("ro_name", ["health_probe", "schema_check", "readonly_smoke"])
def test_check_tasks_cli_rejects_writes_on_readonly_tasks(
    ro_name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / f"{ro_name}.json"
    path.write_text(
        json.dumps(
            {
                "tasks": [
                    {
                        "name": ro_name,
                        "command": ["python", "-V"],
                        "writes": True,
                        "needs": [],
                        "timeout_seconds": 30,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    rc = _run_delivery_cli(monkeypatch, ["check-tasks", str(path)])
    err = capsys.readouterr().err
    assert rc == 1
    assert ro_name in err and "writes must be false" in err


@pytest.mark.parametrize(
    ("filename", "content", "expected"),
    [
        (
            "dup.json",
            '{"tasks": [{"name": "health_probe", "name": "health_probe", '
            '"command": "ok", "writes": false, "needs": [], "timeout_seconds": 10}]}',
            "duplicate key",
        ),
        (
            "dup.yaml",
            "tasks:\n  - name: health_probe\n    command: ok\n    writes: false\n"
            "    needs: []\n    timeout_seconds: 10\n    timeout_seconds: 20\n",
            "duplicate key",
        ),
        (
            "unknown.json",
            json.dumps(
                {
                    "tasks": [
                        {
                            "name": "deploy_prod",
                            "command": "echo nope",
                            "writes": False,
                            "needs": [],
                            "timeout_seconds": 10,
                        }
                    ]
                }
            ),
            "deploy_prod",
        ),
        (
            "missing_timeout.json",
            json.dumps(
                {
                    "tasks": [
                        {
                            "name": "app_verify",
                            "command": "echo hi",
                            "writes": True,
                            "needs": [],
                        }
                    ]
                }
            ),
            "app_verify",
        ),
        (
            "zero_timeout.json",
            json.dumps(
                {
                    "tasks": [
                        {
                            "name": "app_verify",
                            "command": "echo hi",
                            "writes": True,
                            "needs": [],
                            "timeout_seconds": 0,
                        }
                    ]
                }
            ),
            "app_verify",
        ),
        (
            "negative_timeout.json",
            json.dumps(
                {
                    "tasks": [
                        {
                            "name": "app_benchmark",
                            "command": "echo hi",
                            "writes": False,
                            "needs": [],
                            "timeout_seconds": -5,
                        }
                    ]
                }
            ),
            "app_benchmark",
        ),
        (
            "bool_timeout.json",
            json.dumps(
                {
                    "tasks": [
                        {
                            "name": "app_verify",
                            "command": "echo hi",
                            "writes": True,
                            "needs": [],
                            "timeout_seconds": True,
                        }
                    ]
                }
            ),
            "app_verify",
        ),
        (
            "unknown_field.json",
            json.dumps(
                {
                    "tasks": [
                        {
                            "name": "app_verify",
                            "command": "echo hi",
                            "writes": True,
                            "needs": [],
                            "timeout_seconds": 10,
                            "extra_flag": 1,
                        }
                    ]
                }
            ),
            "app_verify",
        ),
        (
            "extra_top.json",
            json.dumps({"tasks": [], "other": 1}),
            "other",
        ),
    ],
)
def test_check_tasks_cli_rejects_invalid_inputs(
    filename: str,
    content: str,
    expected: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / filename
    path.write_text(content, encoding="utf-8")
    rc = _run_delivery_cli(monkeypatch, ["check-tasks", str(path)])
    err = capsys.readouterr().err
    assert rc == 1
    assert expected in err

"""Black-box tests for `infra2_sdk.delivery` and `_schema_gate` CLI."""

from __future__ import annotations

import json
import subprocess
import sys
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib import error as urllib_error
from urllib import request as urllib_request

import psycopg
import pytest

from infra2_sdk import _schema_gate, delivery
from infra2_sdk.delivery import (
    CELL_POLICIES,
    CellPolicy,
    CheckRow,
    RuntimeHooksManifest,
    resolve_check_cells,
)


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
            ),
            CheckRow(
                id="db-write",
                argv=("echo", "write"),
                needs=("running_service",),
                writes=True,
                cells={"remove": {"staging.operation": {"reason": "temp"}}},
            ),
        ),
    )
    mfile = tmp_path / "runtime-hooks.manifest.json"
    mfile.write_text(manifest.to_json(), encoding="utf-8")
    loaded = RuntimeHooksManifest.from_file(mfile)
    assert loaded == manifest

    smoke_cells = manifest.checks[0].resolve_cells()
    assert smoke_cells == resolve_check_cells(manifest.checks[0])
    assert {"preview.operation", "staging.operation", "prod.operation"} <= set(smoke_cells)

    # writes=True forbids prod cells automatically.
    write_smoke = CheckRow(id="smoke", argv=("echo", "w"), needs=("running_service",), writes=True)
    assert not any(c.startswith("prod.") for c in resolve_check_cells(write_smoke))

    # accepts_scale governs scale="full" (scheduled_audit).
    no_scale = CheckRow(id="audit-a", argv=("echo", "a"), needs=("real_provider",))
    with_scale = CheckRow(
        id="audit-b", argv=("echo", "b"), needs=("real_provider",), accepts_scale=True
    )
    assert "scheduled_audit" not in resolve_check_cells(no_scale)
    assert "scheduled_audit" in resolve_check_cells(with_scale)

    past = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    future = (datetime.now(UTC) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    timed_check = CheckRow(
        id="smoke",
        argv=("echo", "ok"),
        needs=("running_service",),
        cells={"remove": {"staging.operation": {"reason": "soak", "expires_at": future}}},
    )
    assert "staging.operation" not in resolve_check_cells(timed_check)
    expired_check = CheckRow(
        id="smoke",
        argv=("echo", "ok"),
        needs=("running_service",),
        cells={"remove": {"staging.operation": {"reason": "done", "expires_at": past}}},
    )
    assert "staging.operation" in resolve_check_cells(expired_check)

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


def test_check_hooks_cli_and_deleted_subcommands(tmp_path: Path) -> None:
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
            checks=(CheckRow(id="smoke", argv=("true",), needs=("running_service",)),),
        ).to_json(),
        encoding="utf-8",
    )
    chk = subprocess.run(
        [sys.executable, "-m", "infra2_sdk.delivery", "check-hooks", str(mfile)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert chk.returncode == 0 and "staging.operation" in json.loads(chk.stdout)["checks"]["smoke"]
    assert delivery._main(["check-hooks", str(tmp_path / "missing.json")]) == 1

    # Deleted run-cell subcommand & --follow-redirects flag fail argparse cleanly with exit 2.
    bad_sub = subprocess.run(
        [sys.executable, "-m", "infra2_sdk.delivery", "run-cell"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_sub.returncode == 2


def test_poll_until_healthy_retry_ok_false_user_agent_and_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    attempts = {"n": 0}

    class _Resp(AbstractContextManager["_Resp"]):
        def __init__(self, body: bytes) -> None:
            self._body = body

        status = 200

        def __exit__(self, *args: object) -> bool:
            return False

        def read(self, _limit: int = -1) -> bytes:
            return self._body

    class _FakeOpener:
        def open(self, req: Any, timeout: float) -> _Resp:
            attempts["n"] += 1
            calls.append(req.get_header("User-agent"))
            if attempts["n"] == 1:
                raise urllib_error.HTTPError(req.full_url, 503, "Service Unavailable", {}, None)
            if attempts["n"] == 2:
                return _Resp(json.dumps({"ok": False, "version": "abcdef1234"}).encode())
            return _Resp(json.dumps({"ok": True, "version": "abcdef1234"}).encode())

    monkeypatch.setattr(urllib_request, "build_opener", lambda *_handlers: _FakeOpener())

    assert (
        delivery._main(
            [
                "poll",
                "--url",
                "https://app.example.test/health",
                "--expected-version",
                "abcdef1",
                "--timeout-seconds",
                "2.0",
                "--interval-seconds",
                "0.01",
            ]
        )
        == 0
    )
    assert attempts["n"] == 3 and calls[0].startswith("infra2-sdk/")

    # HTTP 200 {"ok": false} is rejected as unhealthy when budget expires.
    unhealthy_200 = delivery._poll_until_healthy(
        "https://app.example.test/health",
        timeout_seconds=0.05,
        interval_seconds=0.02,
        http_get=lambda _u, _t: (200, b'{"ok": false}'),
        sleep=lambda _s: None,
    )
    assert unhealthy_200.ok is False and unhealthy_200.detail == "ok=false"

    fail_res = delivery._poll_until_healthy(
        "https://app.example.test/health",
        timeout_seconds=0.05,
        interval_seconds=0.02,
        http_get=lambda _u, _t: (_ for _ in ()).throw(
            RuntimeError("connect failed Bearer sk-poll-secret-777")
        ),
        sleep=lambda _s: None,
    )
    assert fail_res.ok is False and "sk-poll-secret-777" not in fail_res.detail


def test_schema_gate_scoping_alembic_and_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    @dataclass(frozen=True)
    class _BaseEnum:
        name: str
        enums: tuple[str, ...]
        native_enum: bool = True

    @dataclass(frozen=True)
    class _ArrayType:
        item_type: _BaseEnum

    @dataclass(frozen=True)
    class _DecorType:
        impl_instance: _BaseEnum

    @dataclass(frozen=True)
    class _Col:
        name: str
        type: Any

    @dataclass(frozen=True)
    class _Table:
        name: str
        columns: tuple[_Col, ...]
        schema: str | None = None

    @dataclass(frozen=True)
    class _Meta:
        tables: dict[str, _Table]

    meta = _Meta(
        tables={
            "todos": _Table(
                name="todos",
                columns=(
                    _Col("caps", _ArrayType(_BaseEnum("cap_e", ("a", "b")))),
                    _Col("state", _DecorType(_BaseEnum("state_e", ("open", "done")))),
                    _Col("ignored", _BaseEnum("skip_e", ("x",), native_enum=False)),
                ),
            )
        }
    )
    assert [(e.name, e.labels) for e in _schema_gate._enums_from_metadata(meta)] == [
        ("cap_e", ("a", "b")),
        ("state_e", ("open", "done")),
    ]

    spec = _schema_gate.EnumSchemaSpec(schema_name="public", name="cap_e", labels=("a", "b", "c"))
    diff = _schema_gate.check_enums([spec], {("public", "cap_e"): ("a", "b")})
    assert diff[0].kind == "additive_labels"
    assert _schema_gate.classify_rollback(enum_discrepancies=diff) == _schema_gate.ROLLBACK_CLASS_A
    assert (
        _schema_gate.classify_rollback(
            dropped_columns=(
                _schema_gate.TableColumn(
                    schema_name="public",
                    table_name="todos",
                    column_name="legacy",
                    data_type="text",
                ),
            )
        )
        == _schema_gate.ROLLBACK_CLASS_C
    )

    # Delivery CLI routes check-schema cleanly when DATABASE_URL missing.
    empty_proc = subprocess.run(
        [sys.executable, "-m", "infra2_sdk.delivery", "check-schema", "--database-url", ""],
        capture_output=True,
        text=True,
        check=False,
    )
    assert empty_proc.returncode == _schema_gate.EXIT_NOT_EVALUATED

    # Fake psycopg verifies schema scoping (sibling schemas ignored) and CLI verdicts.
    canary_dir = Path(__file__).resolve().parents[1] / "canary" / "todo"
    assert canary_dir.is_dir()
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

    # Matching schema + matching canary_schema:METADATA -> exact EXIT_OK and JSON verdict.
    buf: list[str] = []
    monkeypatch.setattr("builtins.print", lambda *a, **_k: buf.append(" ".join(str(x) for x in a)))
    rc_ok = delivery._main(
        [
            "check-schema",
            "--database-url",
            "postgresql://u:p@127.0.0.1:5432/db",
            "--metadata",
            "canary_schema:METADATA",
            "--json",
        ]
    )
    assert rc_ok == _schema_gate.EXIT_OK
    parsed_json = json.loads(buf[-1])
    assert parsed_json["rollback_class"] == "A" and parsed_json["dropped_tables"] == []

    # Missing enum label in DB -> exact EXIT_BLOCKED.
    state["enum_labels"] = ["general"]
    rc_blocked = delivery._main(
        [
            "check-schema",
            "--database-url",
            "postgresql://u:p@127.0.0.1:5432/db",
            "--metadata",
            "canary_schema:METADATA",
        ]
    )
    assert rc_blocked == _schema_gate.EXIT_BLOCKED
    state["enum_labels"] = list(CANARY_CAPABILITY_LABELS)

    # Fake alembic module exercises _check_alembic_pending cleanly.
    fake_alembic_cfg = type("_CfgMod", (), {"Config": lambda p: type("_C", (), {})()})
    fake_script = type("_Scr", (), {"get_heads": lambda self: ["rev-2"]})
    fake_dir = type("_SD", (), {"from_config": staticmethod(lambda _c: fake_script())})
    fake_alembic_script = type("_ScrMod", (), {"ScriptDirectory": fake_dir})
    orig_import_module = _schema_gate.importlib.import_module
    monkeypatch.setattr(
        _schema_gate.importlib,
        "import_module",
        lambda name: (
            fake_alembic_cfg
            if name == "alembic.config"
            else (fake_alembic_script if name == "alembic.script" else orig_import_module(name))
        ),
    )
    alembic_ini = tmp_path / "alembic.ini"
    alembic_ini.write_text("[alembic]\n", encoding="utf-8")
    pending_rep = _schema_gate.check_schema(
        "postgresql://u:p@127.0.0.1:5432/db", alembic_config_path=str(alembic_ini)
    )
    assert pending_rep.migrations_pending is True

    # Driver connection error scrubs bare password.
    monkeypatch.setattr(
        psycopg,
        "connect",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("auth fail pg-cli-secret-99")),
    )
    with pytest.raises(_schema_gate.GateNotEvaluated) as ge:
        _schema_gate.check_schema("postgresql://u:pg-cli-secret-99@127.0.0.1:5432/db")
    assert "pg-cli-secret-99" not in str(ge.value)

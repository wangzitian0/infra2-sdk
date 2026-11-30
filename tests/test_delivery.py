"""Tests for infra2_sdk.delivery."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

from infra2_sdk import delivery


def test_stages_and_hooks_manifest_and_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert "staging.operation" in delivery.CELL_POLICIES
    assert isinstance(delivery.CELL_POLICIES["staging.operation"], delivery.CellPolicy)

    smoke_row = delivery.CheckRow(
        id="smoke", argv=("echo", "ok"), needs=("code", "running_service"), writes=False
    )
    assert delivery.resolve_check_cells(smoke_row) == (
        "preview.operation",
        "staging.operation",
        "prod.operation",
    )

    now = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)
    v3_dict = {
        "schema_version": 3,
        "service": "finance_report/app",
        "artifacts_dir": ".artifacts/custom",
        "checks": [
            {
                "id": "e2e-write",
                "argv": ["echo", "write"],
                "needs": ["code", "running_service"],
                "writes": True,
                "accepts_scale": False,
                "timeout_seconds": 90,
                "bootstrap": "scripts/boot.py",
                "optional_env": ["OPT_VAR"],
                "checkout_lineage": True,
                "cells": {
                    "remove": {"preview.post": {"reason": "skip preview write", "issue": "repo#1"}}
                },
            },
            {
                "id": "unit",
                "argv": ["pytest"],
                "needs": ["code", "recorded_llm"],
                "cells": {
                    "add": {
                        "preview.post": {
                            "reason": "expired addition",
                            "expires_at": "2026-11-25T00:00:00Z",
                        }
                    }
                },
            },
            {
                "id": "muted",
                "argv": ["echo", "muted"],
                "needs": ["code", "running_service"],
                "off": {"reason": "temp mute", "issue": "repo#2"},
            },
        ],
    }
    v3_manifest = delivery.RuntimeHooksManifest.model_validate(v3_dict)
    defs = sorted(delivery.RuntimeHooksManifest.model_json_schema().get("$defs", {}))
    assert "CellOverrides" in defs and "OverrideReason" in defs
    assert not any(name.startswith("_") for name in defs)

    rw_cells = delivery.resolve_check_cells(v3_manifest.checks[0], now=now)
    assert "preview.post" not in rw_cells
    assert "prod.post" not in rw_cells
    assert "staging.post" in rw_cells and "scheduled_audit" in rw_cells

    assert set(delivery.resolve_check_cells(v3_manifest.checks[1], now=now)) == {
        "local.pre",
        "local.post",
        "ci.pre",
        "ci.post",
    }

    bad_prod = delivery.CheckRow(
        id="unsafe",
        argv=("echo", "x"),
        needs=("code", "running_service"),
        writes=True,
        cells=delivery.CellOverrides(add={"prod.post": delivery.OverrideReason(reason="unsafe")}),
    )
    with pytest.raises(ValueError, match="cannot run in prod"):
        delivery.resolve_check_cells(bad_prod)

    manifest = delivery.RuntimeHooksManifest(
        schema_version=delivery._HOOKS_SCHEMA_VERSION,
        service="demo/svc",
        required_env=("APP_URL",),
        optional_env=("TARGET_URL",),
        checks=(smoke_row,),
    )
    m_path = tmp_path / "hooks.json"
    m_path.write_text(manifest.to_json(), encoding="utf-8")
    assert delivery._main(["check-hooks", str(m_path)]) == 0
    chk_out = json.loads(capsys.readouterr().out)
    assert chk_out["service"] == "demo/svc"
    assert "staging.operation" in chk_out["checks"]["smoke"]

    with pytest.raises(SystemExit) as cli_exit:
        delivery._main(["run-cell", str(m_path), "--cell", "staging.operation"])
    assert cli_exit.value.code == 2


def test_health_polling_and_cli() -> None:
    rolling_responses = [
        (200, b'{"ok":false,"version":"v4.14.4"}'),
        *[(200, b'{"version":"old-tag","git_sha":"0000000000000000000000000000000000000000"}')] * 6,
        (200, b'{"version":"v4.12.0","git_sha":"abcdef1234567890"}'),
    ]
    now = [0.0]

    res = delivery._poll_until_healthy(
        "https://todo.zitian.party/api/health",
        expected_version="abcdef1",
        timeout_seconds=30.0,
        interval_seconds=1.0,
        http_get=lambda _u, _t: rolling_responses.pop(0),
        monotonic=lambda: now[0],
        sleep=lambda s: now.__setitem__(0, now[0] + s),
    )
    assert res.ok is True and res.attempts == 8
    assert delivery._version_matches("v4.14.1", ["v4.14.10"]) is False
    assert delivery._version_matches("v4.14.10", ["v4.14.1"]) is False
    assert delivery._version_matches("03ca473", ["03ca473abcdef0123456"]) is True

    smoke_writes = delivery.CheckRow(
        id="smoke", argv=("echo", "ok"), needs=("code", "running_service"), writes=True
    )
    assert "prod.operation" not in delivery.resolve_check_cells(smoke_writes)

    seen_timeouts: list[float] = []
    poll_now = [0.0]
    delivery._poll_until_healthy(
        "https://todo.zitian.party/api/health",
        timeout_seconds=1.5,
        request_timeout_seconds=5.0,
        http_get=lambda _u, t: (seen_timeouts.append(t), (200, b"{}"))[1],
        monotonic=lambda: poll_now[0],
        sleep=lambda s: poll_now.__setitem__(0, poll_now[0] + s),
    )
    assert seen_timeouts == [1.5]

    unhealthy_now = [0.0]
    unhealthy = delivery._poll_until_healthy(
        "https://todo.zitian.party/api/health",
        timeout_seconds=1.0,
        interval_seconds=1.0,
        http_get=lambda _u, _t: (200, b'{"ok":false}'),
        monotonic=lambda: unhealthy_now[0],
        sleep=lambda s: unhealthy_now.__setitem__(0, unhealthy_now[0] + s),
    )
    assert unhealthy.ok is False and unhealthy.detail == "ok=false"

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/redir":
                self.send_response(302)
                self.send_header("Location", "/ok")
                self.end_headers()
                return
            body = b"plain-ok" if self.path == "/text" else b'{"service_version":"v4.12.0"}'
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            return None

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    Thread(target=srv.serve_forever, daemon=True).start()
    try:
        assert (
            delivery._default_http_get(f"http://127.0.0.1:{srv.server_port}/redir", 2.0)[0] == 302
        )
        assert (
            delivery._main(
                [
                    "poll",
                    "--url",
                    f"http://127.0.0.1:{srv.server_port}/text",
                    "--timeout-seconds",
                    "2",
                ]
            )
            == 0
        )
        assert (
            delivery._main(
                [
                    "poll",
                    "--url",
                    f"http://127.0.0.1:{srv.server_port}/ok",
                    "--expected-version",
                    "v4.12.0",
                    "--timeout-seconds",
                    "2",
                ]
            )
            == 0
        )
    finally:
        srv.shutdown()
        srv.server_close()


def test_default_http_get_sends_sdk_user_agent() -> None:
    seen_headers: list[tuple[str, str]] = []

    class _WafHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            ua = self.headers.get("User-Agent", "")
            accept = self.headers.get("Accept", "")
            seen_headers.append((ua, accept))
            if not ua or ua.startswith("Python-urllib"):
                self.send_response(403)
                self.end_headers()
                self.wfile.write(b"cloudflare 403 blocked")
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"status":"healthy","version":"v4.13.0"}')

        def log_message(self, *args: object) -> None:
            return None

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _WafHandler)
    Thread(target=srv.serve_forever, daemon=True).start()
    try:
        status, body = delivery._default_http_get(
            f"http://127.0.0.1:{srv.server_port}/api/health",
            2.0,
        )
        assert status == 200
        assert b'"healthy"' in body
        assert len(seen_headers) == 1
        ua, accept = seen_headers[0]
        assert ua.startswith("infra2-sdk/"), f"unexpected User-Agent: {ua!r}"
        assert accept == "application/json"
    finally:
        srv.shutdown()
        srv.server_close()


def test_resolve_check_cells_respects_active_off_override() -> None:
    check_off = delivery.CheckRow(
        id="staging_gate",
        argv=("echo", "gate"),
        needs=("code", "running_service"),
        off=delivery.OverrideReason(reason="paused", issue="wangzitian0/infra2#1823"),
    )
    assert delivery.resolve_check_cells(check_off) == ()

    expired = delivery.CheckRow(
        id="staging_gate",
        argv=("echo", "gate"),
        needs=("code", "running_service"),
        off=delivery.OverrideReason(
            reason="paused",
            expires_at=datetime(2020, 1, 1, tzinfo=UTC),
        ),
    )
    assert "staging.post" in delivery.resolve_check_cells(
        expired, now=datetime(2026, 11, 26, tzinfo=UTC)
    )


def test_resolve_check_cells_override_expires_at() -> None:
    now = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)
    future = now + timedelta(hours=1)
    past = now - timedelta(seconds=1)

    add_remove_active = delivery.CheckRow(
        id="unit",
        argv=("pytest",),
        needs=("code",),
        cells=delivery.CellOverrides(
            add={"preview.post": delivery.OverrideReason(reason="temp preview", expires_at=future)},
            remove={"ci.pre": delivery.OverrideReason(reason="temp mute ci", expires_at=future)},
        ),
    )
    active_cells = delivery.resolve_check_cells(add_remove_active, now=now)
    assert "preview.post" in active_cells
    assert "ci.pre" not in active_cells

    off_active = delivery.CheckRow(
        id="unit",
        argv=("pytest",),
        needs=("code",),
        off=delivery.OverrideReason(reason="temp off", expires_at=future),
    )
    assert delivery.resolve_check_cells(off_active, now=now) == ()

    for expired_at in (past, now):
        add_remove_expired = delivery.CheckRow(
            id="unit",
            argv=("pytest",),
            needs=("code",),
            cells=delivery.CellOverrides(
                add={
                    "preview.post": delivery.OverrideReason(
                        reason="expired add", expires_at=expired_at
                    )
                },
                remove={
                    "ci.pre": delivery.OverrideReason(
                        reason="expired remove", expires_at=expired_at
                    )
                },
            ),
        )
        expired_cells = delivery.resolve_check_cells(
            add_remove_expired, now=now.replace(tzinfo=None)
        )
        assert "preview.post" not in expired_cells
        assert "ci.pre" in expired_cells

        off_expired = delivery.CheckRow(
            id="unit",
            argv=("pytest",),
            needs=("code",),
            off=delivery.OverrideReason(reason="expired off", expires_at=expired_at),
        )
        assert "ci.pre" in delivery.resolve_check_cells(off_expired, now=now)

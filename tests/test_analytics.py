"""Black-box tests for `infra2_sdk.analytics`: OpenPanel tracking, PII scrubbing, and delivery."""

from __future__ import annotations

import json
import logging
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from infra2_sdk.analytics import track_event
from infra2_sdk.config import EnvironmentManifest
from infra2_sdk.telemetry import Telemetry


def test_an_event_property_that_is_named_like_a_secret_is_not_sent() -> None:
    """The names that `redact` and the logs treat as secret keys are not sent to OpenPanel
    either: one rule for a secret name (`is_sensitive_log_key`), not a second list."""
    received: list[dict[str, Any]] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            received.append(json.loads(self.rfile.read(length).decode("utf-8")))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    secret_names = (
        "private_key",
        "client_secret",
        "auth",
        "dsn",
        "sentry_dsn",
        "webhook",
        "slack-webhook",
        "signature",
        "sig",
        "set-cookie",
        "refresh_token",
        "db_password",
        " auth ",  # the name is stripped before the check
        "webhook_url",
        "passphrase",
        "bearer",
        "jwt",
        "OTEL_EXPORTER_OTLP_HEADERS",  # a shared secret variable name
        "MY_REGISTERED_SECRET",  # a key that the App registered as secret
    )
    plain_names = ("plan", "step", "page", "retry_count", "author", "design", "signup", "code")
    declared = EnvironmentManifest.from_dict(
        {
            "source": "svc",
            "fields": [
                {
                    "field": "my_registered_secret",
                    "env": "MY_REGISTERED_SECRET",
                    "sensitive": True,
                    "empty_ok": True,
                }
            ],
        }
    )
    Telemetry.init("analytics-keys", manifest=declared, log_level=None)
    props = {name: "plain-value-12345" for name in (*secret_names, *plain_names)}
    try:
        assert track_event(
            "page_viewed",
            props,
            client_id="cid-1",
            api_url=f"http://127.0.0.1:{server.server_port}/api",
            background=False,
        )
    finally:
        server.shutdown()
    sent = received[0]["payload"]["properties"]
    leaked = [name for name in secret_names if name.strip() in sent]
    assert leaked == [], f"sent to OpenPanel: {leaked}"
    # What is not a secret name still goes out: the filter is not a blanket.
    assert set(plain_names) <= set(sent)


@pytest.mark.parametrize(
    ("environment", "github_actions", "name"),
    [
        (None, "", "local_dev"),  # unset: local in the logs, no property in the event
        (" ", "", "local_dev"),
        ("prod", "", "production"),
        ("Production ", "", "production"),
        ("staging", "", "staging"),
        ("dev", "", "local_dev"),
        ("preview", "", "preview"),
        ("PREVIEW", "", "preview"),
        ("Preview/Branch-X", "", "Preview/Branch-X"),
        ("canary", "", "canary"),
        ("preview/branch-feat-x", "", "preview/branch-feat-x"),
        ("tag_v1_2_3", "", "tag_v1_2_3"),
        ("commit-abcdef1", "false", "commit-abcdef1"),
        ("ci", "", "local_test"),
        ("ci", "false", "local_test"),
        ("ci", "true", "github_ci"),
        ("ci", " TRUE ", "github_ci"),
        ("ci", "Yes", "github_ci"),
        ("ci", "on", "local_test"),
        ("test", "1", "github_ci"),
        ("testing", "yes", "github_ci"),
        ("github_ci", "", "github_ci"),
        ("  UNKNOWN  ", "", "UNKNOWN"),
    ],
)
def test_the_logs_and_the_events_give_one_name_to_the_environment(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    environment: str | None,
    github_actions: str,
    name: str,
) -> None:
    """The same `ENVIRONMENT` and `GITHUB_ACTIONS` give the same string in the log line
    (`deployment.environment.name`) and in the event (`deployment_environment`). An unset
    `ENVIRONMENT` is `local_dev` in the log line and no property in the event."""
    received: list[dict[str, Any]] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            received.append(json.loads(self.rfile.read(length).decode("utf-8")))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    for key in ("OTEL_RESOURCE_ATTRIBUTES", "OPENPANEL_ENVIRONMENT"):
        monkeypatch.delenv(key, raising=False)
    if environment is None:
        monkeypatch.delenv("ENVIRONMENT", raising=False)
    else:
        monkeypatch.setenv("ENVIRONMENT", environment)
    monkeypatch.setenv("GITHUB_ACTIONS", github_actions)
    try:
        Telemetry.init("env-name", log_level=logging.INFO)
        capsys.readouterr()
        logging.getLogger("t").warning("which environment")
        line = json.loads(capsys.readouterr().out.splitlines()[-1])
        assert track_event(
            "page_viewed",
            client_id="cid-1",
            api_url=f"http://127.0.0.1:{server.server_port}/api",
            background=False,
        )
    finally:
        server.shutdown()
    assert line["deployment.environment.name"] == name
    properties = received[0]["payload"]["properties"]
    if environment is None or not environment.strip():
        assert "deployment_environment" not in properties
    else:
        assert properties["deployment_environment"] == name


def test_track_event_sends_sanitized_payload_and_queues_in_the_background(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "analytics-secret-991"
    received: list[tuple[str, dict[str, str], dict[str, Any]]] = []
    status_code = 200
    block_event = threading.Event()
    block_event.set()

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            block_event.wait(timeout=5.0)
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            received.append((self.path, hdrs, json.loads(raw)))
            self.send_response(status_code)
            self.end_headers()

        def log_message(self, *_args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}/api"
    try:
        # Missing client id or api url is a clean no-op.
        monkeypatch.delenv("OPENPANEL_CLIENT_ID", raising=False)
        monkeypatch.delenv("OPENPANEL_API_URL", raising=False)
        monkeypatch.delenv("OPENPANEL_ENVIRONMENT", raising=False)
        assert track_event("login_succeeded", {"role": "admin"}, background=False) is False
        assert received == []

        # Malformed/unsafe URLs and invalid timeouts are rejected without raising.
        for bad_url in (
            "ftp://openpanel.invalid",
            "http://[::1",
            "https://openpanel.zitian.party#frag",
            "https://user:secret@openpanel.zitian.party",
        ):
            assert (
                track_event(
                    "login_succeeded",
                    client_id="cid-1",
                    api_url=bad_url,
                    background=False,
                )
                is False
            )
        for bad_timeout in (0, -1.0):
            assert (
                track_event(
                    "login_succeeded",
                    client_id="cid-1",
                    api_url=base_url,
                    timeout_seconds=bad_timeout,
                    background=False,
                )
                is False
            )
        assert received == []

        # PII & registered secrets stripped/redacted before sending.
        monkeypatch.setenv("CUSTOM_TOKEN", secret)
        upstream = "https://api.partner.example/v2"
        monkeypatch.setenv("UPSTREAM_API_URL", upstream)
        declared = EnvironmentManifest.from_dict(
            {
                "source": "svc",
                "fields": [{"field": "upstream", "env": "UPSTREAM_API_URL", "empty_ok": True}],
            }
        )
        Telemetry.init("openpanel-test", manifest=declared, log_level=None)
        monkeypatch.setenv("OPENPANEL_CLIENT_ID", "cid-staging")
        monkeypatch.setenv("OPENPANEL_API_URL", base_url)
        monkeypatch.setenv("OPENPANEL_ENVIRONMENT", "staging")
        ok = track_event(
            "login_succeeded",
            {
                "principal_kind": "admin",
                "count": 2,
                "valid": True,
                "email": "user@example.com",
                "password": "pw",
                "passwd": "pw2",
                "token": "tok",
                "amount": 100.5,
                "account_number": "12345678",
                "contact": " alice@example.com ",
                "reference": "1234-5678-9012",
                "note": f"ok {secret}",
                # An event is data for people: it keeps the value of a config variable.
                "upstream": upstream,
                "bad_float": float("nan"),
                "nested": {"a": 1},
                "ignored": None,
            },
            background=False,
        )
        assert ok is True
        assert len(received) == 1
        path, hdrs, body = received[0]
        assert path == "/api/track"
        assert hdrs["openpanel-client-id"] == "cid-staging"
        assert body["type"] == "track"
        assert body["payload"]["name"] == "login_succeeded"
        assert "profileId" not in body["payload"]
        assert body["payload"]["properties"] == {
            "source": "backend",
            "deployment_environment": "staging",
            "principal_kind": "admin",
            "count": 2,
            "valid": True,
            "amount": 100.5,
            "account_number": "12345678",
            "reference": "1234-5678-9012",
            "note": "ok [REDACTED:CUSTOM_TOKEN]",
            "upstream": upstream,
        }

        # ENVIRONMENT fallback canonicalizes "prod" -> "production"; empty env omits field.
        monkeypatch.delenv("OPENPANEL_ENVIRONMENT", raising=False)
        monkeypatch.setenv("ENVIRONMENT", "prod")
        assert track_event("env_fallback", background=False) is True
        assert received[-1][2]["payload"]["properties"] == {
            "source": "backend",
            "deployment_environment": "production",
        }
        monkeypatch.delenv("ENVIRONMENT", raising=False)
        assert track_event("env_empty", background=False) is True
        assert received[-1][2]["payload"]["properties"] == {"source": "backend"}

        # The background queue: the call returns while the receiver still holds the event.
        block_event.clear()
        sent = len(received)
        assert (
            track_event(
                "entity_viewed",
                {"ticker": "MU"},
                profile_id="user-42",
                background=True,
            )
            is True
        )
        assert len(received) == sent
        block_event.set()
        deadline = time.monotonic() + 5.0
        while len(received) == sent and time.monotonic() < deadline:
            time.sleep(0.01)
        assert received[-1][2]["payload"]["profileId"] == "user-42"

        # An event that is still queued when the process exits is sent before it ends.
        code = (
            "from infra2_sdk.analytics import track_event\n"
            f"assert track_event('at_exit', client_id='cid-1', api_url={base_url!r})\n"
        )
        subprocess.run([sys.executable, "-c", code], check=True, timeout=30)
        assert received[-1][2]["payload"]["name"] == "at_exit"

        # Secret/email profile_id values are omitted; plain digit strings are allowed.
        for unsafe_pid in (
            "alice@example.com",
            secret,
            "sk_live_abcdefgh1234",
        ):
            assert track_event("safe_pid_test", {}, profile_id=unsafe_pid, background=False) is True
            assert "profileId" not in received[-1][2]["payload"]
        assert (
            track_event("digit_pid_test", {}, profile_id="1234-5678-9012", background=False) is True
        )
        assert received[-1][2]["payload"]["profileId"] == "1234-5678-9012"

        # Server 500 returns False synchronously without raising.
        status_code = 500
        assert track_event("failing_event", background=False) is False
    finally:
        block_event.set()
        server.shutdown()
        server.server_close()

    # Unreachable endpoint returns False without raising.
    assert (
        track_event(
            "unreachable_event",
            client_id="cid-1",
            api_url=base_url,
            timeout_seconds=0.5,
            background=False,
        )
        is False
    )


def test_sensitive_keys_drops_caller_keys_and_always_drops_secrets_and_emails() -> None:
    received: list[dict[str, Any]] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            received.append(json.loads(self.rfile.read(length).decode("utf-8")))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{server.server_port}/api"
    props = {
        "amount": 42.0,
        "total_amount": 99.0,
        "balance": 10.0,
        "account_number": "12345678",
        "acct": "999",
        "iban": "DE89370400440532013000",
        "card_number": "4111111111111111",
        "ssn": "123-45-6789",
        "phone": "555-0100",
        "foo.bar": "drop-me",
        "fooxbar": "keep-me",
        "password": "pw",
        "token": "tok",
        "email": "user@example.com",
        "contact": "alice@example.com",
    }
    try:
        # Without sensitive_keys, business/finance fields are sent; secrets/emails stay dropped.
        assert track_event(
            "checkout",
            props,
            client_id="cid-1",
            api_url=base_url,
            background=False,
        )
        default_sent = received[-1]["payload"]["properties"]
        for key in (
            "amount",
            "total_amount",
            "balance",
            "account_number",
            "acct",
            "iban",
            "card_number",
            "ssn",
            "phone",
            "foo.bar",
            "fooxbar",
        ):
            assert key in default_sent
        for secret_key in ("password", "token", "email", "contact"):
            assert secret_key not in default_sent

        # With sensitive_keys, matched keys are dropped (case-insensitive, regex-escaped);
        # secrets and emails are still dropped.
        assert track_event(
            "checkout",
            props,
            client_id="cid-1",
            api_url=base_url,
            sensitive_keys=("AMOUNT", "foo.bar"),
            background=False,
        )
        filtered_sent = received[-1]["payload"]["properties"]
        for dropped in (
            "amount",
            "total_amount",
            "foo.bar",
            "password",
            "token",
            "email",
            "contact",
        ):
            assert dropped not in filtered_sent
        assert filtered_sent["fooxbar"] == "keep-me"
        assert filtered_sent["balance"] == 10.0
    finally:
        server.shutdown()
        server.server_close()


def test_delivery_failure_logs_rate_limited_warning_without_event_data(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """First failed send and at most one per 300 s emits WARNING with status/error type only."""
    clock = [0.01]
    monkeypatch.setattr("time.monotonic", lambda: clock[0])

    class _RejectHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            self.send_response(401)
            self.end_headers()

        def log_message(self, *_args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _RejectHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}/api"
    forbidden = (
        "unique_evt_name",
        "pro_unique_marker",
        "a@b.com",
        "user_unique_id",
        "cid_unique_secret",
    )

    try:
        with caplog.at_level(logging.WARNING, logger="infra2_sdk.analytics"):
            assert (
                track_event(
                    "unique_evt_name",
                    {"plan": "pro_unique_marker", "email": "a@b.com"},
                    profile_id="user_unique_id",
                    client_id="cid_unique_secret",
                    api_url=base_url,
                    background=False,
                )
                is False
            )
            first_warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
            assert len(first_warnings) == 1
            msg = first_warnings[0].getMessage()
            assert "HTTP 401" in msg
            for marker in forbidden:
                assert marker not in msg

            # Three more failures within the interval emit no additional WARNINGs.
            for delta in (0.0, 10.0, 200.0):
                clock[0] = 0.01 + delta
                assert (
                    track_event(
                        "unique_evt_name",
                        {"plan": "pro_unique_marker", "email": "a@b.com"},
                        profile_id="user_unique_id",
                        client_id="cid_unique_secret",
                        api_url=base_url,
                        background=False,
                    )
                    is False
                )
            assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)

    # Advancing past the 300 s interval emits one WARNING for the connection failure.
    clock[0] = 301.01
    with caplog.at_level(logging.WARNING, logger="infra2_sdk.analytics"):
        assert (
            track_event(
                "unique_evt_name",
                {"plan": "pro_unique_marker", "email": "a@b.com"},
                profile_id="user_unique_id",
                client_id="cid_unique_secret",
                api_url=base_url,
                timeout_seconds=0.5,
                background=False,
            )
            is False
        )
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2
    conn_msg = warnings[-1].getMessage()
    assert "URLError" in conn_msg
    for marker in forbidden:
        assert marker not in conn_msg

    # Non-2xx response returned without raising HTTPError also warns after interval.
    class _NonOkResponse:
        status = 429

        def __enter__(self) -> _NonOkResponse:
            return self

        def __exit__(self, *_args: object) -> bool:
            return False

    clock[0] = 602.01
    monkeypatch.setattr("urllib.request.urlopen", lambda *_args, **_kwargs: _NonOkResponse())
    with caplog.at_level(logging.WARNING, logger="infra2_sdk.analytics"):
        assert (
            track_event(
                "unique_evt_name",
                {"plan": "pro_unique_marker", "email": "a@b.com"},
                profile_id="user_unique_id",
                client_id="cid_unique_secret",
                api_url=base_url,
                background=False,
            )
            is False
        )
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 3
    status_msg = warnings[-1].getMessage()
    assert "HTTP 429" in status_msg
    for marker in forbidden:
        assert marker not in status_msg


def test_track_event_sends_client_secret_header_only_when_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_headers: list[dict[str, str]] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            seen_headers.append({k.lower(): v for k, v in self.headers.items()})
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{server.server_port}/api"
    try:
        monkeypatch.setenv("OPENPANEL_CLIENT_ID", "cid-1")
        monkeypatch.setenv("OPENPANEL_API_URL", base_url)
        monkeypatch.delenv("OPENPANEL_CLIENT_SECRET", raising=False)
        assert track_event("without_secret", background=False) is True
        assert "openpanel-client-secret" not in seen_headers[-1]

        secret = "sec_test_header_value"
        monkeypatch.setenv("OPENPANEL_CLIENT_SECRET", secret)
        assert track_event("with_secret", background=False) is True
        assert seen_headers[-1]["openpanel-client-secret"] == secret

        # Background worker path also forwards client_secret.
        sent = len(seen_headers)
        assert track_event("with_secret_bg", background=True) is True
        deadline = time.monotonic() + 5.0
        while len(seen_headers) == sent and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(seen_headers) == sent + 1
        assert seen_headers[-1]["openpanel-client-secret"] == secret

        # Explicit empty string overrides env var and omits header.
        assert track_event("override_empty", client_secret="", background=False) is True
        assert "openpanel-client-secret" not in seen_headers[-1]
    finally:
        server.shutdown()

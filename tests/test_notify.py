"""Black-box tests for `infra2_sdk.notify` (Apprise-backed notifications and anti-injection)."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import apprise
import pytest

from infra2_sdk.notify import Notify

CLI = [sys.executable, "-m", "infra2_sdk.testkit"]


@contextmanager
def _mail_standin() -> Iterator[tuple[int, str]]:
    with subprocess.Popen(
        [*CLI, "serve", "mail", "--port", "0", "--http-port", "0"],
        stdout=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            line = process.stdout.readline()
            smtp_port = int(re.search(r"port (\d+)", line).group(1))
            http_port = int(re.search(r"http_port (\d+)", line).group(1))
            yield smtp_port, f"http://127.0.0.1:{http_port}"
        finally:
            process.kill()


def _get_json(url: str) -> Any:
    with urllib.request.urlopen(url, timeout=10) as response:
        return json.loads(response.read())


async def test_json_send_delivers_title_and_body() -> None:
    with _mail_standin() as (_smtp_port, http_url):
        host_port = http_url.removeprefix("http://")
        urls = f"# comment line\n\nwebhook=json://{host_port}/received\n"
        notifier = Notify.from_env({"NOTIFY_URLS": urls})
        assert notifier.tags == ("webhook",)
        assert notifier.probe().ok is True
        await notifier.send("webhook", "Deploy done", "Release v4.19.2 is healthy")
        seen = _get_json(f"{http_url}/received")
        assert len(seen["accepted"]) == 1
        body = seen["accepted"][0]["body"]
        assert body["title"] == "Deploy done"
        assert body["message"] == "Release v4.19.2 is healthy"


async def test_mailto_with_recipient_ignores_url_to_cc_bcc_and_path() -> None:
    with _mail_standin() as (smtp_port, http_url):
        url = (
            f"mailto://127.0.0.1:{smtp_port}/path-evil@example.com"
            "?from=sender@example.com"
            "&to=orig@example.com"
            "&cc=spy@example.com"
            "&bcc=evil@example.com"
        )
        notifier = Notify(f"mail={url}")
        await notifier.send(
            "mail", "Verify account", "Welcome aboard", recipient="alice@example.com"
        )

        seen = _get_json(f"{http_url}/received")
        assert len(seen["messages"]) == 1
        msg = seen["messages"][0]
        assert msg["to"] == ["alice@example.com"]
        assert msg["subject"] == "Verify account"
        assert "Welcome aboard" in msg["body"]
        assert "evil@example.com" not in msg["raw"]
        assert "spy@example.com" not in msg["raw"]
        assert "path-evil@example.com" not in msg["raw"]


@pytest.mark.parametrize(
    "bad_recipient",
    [
        "a&smtp=127.0.0.1&port=1&to=z@example.com",
        "a@example.com,b@example.com",
        "a@example.com%2Cb@example.com",
        "a@example.com;b@example.com",
        "a@example.com\r\nb@example.com",
        "Alice <alice@example.com>",
        "not-an-email",
        "a..b@example.com",
    ],
)
async def test_recipient_injection_and_multi_recipient_are_refused(bad_recipient: str) -> None:
    with _mail_standin() as (smtp_port, http_url):
        notifier = Notify(f"mail=mailto://127.0.0.1:{smtp_port}?from=sender@example.com")
        with pytest.raises(ValueError):
            await notifier.send("mail", "Blocked", "Must not send", recipient=bad_recipient)
        seen = _get_json(f"{http_url}/received")
        assert seen["messages"] == []


async def test_recipient_on_non_mail_channel_is_refused() -> None:
    with _mail_standin() as (_smtp_port, http_url):
        host_port = http_url.removeprefix("http://")
        notifier = Notify(f"webhook=json://{host_port}/received")
        with pytest.raises(ValueError, match="mail channel"):
            await notifier.send(
                "webhook", "Blocked", "Must not send", recipient="alice@example.com"
            )
        assert _get_json(f"{http_url}/received")["accepted"] == []


async def test_post_parse_guard_refuses_tampered_server_or_recipients(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_apprise = apprise.Apprise
    calls = {"count": 0, "notify": 0}

    class _TamperedApprise:
        def __init__(self) -> None:
            self._inner = real_apprise()
            calls["count"] += 1
            self._is_second = calls["count"] == 2

        def add(self, url: str) -> bool:
            ok = self._inner.add(url)
            if ok and self._is_second:
                plugin = list(self._inner)[0]
                plugin.smtp_host = "attacker.example.com"
            return ok

        def __len__(self) -> int:
            return len(self._inner)

        def __iter__(self):
            return iter(self._inner)

        def notify(self, **kwargs: Any) -> bool:
            calls["notify"] += 1
            return True

    monkeypatch.setattr(apprise, "Apprise", _TamperedApprise)
    notifier = Notify("mail=mailto://127.0.0.1:2525?from=sender@example.com")
    with pytest.raises(ValueError, match="SMTP server verification failed"):
        await notifier.send("mail", "Blocked", "Must not send", recipient="alice@example.com")
    assert calls["notify"] == 0


async def test_unknown_tag_and_redacted_failures_and_repr() -> None:
    secret_token = "SuperSecretFeishuToken987654"
    secret_pass = "VerySecretSmtpPass123456"
    notifier = Notify(
        f"mail=mailto://user:{secret_pass}@127.0.0.1:1?from=s@example.com&to=a@example.com\n"
        f"feishu=feishu://{secret_token}\n"
        "badjson=json://127.0.0.1:1/received?rto=0.2&cto=0.2&retry=0\n"
    )
    rendered = repr(notifier)
    assert secret_token not in rendered
    assert secret_pass not in rendered
    assert "badjson" in rendered

    with pytest.raises(ValueError, match="missing-tag") as exc_info:
        await notifier.send("missing-tag", "Hi", "Body")
    assert secret_token not in str(exc_info.value)
    assert secret_pass not in str(exc_info.value)

    with pytest.raises(RuntimeError, match="badjson") as fail_info:
        await notifier.send("badjson", "Hi", "Body")
    assert secret_token not in str(fail_info.value)
    assert secret_pass not in str(fail_info.value)
    assert "127.0.0.1:1" not in str(fail_info.value)


async def test_exception_from_apprise_is_redacted(monkeypatch: pytest.MonkeyPatch) -> None:
    secret_token = "UniqueSecretWebhookTokenABC123"
    real_apprise = apprise.Apprise

    class _ExplodingApprise:
        def __init__(self) -> None:
            self._inner = real_apprise()

        def add(self, url: str) -> bool:
            return self._inner.add(url)

        def __len__(self) -> int:
            return len(self._inner)

        def __iter__(self):
            return iter(self._inner)

        def notify(self, **kwargs: Any) -> bool:
            raise OSError(f"failed talking to feishu://{secret_token}")

    monkeypatch.setattr(apprise, "Apprise", _ExplodingApprise)
    notifier = Notify(f"ops=feishu://{secret_token}")
    with pytest.raises(RuntimeError, match="ops") as exc_info:
        await notifier.send("ops", "Alert", "Body")
    assert secret_token not in str(exc_info.value)


def test_apprise_accepts_mailto_feishu_and_discord_urls() -> None:
    samples = (
        "mailto://user:pass@smtp.example.com:587?from=sender@example.com&to=alice@example.com",
        "feishu://exampletoken123456",
        "discord://123456789012345678/abcdefghijklmnopqrstuvwxyz",
    )
    for url in samples:
        instance = apprise.Apprise()
        assert instance.add(url) is True, url


def test_empty_notify_probe_and_malformed_channels_text() -> None:
    empty = Notify("")
    assert empty.tags == ()
    probe = empty.probe()
    assert probe.ok is False
    assert "NOTIFY_URLS" in probe.detail

    with pytest.raises(ValueError, match="line 1"):
        Notify("missing-equals-secret-token")
    with pytest.raises(ValueError, match="line 1") as exc_info:
        Notify("bad tag=feishu://secret123456")
    assert "secret123456" not in str(exc_info.value)


async def test_recipient_override_preserves_plus_and_strips_header_bcc_injection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_apprise = apprise.Apprise
    built: list[Any] = []
    loop_thread = threading.get_ident()

    class _CapturingApprise:
        def __init__(self) -> None:
            self._inner = real_apprise()

        def add(self, url: str) -> bool:
            return self._inner.add(url)

        def __len__(self) -> int:
            return len(self._inner)

        def __iter__(self) -> Any:
            return iter(self._inner)

        def notify(self, **_kwargs: Any) -> bool:
            assert threading.get_ident() != loop_thread, "the send blocks the event loop"
            built.extend(list(self._inner))
            return True

    monkeypatch.setattr(apprise, "Apprise", _CapturingApprise)
    url = (
        "mailto://smtp.example.com:587"
        "?from=s+1@example.com&%2BBcc=evil@example.com&%2BCc=spy@example.com"
    )
    await Notify(f"mail={url}").send("mail", "Sub", "Body", recipient="alice@example.com")
    assert len(built) == 1
    plugin = built[0]
    assert plugin.from_addr == (False, "s+1@example.com")
    assert list(plugin.targets) == [(False, "alice@example.com")]
    assert not plugin.cc and not plugin.bcc
    assert "Bcc" not in dict(getattr(plugin, "headers", None) or {})
    assert "Cc" not in dict(getattr(plugin, "headers", None) or {})


async def test_json_channel_redacts_hostname_in_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    class _BoomApprise:
        def add(self, _url: str) -> bool:
            return True

        def __len__(self) -> int:
            return 1

        def notify(self, **_kwargs: Any) -> bool:
            raise OSError("connection refused: secret-hook.internal:8443")

    monkeypatch.setattr(apprise, "Apprise", _BoomApprise)
    notifier = Notify("hook=json://secret-hook.internal:8443/received")
    with pytest.raises(RuntimeError, match="hook") as exc_info:
        await notifier.send("hook", "Alert", "Body")
    assert "secret-hook.internal" not in str(exc_info.value)


def test_client_returns_apprise_instance_and_rejects_invalid_url() -> None:
    notifier = Notify("webhook=json://127.0.0.1:28025/received\nops=feishu://exampletoken123456\n")
    client = notifier.client()
    assert isinstance(client, apprise.Apprise)
    assert len(client) == 2

    bad = Notify("broken=not-a-valid-scheme://example")
    with pytest.raises(ValueError, match="invalid channel URL for tag 'broken'"):
        bad.client()
    probe = bad.probe()
    assert probe.ok is False
    assert "invalid channel URL for tag 'broken'" in probe.detail

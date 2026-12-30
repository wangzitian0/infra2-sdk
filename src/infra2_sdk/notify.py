"""Channel-based notifications backed by Apprise (extra ``notify``).

Channels are declared in ``NOTIFY_URLS`` as newline-separated ``<tag>=<url>`` entries
(blank lines and ``#`` comments are ignored). ``apprise`` is imported lazily via
``require_optional("apprise", extra="notify")``.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
import time
from collections.abc import Mapping, Sequence
from types import MappingProxyType, ModuleType
from typing import Any
from urllib.parse import quote, unquote, urlencode, urlsplit, urlunsplit

from infra2_sdk._core import (
    ProbeResult,
    RuntimeEnvKey,
    redact_value,
    require_optional,
)

__all__ = ("Notify",)

_TAG_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_PLAIN_EMAIL_RE = re.compile(r"\A[A-Za-z0-9._+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+\Z")
_RECIPIENT_QUERY_KEYS = frozenset({"to", "cc", "bcc"})


def _split_query_preserve_plus(query: str) -> list[tuple[str, str]]:
    """Split a URL query string without converting literal ``+`` to spaces (matching Apprise)."""
    if not query:
        return []
    pairs: list[tuple[str, str]] = []
    for segment in query.split("&"):
        if not segment:
            continue
        raw_key, _, raw_value = segment.partition("=")
        pairs.append((unquote(raw_key), unquote(raw_value)))
    return pairs


def _parse_channels(channels_text: str) -> Mapping[str, tuple[str, ...]]:
    """Parse ``<tag>=<url>`` lines without echoing any URL or credential in errors."""
    if not isinstance(channels_text, str):
        raise TypeError("channels_text must be a string")
    grouped: dict[str, list[str]] = {}
    for lineno, raw_line in enumerate(channels_text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        tag_raw, sep, url_raw = line.partition("=")
        if not sep:
            raise ValueError(f"NOTIFY_URLS line {lineno}: expected '<tag>=<url>'")
        tag = tag_raw.strip()
        url = url_raw.strip()
        if not _TAG_RE.fullmatch(tag):
            raise ValueError(f"NOTIFY_URLS line {lineno}: invalid tag name {tag!r}")
        if not url or any(ch.isspace() for ch in url):
            raise ValueError(f"NOTIFY_URLS line {lineno}: invalid channel URL for tag {tag!r}")
        grouped.setdefault(tag, []).append(url)
    return MappingProxyType({tag: tuple(urls) for tag, urls in grouped.items()})


def _validate_recipient(recipient: str) -> str:
    """Validate that ``recipient`` is a single plain email address with no URL syntax."""
    if not isinstance(recipient, str):
        raise TypeError("recipient must be a string")
    if not recipient or len(recipient) > 254 or not _PLAIN_EMAIL_RE.fullmatch(recipient):
        raise ValueError("recipient must be a single plain email address")
    local, domain = recipient.split("@", 1)
    if (
        len(local) > 64
        or local.startswith(".")
        or local.endswith(".")
        or ".." in local
        or ".." in domain
    ):
        raise ValueError("recipient must be a single plain email address")
    return recipient


def _url_secret_tokens(url: str) -> set[str]:
    """Collect URL substrings so any raised error text is scrubbed of channel credentials."""
    tokens: set[str] = {url}
    try:
        parts = urlsplit(url)
    except ValueError:
        return tokens
    for candidate in (parts.username, parts.password):
        if candidate:
            tokens.add(candidate)
            tokens.add(unquote(candidate))
    if parts.scheme.lower() not in {"mailto", "mailtos"} and parts.hostname:
        tokens.add(parts.hostname)
    for segment in parts.path.split("/"):
        if len(segment) >= 4:
            tokens.add(segment)
            tokens.add(unquote(segment))
    for _key, value in _split_query_preserve_plus(parts.query):
        if len(value) >= 4:
            tokens.add(value)
    return tokens


def _extract_mail_server_identity(plugin: Any) -> tuple[Any, ...]:
    return (
        plugin.smtp_host,
        plugin.host,
        plugin.port,
        plugin.secure_mode,
        getattr(plugin, "user", None),
        getattr(plugin, "password", None),
    )


def _is_mail_plugin(plugin: Any) -> bool:
    return (
        all(hasattr(plugin, attr) for attr in ("smtp_host", "host", "port", "targets", "cc", "bcc"))
        and getattr(plugin, "secure_mode", None) is not None
    )


def _build_isolated_channel(
    apprise_mod: ModuleType,
    url: str,
    *,
    tag: str,
    recipient: str | None,
) -> Any:
    """Build a fresh isolated ``apprise.Apprise`` instance for one URL.

    When ``recipient`` is set, require a mail plugin, strip any path targets and
    ``to``/``cc``/``bcc`` query parameters from the URL, pass the percent-encoded single
    recipient as ``to``, and verify the parsed plugin's server identity and recipients
    before returning.
    """
    base = apprise_mod.Apprise()
    if not base.add(url) or len(base) != 1:
        raise ValueError(f"invalid channel URL for tag {tag!r}")
    if recipient is None:
        return base

    base_plugin = list(base)[0]
    if not _is_mail_plugin(base_plugin):
        raise ValueError(f"recipient override requires a mail channel for tag {tag!r}")
    expected_identity = _extract_mail_server_identity(base_plugin)

    parts = urlsplit(url)
    kept_query = [
        (k, v)
        for k, v in _split_query_preserve_plus(parts.query)
        if k.strip().lstrip("+").lower() not in _RECIPIENT_QUERY_KEYS
    ]
    kept_query.append(("to", recipient))
    rebuilt = urlunsplit(
        (parts.scheme, parts.netloc, "", urlencode(kept_query, quote_via=quote), "")
    )

    isolated = apprise_mod.Apprise()
    if not isolated.add(rebuilt) or len(isolated) != 1:
        raise ValueError(f"failed to build mail channel for tag {tag!r}")
    plugin = list(isolated)[0]
    if type(plugin) is not type(base_plugin) or not _is_mail_plugin(plugin):
        raise ValueError(f"channel verification failed for tag {tag!r}")
    if _extract_mail_server_identity(plugin) != expected_identity:
        raise ValueError(f"SMTP server verification failed for tag {tag!r}")
    if getattr(plugin, "from_addr", None) != getattr(base_plugin, "from_addr", None):
        raise ValueError(f"sender verification failed for tag {tag!r}")
    if getattr(plugin, "reply_to", None) != getattr(base_plugin, "reply_to", None):
        raise ValueError(f"reply-to verification failed for tag {tag!r}")
    plugin_headers = dict(getattr(plugin, "headers", None) or {})
    if any(str(h).strip().lower() in _RECIPIENT_QUERY_KEYS for h in plugin_headers):
        raise ValueError(f"unexpected recipient header for tag {tag!r}")
    base_headers = {
        k: v
        for k, v in dict(getattr(base_plugin, "headers", None) or {}).items()
        if str(k).strip().lower() not in _RECIPIENT_QUERY_KEYS
    }
    if plugin_headers != base_headers:
        raise ValueError(f"header verification failed for tag {tag!r}")

    targets = list(plugin.targets)
    if len(targets) != 1 or targets[0] != (False, recipient):
        raise ValueError(f"recipient verification failed for tag {tag!r}")
    if plugin.cc or plugin.bcc:
        raise ValueError(f"unexpected cc/bcc recipients for tag {tag!r}")
    return isolated


class Notify:
    """Send notifications to named channels defined as ``<tag>=<url>`` lines."""

    def __init__(self, channels_text: str = "") -> None:
        self._channels: Mapping[str, tuple[str, ...]] = _parse_channels(channels_text)
        secrets: set[str] = {channels_text} if channels_text else set()
        for urls in self._channels.values():
            for url in urls:
                secrets.update(_url_secret_tokens(url))
        self._secrets: frozenset[str] = frozenset(secrets)

    def __repr__(self) -> str:
        return f"Notify(tags={sorted(self._channels)!r})"

    @property
    def tags(self) -> tuple[str, ...]:
        """Sorted names of configured channels."""
        return tuple(sorted(self._channels))

    def _is_mail_channel(self, tag: str) -> bool:
        """True when ``tag`` exists and every URL configured under it is a mail plugin."""
        urls = self._channels.get(tag)
        if not urls:
            return False
        apprise_mod = require_optional("apprise", extra="notify")
        for url in urls:
            checker = apprise_mod.Apprise()
            if not checker.add(url) or len(checker) != 1:
                return False
            if not _is_mail_plugin(list(checker)[0]):
                return False
        return True

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> Notify:
        """Build a ``Notify`` adapter from ``NOTIFY_URLS`` in ``environ``."""
        env = os.environ if environ is None else environ
        raw = env.get(RuntimeEnvKey.NOTIFY_URLS.value, "")
        return cls(raw)

    def client(self) -> Any:
        """Return a fresh ``apprise.Apprise`` loaded with all configured channels."""
        apprise_mod = require_optional("apprise", extra="notify")
        instance = apprise_mod.Apprise()
        for tag, urls in self._channels.items():
            for url in urls:
                before = len(instance)
                if not instance.add(url, tag=tag) or len(instance) != before + 1:
                    raise ValueError(f"invalid channel URL for tag {tag!r}")
        return instance

    def probe(self) -> ProbeResult:
        """Check that ``NOTIFY_URLS`` parses cleanly with Apprise without revealing any URL."""
        started = time.perf_counter()
        if not self._channels:
            return ProbeResult(
                name="notify",
                ok=False,
                detail="NOTIFY_URLS is not configured",
                duration_ms=round((time.perf_counter() - started) * 1000.0, 2),
            )
        try:
            self.client()
        except ValueError as exc:
            return ProbeResult(
                name="notify",
                ok=False,
                detail=str(exc),
                duration_ms=round((time.perf_counter() - started) * 1000.0, 2),
            )
        tag_list = ", ".join(self.tags)
        return ProbeResult(
            name="notify",
            ok=True,
            detail=f"ok ({len(self._channels)} tag(s): {tag_list})",
            duration_ms=round((time.perf_counter() - started) * 1000.0, 2),
        )

    async def send(
        self,
        to: str,
        title: str,
        body: str,
        *,
        recipient: str | None = None,
    ) -> None:
        """Send one notification to channel tag ``to``, in a worker thread.

        Raises ``ValueError`` when ``to`` is unknown, ``recipient`` is malformed or not a single
        plain email address, or a built mail channel fails server/recipient verification.
        Raises ``RuntimeError`` with a redacted message when delivery fails.
        """
        await asyncio.to_thread(self._send, to, title, body, recipient)

    def _send(self, to: str, title: str, body: str, recipient: str | None) -> None:
        urls = self._channels.get(to)
        if not urls:
            raise ValueError(f"unknown notify tag: {to!r}")
        validated_recipient = _validate_recipient(recipient) if recipient is not None else None
        apprise_mod = require_optional("apprise", extra="notify")

        # Build and verify every target before sending any message.
        built = [
            _build_isolated_channel(apprise_mod, url, tag=to, recipient=validated_recipient)
            for url in urls
        ]

        for channel in built:
            try:
                result = channel.notify(title=title, body=body)
            except Exception as exc:
                scrubbed = redact_value(exc, extra_secrets=self._secrets)
                raise RuntimeError(f"notify send failed for tag {to!r}: {scrubbed}") from None
            if not result:
                raise RuntimeError(f"notify send failed for tag {to!r}")


def __dir__() -> list[str]:
    return sorted(__all__)


def _main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m infra2_sdk.notify",
        description="Channel-based notifications backed by Apprise.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("probe", help="validate NOTIFY_URLS without sending a message")
    parser.parse_args(argv)
    result = Notify.from_env().probe()
    print(result.to_json(), end="")
    return 0 if result.ok else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(_main())

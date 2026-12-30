# `infra2_sdk.notify`

An App sends email (`mailto://`), Feishu (`feishu://`), Discord (`discord://`), and JSON webhook
(`json://`) messages to named channel tags through Apprise. Install the `notify` extra.

**Not here:** an in-app inbox, user notification preferences, a template system, or platform
alert rules (those stay in infra2).

## Public names

| Name | What it gives |
|---|---|
| `Notify` | Parses `<tag>=<url>` lines from `channels_text`; `Notify.from_env(environ=None)` reads `NOTIFY_URLS`; `tags` lists sorted tag names; `client()` returns a fresh `apprise.Apprise` loaded with all configured channels; `probe()` validates all URLs with Apprise without exposing tokens; `await send(to, title, body, *, recipient=None)` delivers one message from a worker thread, so the event loop is not blocked (code with no event loop uses `asyncio.run`) |

## Configuration

Declare channels in `NOTIFY_URLS` (sensitive variable in `data/shared_env.yaml`), one
`<tag>=<url>` entry per line. Blank lines and `#` comment lines are ignored.

```text
mail=mailto://user:pass@smtp.example.com:587?from=noreply@example.com
ops=feishu://example-token
alerts=discord://123456789012345678/example-token
webhook=json://127.0.0.1:28025/received
```

```python
import asyncio

from infra2_sdk.notify import Notify

notifier = Notify.from_env()
apprise_client = notifier.client()
asyncio.run(notifier.send("webhook", "Deploy done", "Release is healthy"))
```

- `apprise` is imported lazily only when `probe()` or `send()` runs.
- `repr(Notify(...))`, `probe()`, and all errors omit channel URLs, passwords, and tokens.
- An unknown `to` tag raises `ValueError` naming the tag.
- A failed delivery raises `RuntimeError` with a redacted message containing no URL or secret.

## Single-recipient safety (`recipient=...`)

Apprise's `notify()` accepts no per-call recipient, so when `recipient` is provided for a mail
channel (`mailto://` / `mailtos://`):

1. `recipient` must be a single plain email address (no whitespace, control characters, `,`, `;`,
   `&`, `?`, `#`, `%`, or display-name syntax).
2. A fresh isolated `apprise.Apprise()` instance is built with path targets and `to`/`cc`/`bcc`
   query parameters stripped and `to` set to the percent-encoded `recipient`.
3. Before sending, the parsed plugin is verified to keep the exact SMTP host, port, TLS mode,
   and credentials of the channel URL, with `targets == [(False, recipient)]` and empty `cc` and
   `bcc`. If any check fails, `ValueError` is raised and nothing is sent.
4. Passing `recipient` with a non-mail channel raises `ValueError`.

## CLI

```bash
python -m infra2_sdk.notify probe   # validate NOTIFY_URLS without sending a message
```

"""The check of the App template (``data/testkit_app.yaml``): one write and read on each
stand-in, and a delete where it has one, with the adapters of the SDK where it has them."""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

from infra2_sdk.analytics import track_event
from infra2_sdk.llm import LlmSettings, create_llm_agent
from infra2_sdk.notify import Notify
from infra2_sdk.storage import S3, Postgres, ProbeResult, Redis
from infra2_sdk.telemetry import Telemetry, redact

# The receivers keep what carries this name apart from what an App test reads (testkit.py).
_CHECK = "testkit-check"
_ERROR_BODY_LIMIT = 200


def _format_error(exc: Exception) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        try:
            raw = exc.read(4096)
        except Exception:  # noqa: BLE001 - body is best-effort context for the status line
            raw = b""
        finally:
            exc.close()
        body = " ".join(redact(raw.decode("utf-8", errors="replace")).split())
        if len(body) > _ERROR_BODY_LIMIT:
            body = f"{body[:_ERROR_BODY_LIMIT]}..."
        reason = " ".join(redact(str(exc.reason)).split())
        headline = f"HTTP {exc.code} {reason}".strip()
        return f"{headline}: {body}" if body else headline
    return " ".join(redact(exc).split())


def _call(method: str, url: str, body: Any = None) -> Any:
    data = None if body is None else json.dumps(body).encode()
    headers = {"Content-Type": "application/json"}
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    with urllib.request.urlopen(request, timeout=5) as response:
        raw = response.read()
    return json.loads(raw) if raw else None


def _verified(probe: ProbeResult, did: str) -> str:
    if not probe.ok:
        raise RuntimeError(probe.detail)
    return did


def _kept(url: str, mark: str) -> None:
    if mark not in json.dumps(_call("GET", f"{url}/checks")):
        raise RuntimeError("the receiver did not keep the request")


def _postgres() -> str:
    did = "wrote, read and deleted a row of a temporary table"
    return _verified(Postgres.from_env().probe(write=True), did)


def _redis() -> str:
    return _verified(Redis.from_env().probe(write=True), "wrote, read and deleted a key")


def _s3() -> str:
    store = S3.from_env()
    store.ensure_bucket()
    return _verified(store.probe(write=True), f"put, got and deleted an object in {store.bucket!r}")


def _otlp() -> str:
    from opentelemetry import trace

    service = f"{_CHECK}-{secrets.token_hex(4)}"
    telemetry = Telemetry.init(service, log_level=None)
    with trace.get_tracer(_CHECK).start_as_current_span("check"):
        pass
    telemetry.force_flush()
    url = os.environ["TESTKIT_OTLP_SIGNALS_URL"]
    deadline = time.monotonic() + 10
    while service not in _call("GET", f"{url}/checks"):
        if time.monotonic() > deadline:
            raise RuntimeError("the collector did not write the span")
        time.sleep(0.1)
    return "sent a span and read it from the file of the collector"


def _openpanel() -> str:
    mark = f"m-{secrets.token_hex(4)}"
    if not track_event(_CHECK, {"mark": mark}, background=False):
        raise RuntimeError("the event was not accepted")
    _kept(os.environ["OPENPANEL_API_URL"], mark)
    return "sent an event and read it from the receiver"


def _llm() -> str:
    mark = f"m-{secrets.token_hex(4)}"
    settings = LlmSettings.from_env(small_model=_CHECK)
    agent = create_llm_agent(
        "testkit.check", settings=settings, max_attempts=1, model_settings={"timeout": 5}
    )
    agent.run_sync(mark)
    _kept(os.environ["LLM_BASE_URL"].removesuffix("/v1"), mark)
    return "asked the model, got an answer and read the request from the receiver"


def _prefect() -> str:
    url = os.environ["PREFECT_API_URL"]
    name = f"testkit_check_{secrets.token_hex(4)}"
    _call("POST", f"{url}/variables/", {"name": name, "value": "ok"})
    try:
        if _call("GET", f"{url}/variables/name/{name}")["value"] != "ok":
            raise RuntimeError("the variable read back differs")
    finally:
        _call("DELETE", f"{url}/variables/name/{name}")
    return "made, read and deleted a variable"


def _mail() -> str:
    mark = f"m-{secrets.token_hex(4)}"
    notifier = Notify.from_env(os.environ)
    asyncio.run(notifier.send("webhook", _CHECK, mark))
    asyncio.run(notifier.send("mail", _CHECK, mark, recipient="check@example.test"))
    checks_url = os.environ.get("TESTKIT_MAIL_URL", "http://mail:8025").rstrip("/")
    seen = json.dumps(_call("GET", f"{checks_url}/checks"))
    if mark not in seen or "check@example.test" not in seen:
        raise RuntimeError("the mail stand-in did not keep the check messages")
    return "sent a json and a mail message and read them from the stand-in"


def _oauth() -> str:
    base = os.environ.get("TESTKIT_OAUTH_URL", "http://oauth:8085").rstrip("/")
    mark = f"{_CHECK}-{secrets.token_hex(4)}"

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *_args: Any) -> Any:
            return None

    opener = urllib.request.build_opener(_NoRedirect)
    auth_url = f"{base}/google/o/oauth2/v2/auth?" + urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": mark,
            "redirect_uri": "http://127.0.0.1/callback",
            "state": "check",
        }
    )
    try:
        opener.open(auth_url, timeout=5)
        raise RuntimeError("expected 302 from oauth authorize")
    except urllib.error.HTTPError as err:
        if err.code != 302:
            raise RuntimeError(
                f"expected 302 from oauth authorize, got {_format_error(err)}"
            ) from None
        location = err.headers.get("Location") or ""
    if "code=" not in location:
        raise RuntimeError("oauth authorize redirect missing code")
    _kept(base, mark)
    return "completed authorize redirect and read the request from the stand-in"


_CHECKS: dict[str, Callable[[], str]] = {
    "postgres": _postgres,
    "redis": _redis,
    "s3": _s3,
    "otlp": _otlp,
    "openpanel": _openpanel,
    "llm": _llm,
    "prefect": _prefect,
    "mail": _mail,
    "oauth": _oauth,
}
_OPTIONAL_DEFAULTS: dict[str, tuple[str, str]] = {
    "openpanel": ("OPENPANEL_API_URL", "http://openpanel:4400"),
    "llm": ("LLM_BASE_URL", "http://llm:8081/v1"),
    "prefect": ("PREFECT_API_URL", "http://prefect:4200/api"),
    "mail": ("TESTKIT_MAIL_URL", "http://mail:8025"),
    "oauth": ("TESTKIT_OAUTH_URL", "http://oauth:8085"),
}


def _standin_requested(name: str) -> bool:
    """True for the four default stand-ins, and for an optional stand-in that is
    requested by COMPOSE_PROFILES, running on the Compose network, or given an explicit URL."""
    spec = _OPTIONAL_DEFAULTS.get(name)
    if spec is None:
        return True
    if not os.environ.get("TESTKIT_APP_TEMPLATE"):
        return True
    env_key, default_url = spec
    raw = os.environ.get(env_key, "").strip()
    if not raw or raw != default_url:
        return True
    profiles = {
        item for item in re.split(r"[,\s]+", os.environ.get("COMPOSE_PROFILES", "")) if item
    }
    if name in profiles or "*" in profiles:
        return True
    parsed = urllib.parse.urlsplit(default_url)
    assert parsed.hostname and parsed.port
    try:
        socket.getaddrinfo(parsed.hostname, parsed.port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return False
    return True


def _main() -> int:
    ran = 0
    failed = []
    for name, check in _CHECKS.items():
        if not _standin_requested(name):
            print(f"skip {name}: not started", flush=True)
            continue
        ran += 1
        started = time.perf_counter()
        try:
            line, did = "ok  ", check()
        except Exception as exc:  # noqa: BLE001 - each component reports, then the exit code
            failed.append(name)
            line, did = "FAIL", _format_error(exc)  # one line for each
        print(f"{line} {name} ({time.perf_counter() - started:.2f}s): {did}", flush=True)
    verdict = f"FAILED: {', '.join(failed)}" if failed else f"passed: {ran} components"
    print(f"testkit check {verdict}", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(_main())

"""Stand-ins for the services that an App talks to, for its tests (docs/testkit.md).

``python -m infra2_sdk.testkit up postgres s3 otlp`` starts them on 127.0.0.1, ``down`` removes
them, and ``compose-file`` prints the file that an App includes in its own compose file.
``fragment`` and ``fragment-env`` print the same stand-ins and their variables for a platform
that has only the image of an App (``_testkit_fragment``).

``serve`` is the receiver of OpenPanel, of the model (delegated to ``infra2_sdk._llm_standin``),
and of the collector's file. The image of the testkit (testkit.Dockerfile) holds this file as
``/testkit.py`` and the compose file runs it as a script, so it imports the standard library only
at top level (``_llm_standin`` also has stdlib-only top-level imports). The receivers keep what
the check of the App template sends apart (``GET /checks``).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from email import policy as email_policy
from email.parser import BytesParser
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import SplitResult, parse_qs, urlencode, urlsplit, urlunsplit

_STANDINS = ("postgres", "redis", "s3", "otlp", "openpanel", "llm", "prefect", "mail", "oauth")
_PROFILES = ("openpanel", "llm", "prefect", "mail", "oauth")
_SANDBOX_ID_LABEL = "com.infra2_sdk.sandbox.id"
_SANDBOX_CREATED_LABEL = "com.infra2_sdk.sandbox.created_at"
_SANDBOX_EXPIRES_LABEL = "com.infra2_sdk.sandbox.expires_at"
_SANDBOX_PUBLIC_HOST_LABEL = "com.infra2_sdk.sandbox.public_host"
_SANDBOX_COMMIT_LABEL = "com.infra2_sdk.sandbox.commit"
_COMPOSE_PROJECT_LABEL = "com.docker.compose.project"
_COMPOSE_SERVICE_LABEL = "com.docker.compose.service"
_REAPER_IMAGE = (
    "docker.io/library/docker:28-cli"
    "@sha256:625d9431a9f54c5a2bc90f24f0e1c3d55b1349fd857dd85035f98c2c9acbdd4d"
)
_CADDY_IMAGE = (
    "docker.io/library/caddy:2.9-alpine"
    "@sha256:b4e3952384eb9524a887633ce65c752dd7c71314d2c2acf98cd5c715aaa534f0"
)
_SANDBOX_ID_RE = re.compile(r"\A[a-z0-9][a-z0-9_-]{0,39}\Z")
_TTL_RE = re.compile(r"\A([1-9][0-9]*)([smh]?)\Z")
_TTL_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600}
_SANDBOX_PORT_KEYS = (
    "POSTGRES",
    "REDIS",
    "S3",
    "OTLP",
    "OTLP_GRPC",
    "OTLP_SIGNALS",
    "OPENPANEL",
    "LLM",
    "PREFECT",
    "MAIL_SMTP",
    "MAIL",
    "OAUTH",
    "APP",
    "TLS",
)
_SANDBOX_SERVICE_PORT_MAP = {
    ("postgres", "5432/tcp"): "TESTKIT_POSTGRES_PORT",
    ("redis", "6379/tcp"): "TESTKIT_REDIS_PORT",
    ("s3", "9000/tcp"): "TESTKIT_S3_PORT",
    ("otlp", "4317/tcp"): "TESTKIT_OTLP_GRPC_PORT",
    ("otlp", "4318/tcp"): "TESTKIT_OTLP_PORT",
    ("otlp-signals", "4319/tcp"): "TESTKIT_OTLP_SIGNALS_PORT",
    ("openpanel", "4400/tcp"): "TESTKIT_OPENPANEL_PORT",
    ("llm", "8081/tcp"): "TESTKIT_LLM_PORT",
    ("prefect", "4200/tcp"): "TESTKIT_PREFECT_PORT",
    ("mail", "1025/tcp"): "TESTKIT_MAIL_SMTP_PORT",
    ("mail", "8025/tcp"): "TESTKIT_MAIL_PORT",
    ("oauth", "8085/tcp"): "TESTKIT_OAUTH_PORT",
    ("app", "8000/tcp"): "TESTKIT_APP_PORT",
    ("web", "3000/tcp"): "WEB_PORT",
    ("tls", "8443/tcp"): "TESTKIT_TLS_PORT",
}
_SIGNALS = (("traces", "resourceSpans"), ("metrics", "resourceMetrics"), ("logs", "resourceLogs"))
_OPENPANEL_FILES = {
    "/healthcheck": ("application/json", b'{"ok":true}'),
    "/op1.js": ("application/javascript", b"/* testkit openpanel */"),
}
# The check of the App template (_testkit_check.py) gives this name to what it sends: the model,
# the event name and the start of the service name. An App test does not see those requests.
_CHECK = "testkit-check"


def _from_check(body: dict[str, Any]) -> bool:
    payload = body.get("payload")
    name = payload.get("name") if isinstance(payload, dict) else None
    return name == _CHECK


class _Refused(Exception):
    """A request that the real service would not take."""

    def __init__(self, status: int, why: str) -> None:
        super().__init__(why)
        self.status = status


def _object(raw: bytes) -> dict[str, Any]:
    try:
        body = json.loads(raw)
    except ValueError:
        raise _Refused(400, "the body is not JSON") from None
    if not isinstance(body, dict):
        raise _Refused(400, "the body is not a JSON object")
    return body


def _openpanel(
    client_id: str, path: str, headers: Any, raw: bytes
) -> tuple[dict[str, Any], str, bytes]:
    if path != "/track":
        raise _Refused(404, "events go to /track")
    if headers.get("openpanel-client-id") != client_id:
        raise _Refused(401, "wrong openpanel-client-id")
    body = _object(raw)
    kind, payload = body.get("type"), body.get("payload")
    if not isinstance(kind, str) or not isinstance(payload, dict):
        raise _Refused(400, "the body needs a type and a payload object")
    if kind == "track" and not payload.get("name"):
        raise _Refused(400, "a track event needs a name")
    return body, "application/json", b"{}"


def _signals(file: Path) -> dict[str, list[str]]:
    """``{service.name: [signal, ...]}`` of the batches that the collector wrote to ``file``."""
    found: dict[str, set[str]] = {}
    for line in file.read_text(encoding="utf-8").splitlines() if file.is_file() else []:
        try:
            batch = json.loads(line)
        except ValueError:  # the collector still writes this line
            continue
        for signal, key in _SIGNALS:
            for entry in batch.get(key, []):
                attributes = entry.get("resource", {}).get("attributes", [])
                names = [a["value"] for a in attributes if a.get("key") == "service.name"]
                name = names[0].get("stringValue", "") if names else ""
                found.setdefault(name, set()).add(signal)
    return {name: sorted(signals) for name, signals in found.items()}


def _extract_smtp_addr(arg: str) -> str:
    _, sep, rest = arg.partition(":")
    text = (rest if sep else arg).strip()
    if text.startswith("<") and ">" in text:
        text = text[1 : text.index(">")]
    return text.strip().split()[0] if text.strip() else ""


def _serve_mail(host: str, smtp_port: int, http_port: int) -> None:
    lock = threading.Lock()
    accepted: list[dict[str, Any]] = []
    messages: list[dict[str, Any]] = []
    checks: list[dict[str, Any]] = []
    refused: list[dict[str, str]] = []

    class SmtpServer(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True

    class SmtpHandler(socketserver.StreamRequestHandler):
        def _reply(self, line: str) -> None:
            self.wfile.write(f"{line}\r\n".encode("ascii", errors="replace"))
            self.wfile.flush()

        def handle(self) -> None:
            self._reply("220 testkit SMTP ready")
            mail_from = ""
            recipients: list[str] = []
            while raw_line := self.rfile.readline():
                line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                upper = line.upper()
                if upper.startswith("EHLO"):
                    self._reply("250-testkit")
                    self._reply("250 AUTH PLAIN LOGIN")
                elif upper.startswith("HELO"):
                    self._reply("250 testkit")
                elif upper.startswith("AUTH PLAIN"):
                    parts = line.split(None, 2)
                    if len(parts) < 3:
                        self._reply("334 ")
                        self.rfile.readline()
                    self._reply("235 2.7.0 Authentication successful")
                elif upper.startswith("AUTH LOGIN"):
                    self._reply("334 VXNlcm5hbWU6")
                    self.rfile.readline()
                    self._reply("334 UGFzc3dvcmQ6")
                    self.rfile.readline()
                    self._reply("235 2.7.0 Authentication successful")
                elif upper.startswith("MAIL FROM"):
                    mail_from = _extract_smtp_addr(line)
                    recipients = []
                    self._reply("250 OK")
                elif upper.startswith("RCPT TO"):
                    recipients.append(_extract_smtp_addr(line))
                    self._reply("250 OK")
                elif upper == "DATA":
                    self._reply("354 End data with <CR><LF>.<CR><LF>")
                    data_lines: list[bytes] = []
                    while chunk := self.rfile.readline():
                        if chunk in (b".\r\n", b".\n"):
                            break
                        if chunk.startswith(b".."):
                            chunk = chunk[1:]
                        data_lines.append(chunk)
                    raw_bytes = b"".join(data_lines)
                    parsed = BytesParser(policy=email_policy.default).parsebytes(raw_bytes)
                    subject = str(parsed.get("Subject") or "")
                    body_part = parsed.get_body(preferencelist=("plain", "html"))
                    if body_part is not None:
                        body_text = body_part.get_content()
                    else:
                        payload = parsed.get_payload()
                        body_text = str(payload) if payload is not None else ""
                    entry = {
                        "from": mail_from,
                        "to": list(recipients),
                        "subject": subject,
                        "body": body_text,
                        "raw": raw_bytes.decode("utf-8", errors="replace"),
                    }
                    with lock:
                        if subject == _CHECK:
                            checks.append({"kind": "smtp", "message": entry})
                        else:
                            messages.append(entry)
                    mail_from = ""
                    recipients = []
                    self._reply("250 2.0.0 OK")
                elif upper == "RSET":
                    mail_from = ""
                    recipients = []
                    self._reply("250 OK")
                elif upper == "NOOP":
                    self._reply("250 OK")
                elif upper == "QUIT":
                    self._reply("221 Bye")
                    break
                else:
                    self._reply("500 Syntax error")

    class HttpHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def _send(self, status: int, content_type: str, payload: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def _json(self, status: int, value: object) -> None:
            self._send(status, "application/json", json.dumps(value).encode())

        def do_GET(self) -> None:
            with lock:
                if self.path == "/received":
                    self._json(
                        200,
                        {
                            "accepted": list(accepted),
                            "messages": list(messages),
                            "refused": list(refused),
                        },
                    )
                elif self.path == "/messages":
                    self._json(200, list(messages))
                elif self.path == "/checks":
                    self._json(200, list(checks))
                else:
                    self._json(404, {"error": f"no GET {self.path}"})

        def do_POST(self) -> None:
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.path != "/received":
                with lock:
                    refused.append({"path": self.path, "why": "messages go to /received"})
                self._json(404, {"error": {"message": "messages go to /received"}})
                return
            try:
                body = _object(raw)
            except _Refused as error:
                with lock:
                    refused.append({"path": self.path, "why": str(error)})
                self._json(error.status, {"error": {"message": str(error)}})
                return
            record = {"path": self.path, "body": body}
            with lock:
                if body.get("title") == _CHECK:
                    checks.append(record)
                else:
                    accepted.append(record)
            self._send(200, "application/json", b"{}")

    smtp_server = SmtpServer((host, smtp_port), SmtpHandler)
    http_server = ThreadingHTTPServer((host, http_port), HttpHandler)
    http_server.daemon_threads = True
    smtp_thread = threading.Thread(target=smtp_server.serve_forever, daemon=True)
    smtp_thread.start()
    print(
        f"testkit mail on port {smtp_server.server_address[1]} "
        f"http_port {http_server.server_address[1]}",
        flush=True,
    )
    try:
        http_server.serve_forever()
    finally:
        http_server.server_close()
        smtp_server.shutdown()
        smtp_server.server_close()


def _serve_oauth(host: str, port: int) -> None:
    """Stand-in OAuth2 provider serving Google and GitHub endpoints on one HTTP port."""
    default_identity: dict[str, Any] = {
        "id": os.environ.get("TESTKIT_OAUTH_USER_ID", "oauth-user-1"),
        "email": os.environ.get("TESTKIT_OAUTH_EMAIL", "ada@oauth.example.com"),
        "name": os.environ.get("TESTKIT_OAUTH_NAME", "Ada OAuth"),
        "login": os.environ.get("TESTKIT_OAUTH_LOGIN", "ada-oauth"),
        "verified": True,
    }
    lock = threading.Lock()
    identity: dict[str, Any] = dict(default_identity)
    codes: dict[str, dict[str, Any]] = {}
    tokens: dict[str, dict[str, Any]] = {}
    accepted: list[dict[str, Any]] = []
    checks: list[dict[str, Any]] = []
    refused: list[dict[str, str]] = []

    def _safe_redirect(url: str) -> bool:
        if not url or any(ch.isspace() or ord(ch) < 32 for ch in url):
            return False
        parsed = urlsplit(url)
        return parsed.scheme in {"http", "https"} and bool(parsed.netloc)

    def _record(bucket: str, entry: dict[str, Any], *, is_check: bool = False) -> None:
        with lock:
            if bucket == "refused":
                refused.append(entry)  # type: ignore[arg-type]
            elif is_check:
                checks.append(entry)
            else:
                accepted.append(entry)

    def _bearer_token(headers: Any) -> str:
        raw = str(headers.get("Authorization") or "").strip()
        scheme, _, value = raw.partition(" ")
        if scheme.lower() in {"bearer", "token"} and value.strip():
            return value.strip()
        return ""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def _send(self, status: int, content_type: str, payload: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def _json(self, status: int, value: object) -> None:
            self._send(status, "application/json", json.dumps(value).encode())

        def _handle_authorize(self, provider: str, query: dict[str, list[str]]) -> None:
            client_id = (query.get("client_id") or [""])[0]
            redirect_uri = (query.get("redirect_uri") or [""])[0]
            state = (query.get("state") or [""])[0]
            scope = (query.get("scope") or [""])[0]
            response_type = (query.get("response_type") or [""])[0]
            if not client_id or response_type != "code" or not _safe_redirect(redirect_uri):
                _record("refused", {"path": self.path, "why": "invalid authorize params"})
                self._json(400, {"error": "invalid_request"})
                return
            code = f"code-{secrets.token_urlsafe(12)}"
            is_check = client_id.startswith(_CHECK)
            with lock:
                snap = dict(identity)
                codes[code] = {
                    "provider": provider,
                    "client_id": client_id,
                    "redirect_uri": redirect_uri,
                    "identity": snap,
                    "is_check": is_check,
                }
            _record(
                "accepted",
                {
                    "provider": provider,
                    "step": "authorize",
                    "client_id": client_id,
                    "redirect_uri": redirect_uri,
                    "scope": scope,
                    "state": state,
                },
                is_check=is_check,
            )
            sep = "&" if "?" in redirect_uri else "?"
            params: dict[str, str] = {"code": code}
            if state:
                params["state"] = state
            location = f"{redirect_uri}{sep}{urlencode(params)}"
            self.send_response(302)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _handle_token(self, provider: str) -> None:
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            content_type = str(self.headers.get("Content-Type") or "").lower()
            if "application/json" in content_type:
                try:
                    parsed = _object(raw)
                except _Refused as error:
                    _record("refused", {"path": self.path, "why": str(error)})
                    self._json(error.status, {"error": "invalid_request"})
                    return
                code = str(parsed.get("code") or "")
                redirect_uri = str(parsed.get("redirect_uri") or "")
                grant_type = str(parsed.get("grant_type") or "authorization_code")
            else:
                form = parse_qs(raw.decode("utf-8", errors="replace"))
                code = (form.get("code") or [""])[0]
                redirect_uri = (form.get("redirect_uri") or [""])[0]
                grant_type = (form.get("grant_type") or ["authorization_code"])[0]
            if grant_type != "authorization_code" or not code:
                _record("refused", {"path": self.path, "why": "missing code or bad grant_type"})
                self._json(400, {"error": "invalid_grant"})
                return
            with lock:
                issued = codes.pop(code, None)
            if (
                issued is None
                or issued["provider"] != provider
                or (redirect_uri and redirect_uri != issued["redirect_uri"])
            ):
                _record("refused", {"path": self.path, "why": "unknown or mismatched code"})
                self._json(400, {"error": "invalid_grant"})
                return
            access_token = f"tok-{secrets.token_urlsafe(16)}"
            with lock:
                tokens[access_token] = {
                    "provider": provider,
                    "identity": issued["identity"],
                }
            _record(
                "accepted",
                {
                    "provider": provider,
                    "step": "token",
                    "redirect_uri": redirect_uri or issued["redirect_uri"],
                },
                is_check=bool(issued["is_check"]),
            )
            if provider == "google":
                self._json(
                    200,
                    {
                        "access_token": access_token,
                        "token_type": "Bearer",
                        "expires_in": 3600,
                        "refresh_token": f"refresh-{secrets.token_urlsafe(12)}",
                    },
                )
            else:
                self._json(
                    200,
                    {
                        "access_token": access_token,
                        "token_type": "bearer",
                        "scope": "read:user,user:email",
                        "refresh_token": f"gh-refresh-{secrets.token_urlsafe(12)}",
                    },
                )

        def do_GET(self) -> None:
            parsed = urlsplit(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)
            if path == "/received":
                with lock:
                    self._json(200, {"accepted": list(accepted), "refused": list(refused)})
                return
            if path == "/checks":
                with lock:
                    self._json(200, list(checks))
                return
            if path == "/google/o/oauth2/v2/auth":
                self._handle_authorize("google", query)
                return
            if path == "/github/login/oauth/authorize":
                self._handle_authorize("github", query)
                return
            if path == "/google/v1/people/me":
                token = _bearer_token(self.headers)
                with lock:
                    session = tokens.get(token)
                if session is None or session["provider"] != "google":
                    self._json(401, {"error": "invalid_token"})
                    return
                ident = session["identity"]
                self._json(
                    200,
                    {
                        "resourceName": f"people/{ident['id']}",
                        "emailAddresses": [
                            {
                                "value": ident["email"],
                                "metadata": {
                                    "primary": True,
                                    "verified": bool(ident.get("verified", True)),
                                },
                            }
                        ],
                        "names": [{"displayName": ident["name"]}],
                    },
                )
                return
            if path == "/github/user":
                token = _bearer_token(self.headers)
                with lock:
                    session = tokens.get(token)
                if session is None or session["provider"] != "github":
                    self._json(401, {"message": "Bad credentials"})
                    return
                ident = session["identity"]
                self._json(
                    200,
                    {
                        "id": ident["id"],
                        "login": ident["login"],
                        "name": ident["name"],
                        "email": None,
                    },
                )
                return
            if path == "/github/user/emails":
                token = _bearer_token(self.headers)
                with lock:
                    session = tokens.get(token)
                if session is None or session["provider"] != "github":
                    self._json(401, {"message": "Bad credentials"})
                    return
                ident = session["identity"]
                self._json(
                    200,
                    [
                        {
                            "email": ident["email"],
                            "primary": True,
                            "verified": bool(ident.get("verified", True)),
                        }
                    ],
                )
                return
            self._json(404, {"error": f"no GET {path}"})

        def do_POST(self) -> None:
            path = urlsplit(self.path).path
            if path == "/google/token":
                self._handle_token("google")
                return
            if path == "/github/login/oauth/access_token":
                self._handle_token("github")
                return
            if path == "/control/identity":
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                try:
                    body = _object(raw)
                except _Refused as error:
                    self._json(error.status, {"error": str(error)})
                    return
                with lock:
                    for key in ("id", "email", "name", "login", "verified"):
                        if key in body:
                            identity[key] = body[key]
                    snap = dict(identity)
                self._json(200, snap)
                return
            if path == "/control/reset":
                with lock:
                    identity.clear()
                    identity.update(default_identity)
                    codes.clear()
                    tokens.clear()
                    accepted.clear()
                    checks.clear()
                    refused.clear()
                self._json(200, {"ok": True})
                return
            _record("refused", {"path": path, "why": "unknown POST path"})
            self._json(404, {"error": f"no POST {path}"})

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    print(f"testkit oauth on port {server.server_address[1]}", flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()


def _serve(
    kind: str,
    host: str,
    port: int,
    signals_file: Path,
    recordings: Path | None,
    http_port: int = 8025,
) -> None:
    if kind == "mail":
        _serve_mail(host, port, http_port)
        return
    if kind == "oauth":
        _serve_oauth(host, port)
        return
    if kind == "llm":
        from infra2_sdk import _llm_standin

        rec_dir = recordings or (os.environ.get("TESTKIT_LLM_RECORDINGS", "").strip() or None)
        answer = None if rec_dir is not None else os.environ.get("TESTKIT_LLM_ANSWER", "ok")
        api_key = os.environ.get("TESTKIT_LLM_API_KEY", "testkit-llm-key")
        server = _llm_standin.LlmStandIn(
            rec_dir,
            answer=answer,
            api_key=api_key,
            host=host,
            port=port,
        )
        print(f"testkit llm on port {server.port}", flush=True)
        try:
            server.serve_forever()
        finally:
            server.close()
        return

    accepted: list[dict[str, Any]] = []
    checks: list[dict[str, Any]] = []
    refused: list[dict[str, str]] = []
    client_id = os.environ.get("TESTKIT_OPENPANEL_CLIENT_ID", "testkit-client")
    post = partial(_openpanel, client_id) if kind == "openpanel" else None

    _local_origin = re.compile(r"^https?://(127\.0\.0\.1|localhost|app)(:\d+)?\Z")
    _extra_origins = _parse_cors_patterns(os.environ.get("TESTKIT_CORS_ORIGINS", ""))

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def _cors_origin(self) -> str | None:
            origin = self.headers.get("Origin", "")
            if not origin:
                return None
            if _local_origin.match(origin):
                return origin
            return origin if any(pattern.match(origin) for pattern in _extra_origins) else None

        def _send(self, status: int, content_type: str, payload: bytes) -> None:
            self.send_response(status)
            if kind == "openpanel" and (origin := self._cors_origin()) is not None:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_OPTIONS(self) -> None:
            origin = self._cors_origin()
            if kind == "openpanel" and origin is not None:
                self.send_response(204)
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header(
                    "Access-Control-Allow-Headers",
                    "Content-Type, openpanel-client-id, openpanel-sdk-name, openpanel-sdk-version",
                )
                self.send_header("Access-Control-Max-Age", "600")
                self.send_header("Vary", "Origin")
                self.end_headers()
                return
            self._send(404, "application/json", b'{"error":"no OPTIONS"}')

        def _json(self, status: int, value: object) -> None:
            self._send(status, "application/json", json.dumps(value).encode())

        def do_GET(self) -> None:
            if kind == "otlp" and self.path in ("/signals", "/checks"):
                found = _signals(signals_file).items()
                mine = self.path == "/checks"
                self._json(200, {n: s for n, s in found if n.startswith(_CHECK) == mine})
            elif kind == "otlp" and self.path == "/records":
                # The collector appends while this reads: a line without its end is for later.
                written = signals_file.read_bytes() if signals_file.is_file() else b""
                whole = written[: written.rfind(b"\n") + 1]
                self._send(200, "application/x-ndjson", whole)
            elif kind != "otlp" and self.path == "/received":
                self._json(200, {"accepted": accepted, "refused": refused})
            elif kind != "otlp" and self.path == "/checks":
                self._json(200, checks)
            elif kind == "openpanel" and self.path in _OPENPANEL_FILES:
                self._send(200, *_OPENPANEL_FILES[self.path])
            else:
                self._json(404, {"error": f"no GET {self.path}"})

        def do_POST(self) -> None:
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            try:
                if post is None:
                    raise _Refused(404, "OTLP goes to the collector")
                body, content_type, reply = post(self.path, self.headers, raw)
            except _Refused as error:
                refused.append({"path": self.path, "why": str(error)})
                print(f"testkit {kind}: refused POST {self.path}: {error}", file=sys.stderr)
                self._json(error.status, {"error": {"message": str(error)}})
                return
            (checks if _from_check(body) else accepted).append({"path": self.path, "body": body})
            self._send(200, content_type, reply)

    server = ThreadingHTTPServer((host, port), Handler)
    print(f"testkit {kind} on port {server.server_address[1]}", flush=True)
    server.serve_forever()


def _format_url_host(host: str) -> str:
    stripped = host.strip()
    if ":" in stripped and not (stripped.startswith("[") and stripped.endswith("]")):
        return f"[{stripped}]"
    return stripped


def _sanitize_cors_origins(raw_items: Sequence[str]) -> list[str]:
    """Validate and deduplicate exact origins or ``<scheme>://<host>:*`` patterns.

    Rejects bare ``*``, wildcard hostnames, credentials (including empty ``user@``), paths,
    queries, fragments, quotes/control characters, and invalid ports.
    """
    valid: list[str] = []
    seen: set[str] = set()
    for raw in raw_items:
        for item in raw.split(","):
            origin = item.strip().rstrip("/")
            if not origin or origin == "*":
                continue
            if any(ord(ch) <= 32 or ch in {'"', "'", "\\", "$"} for ch in origin):
                continue
            is_port_wildcard = origin.endswith(":*")
            check_url = origin[:-2] if is_port_wildcard else origin
            try:
                parsed = urlsplit(check_url)
                hostname = parsed.hostname
                port = parsed.port
            except ValueError:
                continue
            if parsed.scheme not in {"http", "https"} or not hostname or "*" in hostname:
                continue
            if parsed.username is not None or parsed.password is not None:
                continue
            if parsed.path or parsed.query or parsed.fragment:
                continue
            if is_port_wildcard and port is not None:
                continue
            if origin not in seen:
                seen.add(origin)
                valid.append(origin)
    return valid


def _parse_cors_patterns(raw: str) -> tuple[re.Pattern[str], ...]:
    """Compile validated origins into anchored regular expressions."""
    patterns: list[re.Pattern[str]] = []
    for origin in _sanitize_cors_origins([raw]):
        if origin.endswith(":*"):
            base = origin[:-2]
            patterns.append(re.compile(rf"^{re.escape(base)}(:\d+)?\Z"))
        else:
            patterns.append(re.compile(rf"^{re.escape(origin)}\Z"))
    return tuple(patterns)


def _runtime() -> str:
    return "docker" if shutil.which("docker") else "podman"


def _compose_file() -> Path:
    return Path(__file__).resolve().parent / "data" / "testkit.yaml"


def _llm_recordings_override() -> Path | None:
    """A compose file that mounts TESTKIT_LLM_RECORDINGS into ``llm``; ``None`` when it is unset.

    The caller removes the file. A directory that does not exist ends the command with exit 2.
    """
    raw = os.environ.get("TESTKIT_LLM_RECORDINGS", "").strip()
    if not raw:
        return None
    path = Path(raw).expanduser().resolve()
    if not path.is_dir():
        print(f"TESTKIT_LLM_RECORDINGS directory does not exist: {path}", file=sys.stderr)
        raise SystemExit(2)
    # `data/testkit.yaml` is published as an OCI artifact and cannot hold host bind
    # mounts; pass a temporary override file with JSON-quoted source path instead.
    source = json.dumps(str(path).replace("$", "$$"))
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".yaml", delete=False, encoding="utf-8"
    ) as tmp:
        tmp.write(
            "services:\n"
            "  llm:\n"
            "    environment:\n"
            "      TESTKIT_LLM_RECORDINGS: /recordings\n"
            "    volumes:\n"
            "      - type: bind\n"
            f"        source: {source}\n"
            "        target: /recordings\n"
            "        read_only: true\n"
        )
    return Path(tmp.name)


def _compose(*args: str, extra_files: Sequence[Path] = ()) -> int:
    # One project for each directory: `down` in one repository keeps the stand-ins of another.
    here = Path.cwd().resolve()
    directory = re.sub(r"[^a-z0-9_-]", "-", here.name.lower())
    name = f"infra2-testkit-{directory}-{hashlib.sha256(bytes(here)).hexdigest()[:8]}"
    project = ["--project-name", name, "--file", str(_compose_file())]
    for extra in extra_files:
        project += ["--file", str(extra)]
    return subprocess.run([_runtime(), "compose", *project, *args], check=False).returncode


def _resolve_sandbox_id(raw_id: str | None) -> str:
    candidate = (raw_id if raw_id is not None else os.environ.get("TESTKIT_SANDBOX_ID", "")).strip()
    if candidate:
        if _SANDBOX_ID_RE.match(candidate) is None:
            raise ValueError(
                f"invalid sandbox id {candidate!r}: use 1-40 chars matching [a-z0-9][a-z0-9_-]*"
            )
        return candidate
    here = Path.cwd().resolve()
    directory = re.sub(r"[^a-z0-9_-]", "-", here.name.lower()).strip("-_") or "app"
    return f"{directory[:28]}-{hashlib.sha256(bytes(here)).hexdigest()[:8]}"


def _sandbox_project(sandbox_id: str) -> str:
    return f"infra2-sandbox-{sandbox_id}"


def _parse_ttl(raw: str) -> int:
    match = _TTL_RE.match(raw.strip().lower())
    if match is None:
        raise ValueError(f"invalid TTL {raw!r}: use a positive integer with optional s, m, or h")
    return int(match.group(1)) * _TTL_UNITS[match.group(2)]


def _allocate_free_ports(bind_host: str, count: int) -> list[int]:
    cleaned = bind_host.strip()
    if cleaned in {"", "0.0.0.0"}:
        family, probe_host = socket.AF_INET, "127.0.0.1"
    elif cleaned in {"::", "[::]"}:
        family, probe_host = socket.AF_INET6, "::1"
    elif ":" in cleaned:
        family, probe_host = socket.AF_INET6, cleaned.strip("[]")
    else:
        family, probe_host = socket.AF_INET, cleaned
    sockets: list[socket.socket] = []
    try:
        for _ in range(count):
            sock = socket.socket(family, socket.SOCK_STREAM)
            sock.bind((probe_host, 0))
            sockets.append(sock)
        return [int(sock.getsockname()[1]) for sock in sockets]
    finally:
        for sock in sockets:
            sock.close()


def _docker_lines(runtime: str, *args: str) -> list[str]:
    proc = subprocess.run([runtime, *args], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"{runtime} {' '.join(args)} failed: {proc.stderr.strip()}")
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _docker_inspect_json(
    runtime: str, kind: str | None, ids: Sequence[str]
) -> list[dict[str, Any]]:
    if not ids:
        return []
    cmd = [runtime, *([kind] if kind else []), "inspect", *ids]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)} failed: {proc.stderr.strip()}")
    parsed = json.loads(proc.stdout)
    return parsed if isinstance(parsed, list) else []


def _sandbox_containers(runtime: str, *, project: str | None = None) -> list[dict[str, Any]]:
    label_filter = (
        f"label={_COMPOSE_PROJECT_LABEL}={project}" if project else f"label={_SANDBOX_ID_LABEL}"
    )
    ids = _docker_lines(runtime, "ps", "-aq", "--filter", label_filter)
    return _docker_inspect_json(runtime, None, ids)


def _sandbox_volumes(runtime: str) -> list[dict[str, Any]]:
    names = _docker_lines(runtime, "volume", "ls", "-q", "--filter", f"label={_SANDBOX_ID_LABEL}")
    return _docker_inspect_json(runtime, "volume", names)


def _sandbox_networks(runtime: str) -> list[dict[str, Any]]:
    ids = _docker_lines(runtime, "network", "ls", "-q", "--filter", f"label={_SANDBOX_ID_LABEL}")
    return _docker_inspect_json(runtime, "network", ids)


def _extract_published_ports(containers: Sequence[dict[str, Any]]) -> dict[str, str]:
    ports: dict[str, str] = {}
    for container in containers:
        labels = (container.get("Config") or {}).get("Labels") or {}
        service = str(labels.get(_COMPOSE_SERVICE_LABEL) or "")
        bindings = (container.get("NetworkSettings") or {}).get("Ports") or {}
        for proto_port, mapped in bindings.items():
            env_key = _SANDBOX_SERVICE_PORT_MAP.get((service, str(proto_port)))
            if not env_key and service == "tls" and str(proto_port).endswith("/tcp"):
                env_key = "TESTKIT_TLS_PORT"
            if not env_key or not isinstance(mapped, list) or not mapped:
                continue
            host_port = str(mapped[0].get("HostPort") or "").strip()
            if host_port:
                ports[env_key] = host_port
    return ports


def _is_ip_literal(host: str) -> bool:
    import ipaddress

    try:
        ipaddress.ip_address(host.strip().strip("[]"))
        return True
    except ValueError:
        return False


def _is_loopback_host(host: str) -> bool:
    return host.strip().strip("[]").lower() in {"127.0.0.1", "localhost", "::1"}


def _read_dotenv_value(env_path: Path, key: str) -> str:
    if not env_path.is_file():
        return ""
    for line in env_path.read_text(encoding="utf-8").splitlines():
        name, sep, value = line.strip().partition("=")
        if sep and not name.startswith("#") and name.strip() == key:
            val = value.strip()
            if len(val) > 1 and val[0] == val[-1] and val[0] in "'\"":
                val = val[1:-1]
            return val
    return ""


def _read_sandbox_env(runtime: str, sandbox_id: str) -> dict[str, str] | None:
    project = _sandbox_project(sandbox_id)
    containers = sorted(
        (
            item
            for item in _sandbox_containers(runtime, project=project)
            if (item.get("State") or {}).get("Running")
            and ((item.get("Config") or {}).get("Labels") or {}).get(_COMPOSE_SERVICE_LABEL)
            != "reaper"
        ),
        key=lambda item: str(item.get("Name") or item.get("Id") or ""),
    )
    if not containers:
        return None
    ports = _extract_published_ports(containers)
    public_host = "127.0.0.1"
    public_host_seen = False
    expires_at = 0
    commit_sha = ""
    for container in containers:
        labels = (container.get("Config") or {}).get("Labels") or {}
        raw_exp = str(labels.get(_SANDBOX_EXPIRES_LABEL) or "").strip()
        if raw_exp.isdigit():
            expires_at = max(expires_at, int(raw_exp))
        if not public_host_seen and labels.get(_SANDBOX_PUBLIC_HOST_LABEL):
            public_host = str(labels[_SANDBOX_PUBLIC_HOST_LABEL])
            public_host_seen = True
        if not commit_sha and labels.get(_SANDBOX_COMMIT_LABEL):
            commit_sha = str(labels[_SANDBOX_COMMIT_LABEL])
    url_host = _format_url_host(public_host)
    non_loopback = not _is_loopback_host(public_host)
    values = standin_env({**ports, "TESTKIT_PUBLIC_HOST": public_host})
    values.update(ports)
    values["ENVIRONMENT"] = "sandbox"
    values["SANDBOX_ID"] = sandbox_id
    values["COMPOSE_PROJECT_NAME"] = project
    values["TESTKIT_PUBLIC_HOST"] = public_host
    if commit_sha:
        values["SANDBOX_COMMIT"] = commit_sha
    if expires_at:
        values["SANDBOX_EXPIRES_AT"] = str(expires_at)
    if "TESTKIT_S3_PORT" in ports:
        values["S3_PUBLIC_ENDPOINT"] = f"http://{url_host}:{ports['TESTKIT_S3_PORT']}"
    if "TESTKIT_OTLP_PORT" in ports:
        values["NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT"] = (
            f"http://{url_host}:{ports['TESTKIT_OTLP_PORT']}"
        )
    if "TESTKIT_OAUTH_PORT" in ports:
        values["OAUTH_PUBLIC_ENDPOINT"] = f"http://{url_host}:{ports['TESTKIT_OAUTH_PORT']}"
    values["NEXT_PUBLIC_DEPLOYMENT_ENVIRONMENT"] = "sandbox"
    values["OPENPANEL_ENVIRONMENT"] = "sandbox"
    if non_loopback and "TESTKIT_TLS_PORT" in ports:
        values["APP_PUBLIC_URL"] = f"https://{url_host}:{ports['TESTKIT_TLS_PORT']}"
    else:
        app_port = ports.get("WEB_PORT") or ports.get("TESTKIT_APP_PORT")
        if app_port:
            values["APP_PUBLIC_URL"] = f"http://{url_host}:{app_port}"
    return values


def _list_sandboxes(runtime: str, *, now: int | None = None) -> list[dict[str, Any]]:
    current = int(time.time()) if now is None else now
    grouped: dict[str, dict[str, Any]] = {}

    def _entry(sandbox_id: str, project: str) -> dict[str, Any]:
        return grouped.setdefault(
            sandbox_id,
            {
                "id": sandbox_id,
                "project": project,
                "containers": 0,
                "running": 0,
                "volumes": 0,
                "created_at": 0,
                "expires_at": 0,
                "public_host": "",
            },
        )

    def _record_meta(
        item: dict[str, Any], labels: Mapping[str, Any], *, update_timestamps: bool = True
    ) -> None:
        if update_timestamps:
            for field, label in (
                ("created_at", _SANDBOX_CREATED_LABEL),
                ("expires_at", _SANDBOX_EXPIRES_LABEL),
            ):
                raw_ts = str(labels.get(label) or "").strip()
                if raw_ts.isdigit():
                    item[field] = max(item[field], int(raw_ts))
        if not item["public_host"] and labels.get(_SANDBOX_PUBLIC_HOST_LABEL):
            item["public_host"] = str(labels[_SANDBOX_PUBLIC_HOST_LABEL])

    def _safe_project(sandbox_id: str, labels: Mapping[str, Any]) -> str:
        raw = str(labels.get(_COMPOSE_PROJECT_LABEL) or "")
        return raw if raw.startswith("infra2-sandbox-") else _sandbox_project(sandbox_id)

    for container in _sandbox_containers(runtime):
        labels = (container.get("Config") or {}).get("Labels") or {}
        sandbox_id = str(labels.get(_SANDBOX_ID_LABEL) or "")
        if not sandbox_id:
            continue
        item = _entry(sandbox_id, _safe_project(sandbox_id, labels))
        item["containers"] += 1
        if (container.get("State") or {}).get("Running"):
            item["running"] += 1
        _record_meta(item, labels)

    for volume in _sandbox_volumes(runtime):
        labels = volume.get("Labels") or {}
        sandbox_id = str(labels.get(_SANDBOX_ID_LABEL) or "")
        if not sandbox_id:
            continue
        item = _entry(sandbox_id, _safe_project(sandbox_id, labels))
        item["volumes"] += 1
        _record_meta(item, labels, update_timestamps=(item["containers"] == 0))

    for network in _sandbox_networks(runtime):
        labels = network.get("Labels") or {}
        sandbox_id = str(labels.get(_SANDBOX_ID_LABEL) or "")
        if not sandbox_id:
            continue
        item = _entry(sandbox_id, _safe_project(sandbox_id, labels))
        _record_meta(item, labels, update_timestamps=(item["containers"] == 0))

    results: list[dict[str, Any]] = []
    for sandbox_id in sorted(grouped):
        item = grouped[sandbox_id]
        item["expired"] = bool(item["expires_at"] and item["expires_at"] <= current)
        results.append(item)
    return results


def _destroy_sandbox_project(runtime: str, project: str) -> None:
    if not project.startswith("infra2-sandbox-"):
        raise ValueError(f"refusing to destroy non-sandbox project {project!r}")
    project_filter = f"label={_COMPOSE_PROJECT_LABEL}={project}"
    sandbox_filter = f"label={_SANDBOX_ID_LABEL}"
    cids = _docker_lines(
        runtime, "ps", "-aq", "--filter", project_filter, "--filter", sandbox_filter
    )
    if cids:
        subprocess.run([runtime, "rm", "-f", "-v", *cids], check=False, stdout=sys.stderr)
    nids = _docker_lines(
        runtime, "network", "ls", "-q", "--filter", project_filter, "--filter", sandbox_filter
    )
    if nids:
        subprocess.run([runtime, "network", "rm", *nids], check=False, stdout=sys.stderr)
    vols = _docker_lines(
        runtime, "volume", "ls", "-q", "--filter", project_filter, "--filter", sandbox_filter
    )
    if vols:
        subprocess.run([runtime, "volume", "rm", *vols], check=False, stdout=sys.stderr)


_REAPER_SCRIPT = """
set -eu
PROJECT="$1"
EXPIRES_AT="$2"
REAPER_NAME="$3"
case "$PROJECT" in
  infra2-sandbox-*) ;;
  *) exit 2 ;;
esac
while :; do
  NOW="$(date +%s)"
  REM="$((EXPIRES_AT - NOW))"
  if [ "$REM" -le 0 ]; then
    break
  fi
  if [ "$REM" -gt 30 ]; then
    sleep 30
  else
    sleep "$REM"
  fi
done
PF="label=com.docker.compose.project=${PROJECT}"
SF="label=com.infra2_sdk.sandbox.id"
CIDS="$(docker ps -aq --filter "$PF" --filter "$SF" || true)"
for cid in $CIDS; do
  cname="$(docker inspect --format '{{.Name}}' "$cid" 2>/dev/null || true)"
  if [ "$cname" != "/${REAPER_NAME}" ]; then
    docker rm -f -v "$cid" >/dev/null 2>&1 || true
  fi
done
NIDS="$(docker network ls -q --filter "$PF" --filter "$SF" || true)"
for nid in $NIDS; do
  docker network rm "$nid" >/dev/null 2>&1 || true
done
VOLS="$(docker volume ls -q --filter "$PF" --filter "$SF" || true)"
for vol in $VOLS; do
  docker volume rm "$vol" >/dev/null 2>&1 || true
done
docker rm -f -v "$REAPER_NAME" >/dev/null 2>&1 || { sleep 60; exit 1; }
""".strip()

_SANDBOX_CHECK_RUNNER = """
import json
import os
import socket
import ssl
import subprocess
import sys
import threading
import urllib.request

cfg = json.loads(sys.argv[1])
forwards = cfg.get("forwards", [])
env = dict(os.environ)
env.update(cfg.get("env", {}))


def _pipe(src, dst):
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        for sock in (src, dst):
            try:
                sock.close()
            except OSError:
                pass


def _serve_forward(listen_port, target_host, target_port):
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", listen_port))
    srv.listen(64)

    def _loop():
        while True:
            try:
                client, _ = srv.accept()
            except OSError:
                break
            try:
                upstream = socket.create_connection((target_host, target_port), timeout=5)
            except OSError:
                client.close()
                continue
            threading.Thread(target=_pipe, args=(client, upstream), daemon=True).start()
            threading.Thread(target=_pipe, args=(upstream, client), daemon=True).start()

    threading.Thread(target=_loop, daemon=True).start()


for item in forwards:
    try:
        _serve_forward(int(item["listen_port"]), str(item["host"]), int(item["port"]))
    except OSError:
        pass

ca_pem = cfg.get("ca_pem") or ""
if ca_pem:
    ca_path = "/tmp/sandbox-ca.pem"
    parts = []
    for sys_ca in ("/etc/ssl/certs/ca-certificates.crt", "/etc/ssl/cert.pem"):
        if os.path.isfile(sys_ca):
            with open(sys_ca, encoding="utf-8", errors="replace") as fh:
                parts.append(fh.read())
            break
    parts.append(ca_pem)
    with open(ca_path, "w", encoding="utf-8") as fh:
        fh.write("\\n".join(parts))
    env["SSL_CERT_FILE"] = ca_path

base_url = cfg.get("base_url") or "http://127.0.0.1:8000"
if os.path.isfile("/app/check.py"):
    proc = subprocess.run(
        [sys.executable, "/app/check.py", base_url, "--summary"],
        env=env,
    )
    raise SystemExit(proc.returncode)

failed = 0
ssl_ctx = (
    ssl.create_default_context(cafile=env["SSL_CERT_FILE"])
    if base_url.startswith("https://") and env.get("SSL_CERT_FILE")
    else None
)
for route, label in (("/health", "health"), ("/api/health", "api_health")):
    try:
        with urllib.request.urlopen(
            f"{base_url.rstrip('/')}{route}", timeout=5, context=ssl_ctx
        ) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        if resp.status != 200 or body.get("status") != "healthy":
            print(f"FAIL component {label}: HTTP {resp.status} body={body}")
            failed += 1
        else:
            print(f"PASS component {label}")
            for name, info in sorted((body.get("checks") or {}).items()):
                if isinstance(info, dict) and info.get("ok") is True:
                    print(f"PASS component {name}")
                elif isinstance(info, dict) and info.get("ok") is False:
                    print(f"FAIL component {name}: {info.get('detail', '')}")
                    failed += 1
    except Exception as exc:
        print(f"FAIL component {label}: {exc}")
        failed += 1
raise SystemExit(1 if failed else 0)
""".strip()


def _start_sandbox_reaper(
    runtime: str,
    project: str,
    labels: Mapping[str, str],
    expires_at: int,
) -> None:
    reaper_name = f"{project}-reaper"
    subprocess.run(
        [runtime, "rm", "-f", reaper_name],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    cmd = [
        runtime,
        "run",
        "-d",
        "--name",
        reaper_name,
        "--restart",
        "unless-stopped",
        "-v",
        "/var/run/docker.sock:/var/run/docker.sock",
        *[item for k, v in labels.items() for item in ("--label", f"{k}={v}")],
        "--label",
        f"{_COMPOSE_PROJECT_LABEL}={project}",
        "--label",
        f"{_COMPOSE_SERVICE_LABEL}=reaper",
        _REAPER_IMAGE,
        "sh",
        "-ec",
        _REAPER_SCRIPT,
        "--",
        project,
        str(expires_at),
        reaper_name,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"failed to start sandbox reaper: {proc.stderr.strip()}")


def _run_sandbox_check(runtime: str, sandbox_id: str) -> int:
    from infra2_sdk import _testkit_fragment as parts

    project = _sandbox_project(sandbox_id)
    values = _read_sandbox_env(runtime, sandbox_id)
    if values is None:
        print(f"sandbox {sandbox_id!r} ({project}) is not running", file=sys.stderr)
        return 1
    containers = _sandbox_containers(runtime, project=project)
    app_container = next(
        (
            str(c.get("Id") or "")
            for c in containers
            if (c.get("State") or {}).get("Running")
            and ((c.get("Config") or {}).get("Labels") or {}).get(_COMPOSE_SERVICE_LABEL) == "app"
        ),
        "",
    )
    if not app_container:
        print(f"sandbox {sandbox_id!r} ({project}) has no running app container", file=sys.stderr)
        return 1

    env_file_vars: dict[str, str] = {}
    cat_proc = subprocess.run(
        [runtime, "exec", app_container, "cat", str(parts.APP_ENV_FILE)],
        capture_output=True,
        text=True,
        check=False,
    )
    if cat_proc.returncode == 0 and cat_proc.stdout.strip():
        for line in cat_proc.stdout.splitlines():
            name, sep, val = line.strip().partition("=")
            if sep and not name.startswith("#"):
                raw = val.strip()
                if len(raw) > 1 and raw[0] == raw[-1] and raw[0] in "'\"":
                    raw = raw[1:-1]
                env_file_vars[name.strip()] = raw

    frag_inputs = {
        **env_file_vars,
        **{
            k: v
            for k, v in values.items()
            if (k.startswith("TESTKIT_") and k.endswith("_PORT")) or k == "TESTKIT_PUBLIC_HOST"
        },
    }
    frag_env = parts.variables(_STANDINS, frag_inputs)
    check_env = {
        k: v
        for k, v in frag_env.items()
        if k.startswith("TESTKIT_")
        and k.endswith("_URL")
        or k in {"PREFECT_API_URL", "LLM_BASE_URL", "LLM_API_KEY"}
    }
    if "TESTKIT_PREFECT_URL" not in check_env and "PREFECT_API_URL" in frag_env:
        check_env["TESTKIT_PREFECT_URL"] = frag_env["PREFECT_API_URL"]

    forwards: list[dict[str, object]] = []
    if _is_loopback_host(values.get("TESTKIT_PUBLIC_HOST", "127.0.0.1")):
        forward_targets = (
            ("TESTKIT_APP_PORT", "127.0.0.1", 8000),
            ("TESTKIT_WEB_PORT", "web", 3000),
            ("TESTKIT_S3_PORT", "s3", 9000),
            ("TESTKIT_OTLP_PORT", "otlp", 4318),
            ("TESTKIT_OTLP_SIGNALS_PORT", "otlp-signals", 4319),
            ("TESTKIT_OPENPANEL_PORT", "openpanel", 4400),
            ("TESTKIT_LLM_PORT", "llm", 8081),
            ("TESTKIT_OAUTH_PORT", "oauth", 8085),
            ("TESTKIT_MAIL_PORT", "mail", 8025),
            ("TESTKIT_PREFECT_PORT", "prefect", 4200),
        )
        for key, host, target_port in forward_targets:
            raw_port = values.get(key, "").strip()
            if raw_port.isdigit():
                forwards.append({"listen_port": int(raw_port), "host": host, "port": target_port})

    ca_pem = ""
    if not _is_loopback_host(values.get("TESTKIT_PUBLIC_HOST", "127.0.0.1")):
        tls_container = next(
            (
                str(c.get("Id") or "")
                for c in containers
                if (c.get("State") or {}).get("Running")
                and ((c.get("Config") or {}).get("Labels") or {}).get(_COMPOSE_SERVICE_LABEL)
                == "tls"
            ),
            "",
        )
        if tls_container:
            for _ in range(30):
                ca_proc = subprocess.run(
                    [
                        runtime,
                        "exec",
                        tls_container,
                        "cat",
                        "/data/caddy/pki/authorities/local/root.crt",
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if ca_proc.returncode == 0 and "BEGIN CERTIFICATE" in ca_proc.stdout:
                    ca_pem = ca_proc.stdout
                    break
                time.sleep(0.5)

    base_url = values.get("APP_PUBLIC_URL") or "http://127.0.0.1:8000"
    payload = json.dumps(
        {"base_url": base_url, "env": check_env, "forwards": forwards, "ca_pem": ca_pem}
    )
    proc = subprocess.run(
        [runtime, "exec", app_container, "python", "-c", _SANDBOX_CHECK_RUNNER, payload],
        check=False,
    )
    return proc.returncode


def _resolve_git_ref(ref: str, project: str, prepare: str | None) -> tuple[str, Path, Path]:
    sha_proc = subprocess.run(
        ["git", "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if sha_proc.returncode != 0:
        raise ValueError(f"cannot resolve git ref {ref!r}: {sha_proc.stderr.strip()}")
    commit_sha = sha_proc.stdout.strip()
    root_proc = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
    )
    if root_proc.returncode != 0:
        raise ValueError(f"not inside a git repository: {root_proc.stderr.strip()}")
    prefix_proc = subprocess.run(
        ["git", "rev-parse", "--show-prefix"],
        capture_output=True,
        text=True,
        check=False,
    )
    if prefix_proc.returncode != 0:
        raise ValueError(f"cannot determine git prefix: {prefix_proc.stderr.strip()}")
    git_root = Path(root_proc.stdout.strip())
    subdir_prefix = prefix_proc.stdout.strip()
    archive_dir = Path(tempfile.mkdtemp(prefix=f"{project}-src-"))
    try:
        arch = subprocess.Popen(
            ["git", "-C", str(git_root), "archive", "--format=tar", commit_sha],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert arch.stdout is not None
        extract = subprocess.run(
            ["tar", "-x", "-C", str(archive_dir)],
            stdin=arch.stdout,
            capture_output=True,
            text=True,
            check=False,
        )
        arch.stdout.close()
        arch_stderr = arch.stderr.read().decode("utf-8", errors="replace") if arch.stderr else ""
        arch_rc = arch.wait()
        if arch_rc != 0 or extract.returncode != 0:
            raise RuntimeError(f"git archive failed: {arch_stderr} {extract.stderr}".strip())
        if prepare:
            prep = subprocess.run(["sh", "-ec", prepare], cwd=archive_dir, check=False)
            if prep.returncode != 0:
                raise RuntimeError(f"--prepare exited {prep.returncode}")
    except Exception:
        shutil.rmtree(archive_dir, ignore_errors=True)
        raise
    return commit_sha, archive_dir, (archive_dir / subdir_prefix if subdir_prefix else archive_dir)


def _format_env(values: Mapping[str, str], *, as_json: bool) -> str:
    if as_json:
        return json.dumps(dict(sorted(values.items())), indent=2)
    return "\n".join(f"{key}={values[key]}" for key in sorted(values))


def _handle_sandbox(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    runtime = _runtime()
    action = args.sandbox_command
    if action == "list":
        items = _list_sandboxes(runtime)
        if args.json:
            print(json.dumps(items, indent=2))
        else:
            for item in items:
                state = "expired" if item["expired"] else "active"
                print(
                    f"{item['id']} project={item['project']} state={state} "
                    f"containers={item['running']}/{item['containers']} "
                    f"volumes={item['volumes']} expires_at={item['expires_at']}"
                )
        return 0
    if action == "reap":
        now = int(time.time()) if args.now is None else args.now
        reaped: list[str] = []
        for item in _list_sandboxes(runtime, now=now):
            if args.all or item["expired"]:
                _destroy_sandbox_project(runtime, item["project"])
                reaped.append(item["id"])
        if args.json:
            print(json.dumps({"reaped": reaped}, indent=2))
        else:
            for sandbox_id in reaped:
                print(sandbox_id)
        return 0

    try:
        sandbox_id = _resolve_sandbox_id(args.id)
    except ValueError as exc:
        parser.error(str(exc))
    project = _sandbox_project(sandbox_id)

    if action == "down":
        _destroy_sandbox_project(runtime, project)
        return 0
    if action == "check":
        return _run_sandbox_check(runtime, sandbox_id)
    if action == "env":
        values = _read_sandbox_env(runtime, sandbox_id)
        if values is None:
            print(f"sandbox {sandbox_id!r} ({project}) is not running", file=sys.stderr)
            return 1
        print(_format_env(values, as_json=args.json))
        return 0

    # action == "up"
    try:
        ttl_seconds = _parse_ttl(args.ttl)
    except ValueError as exc:
        parser.error(str(exc))
    bind_host = (args.bind_host or os.environ.get("TESTKIT_BIND_HOST", "") or "127.0.0.1").strip()
    default_public_host = (
        "127.0.0.1"
        if bind_host == "0.0.0.0"
        else ("::1" if bind_host in {"::", "[::]"} else bind_host)
    )
    public_host = (
        args.public_host or os.environ.get("TESTKIT_PUBLIC_HOST", "") or default_public_host
    ).strip()
    if not public_host or any(
        ch.isspace() or ord(ch) < 32 or ch in "{}$;\"'\\" for ch in public_host
    ):
        parser.error(f"invalid --public-host {public_host!r}")

    commit_sha = ""
    archive_dir: Path | None = None
    work_cwd = Path.cwd().resolve()
    if args.ref:
        try:
            commit_sha, archive_dir, work_cwd = _resolve_git_ref(args.ref, project, args.prepare)
        except (ValueError, RuntimeError) as exc:
            print(f"sandbox up: {exc}", file=sys.stderr)
            return 1

    try:
        explicit_files = list(args.file)
        names = list(args.names)
        auto_whole_stack = (
            not explicit_files and not names and (work_cwd / "compose.yaml").is_file()
        )
        use_build = bool(args.build or auto_whole_stack)
        if explicit_files:
            resolved_files = [
                str(Path(path) if Path(path).is_absolute() else (work_cwd / path))
                for path in explicit_files
            ]
            file_args = [item for path in resolved_files for item in ("--file", path)]
            services = names
            raw_profiles = (
                list(args.profile)
                if args.profile
                else [
                    p.strip()
                    for p in (
                        os.environ.get("COMPOSE_PROFILES", "")
                        or _read_dotenv_value(work_cwd / ".env", "COMPOSE_PROFILES")
                    ).split(",")
                    if p.strip()
                ]
            )
            profiles = list(dict.fromkeys(raw_profiles))
        elif auto_whole_stack:
            file_args = ["--file", str(work_cwd / "compose.yaml")]
            services = []
            raw_profiles = (
                list(args.profile)
                if args.profile
                else [
                    p.strip()
                    for p in (
                        os.environ.get("COMPOSE_PROFILES", "")
                        or _read_dotenv_value(work_cwd / ".env", "COMPOSE_PROFILES")
                    ).split(",")
                    if p.strip()
                ]
            )
            profiles = list(dict.fromkeys(raw_profiles))
        else:
            if not names:
                names = ["postgres", "redis", "s3", "otlp"]
            invalid = [name for name in names if name not in _STANDINS]
            if invalid:
                parser.error(f"invalid stand-in name(s): {', '.join(invalid)}")
            file_args = ["--file", str(_compose_file())]
            services = []
            profiles = list(dict.fromkeys(args.profile))
            for name in names:
                services.extend(["otlp", "otlp-signals"] if name == "otlp" else [name])
                if name in _PROFILES and name not in profiles:
                    profiles.append(name)
        profile_args = [item for name in profiles for item in ("--profile", name)]

        existing_ports = _extract_published_ports(_sandbox_containers(runtime, project=project))
        ports: dict[str, str] = {}
        need_alloc: list[str] = []
        for key in _SANDBOX_PORT_KEYS:
            env_name = f"TESTKIT_{key}_PORT"
            preset = os.environ.get(env_name, "").strip() or existing_ports.get(env_name, "")
            if preset:
                ports[key] = preset
            else:
                need_alloc.append(key)
        for key, port in zip(
            need_alloc, _allocate_free_ports(bind_host, len(need_alloc)), strict=True
        ):
            ports[key] = str(port)

        url_host = _format_url_host(public_host)
        non_loopback = not _is_loopback_host(public_host)
        raw_cors: list[str] = list(args.cors_origin)
        if env_cors := os.environ.get("TESTKIT_CORS_ORIGINS", "").strip():
            raw_cors.append(env_cors)
        if public_host not in {"127.0.0.1", "localhost"}:
            raw_cors.append(f"http://{url_host}:*")
        if non_loopback:
            raw_cors.append(f"https://{url_host}:*")
        cors_origins = _sanitize_cors_origins(raw_cors)

        app_public_url = (
            f"https://{url_host}:{ports['TLS']}"
            if non_loopback
            else f"http://{url_host}:{ports['APP']}"
        )
        oauth_public_endpoint = f"http://{url_host}:{ports['OAUTH']}"

        run_env = dict(os.environ)
        run_env.update(
            {
                "ENVIRONMENT": "sandbox",
                "COMPOSE_PROJECT_NAME": project,
                "COMPOSE_PROFILES": ",".join(profiles),
                "TESTKIT_BIND_HOST": bind_host,
                "TESTKIT_PUBLIC_HOST": public_host,
                "S3_PUBLIC_ENDPOINT": f"http://{url_host}:{ports['S3']}",
                "NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT": f"http://{url_host}:{ports['OTLP']}",
                "NEXT_PUBLIC_DEPLOYMENT_ENVIRONMENT": "sandbox",
                "OPENPANEL_ENVIRONMENT": "sandbox",
                "APP_PUBLIC_URL": app_public_url,
                "OAUTH_PUBLIC_ENDPOINT": oauth_public_endpoint,
                "TESTKIT_CORS_ORIGINS": ",".join(cors_origins),
            }
        )
        run_env.setdefault("CANARY_TODO_IMAGE", f"{project}-canary-todo")
        if commit_sha:
            run_env["GIT_COMMIT_SHA"] = commit_sha
        for key, port in ports.items():
            run_env[f"TESTKIT_{key}_PORT"] = port

        config_cmd = [
            runtime,
            "compose",
            "--project-name",
            project,
            *file_args,
            *profile_args,
            "config",
            "--format",
            "json",
        ]
        cfg_proc = subprocess.run(
            config_cmd, cwd=work_cwd, env=run_env, capture_output=True, text=True, check=False
        )
        if cfg_proc.returncode != 0:
            sys.stderr.write(cfg_proc.stderr)
            return cfg_proc.returncode
        config_data = json.loads(cfg_proc.stdout)
        cfg_services = config_data.get("services") or {}

        now = int(time.time())
        expires_at = now + ttl_seconds
        labels: dict[str, str] = {
            _SANDBOX_ID_LABEL: sandbox_id,
            _SANDBOX_CREATED_LABEL: str(now),
            _SANDBOX_EXPIRES_LABEL: str(expires_at),
            _SANDBOX_PUBLIC_HOST_LABEL: public_host,
        }
        if commit_sha:
            labels[_SANDBOX_COMMIT_LABEL] = commit_sha
        override_services: dict[str, Any] = {}
        port_overrides: dict[str, list[dict[str, Any]]] = {}
        for svc_name, svc_cfg in cfg_services.items():
            svc_override: dict[str, Any] = {"labels": labels}
            svc_env: dict[str, str] = {}
            if commit_sha and isinstance(svc_cfg, Mapping) and svc_cfg.get("build"):
                svc_override["build"] = {"args": {"GIT_COMMIT_SHA": commit_sha}}
            if commit_sha and svc_name in {"app", "worker", "reminders"}:
                svc_env["GIT_COMMIT_SHA"] = commit_sha
            if svc_name == "dev":
                svc_env["ENVIRONMENT"] = "sandbox"
                svc_env["S3_PUBLIC_ENDPOINT"] = run_env["S3_PUBLIC_ENDPOINT"]
            elif svc_name == "app":
                svc_env["APP_PUBLIC_URL"] = app_public_url
                svc_env["OAUTH_PUBLIC_ENDPOINT"] = oauth_public_endpoint
                if non_loopback:
                    svc_env["OPENPANEL_SCRIPT_URL"] = (
                        f"http://{url_host}:{ports['OPENPANEL']}/op1.js"
                    )
                    svc_env["NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT"] = (
                        f"http://{url_host}:{ports['OTLP']}"
                    )
                    existing_fai = str(
                        ((svc_cfg or {}).get("environment") or {}).get("FORWARDED_ALLOW_IPS") or ""
                    )
                    fai_items = [x.strip() for x in existing_fai.split(",") if x.strip()]
                    if "tls" not in fai_items:
                        fai_items.append("tls")
                    svc_env["FORWARDED_ALLOW_IPS"] = ",".join(fai_items)
            elif svc_name == "web" and non_loopback:
                existing_fai = str(
                    ((svc_cfg or {}).get("environment") or {}).get("FORWARDED_ALLOW_IPS") or ""
                )
                fai_items = [x.strip() for x in existing_fai.split(",") if x.strip()]
                if "tls" not in fai_items:
                    fai_items.append("tls")
                svc_env["FORWARDED_ALLOW_IPS"] = ",".join(fai_items)
            elif svc_name == "otlp" and cors_origins:
                orig_otel = str(
                    ((svc_cfg or {}).get("environment") or {}).get("TESTKIT_OTELCOL") or ""
                )
                if orig_otel and "allowed_origins:" in orig_otel:
                    updated_otel = re.sub(
                        r'(?m)^(?P<indent>\s*)-\s*"http://localhost:\*"',
                        lambda m: (
                            m.group(0)
                            + "\n"
                            + "\n".join(
                                f"{m.group('indent')}- {json.dumps(o)}" for o in cors_origins
                            )
                        ),
                        orig_otel,
                        count=1,
                    )
                    svc_env["TESTKIT_OTELCOL"] = updated_otel
            if svc_env:
                svc_override["environment"] = svc_env
            if bind_host != "127.0.0.1":
                raw_ports = (svc_cfg or {}).get("ports") or []
                rewritten: list[dict[str, Any]] = []
                for entry in raw_ports:
                    if not isinstance(entry, Mapping):
                        continue
                    target = entry.get("target")
                    protocol = str(entry.get("protocol") or "tcp").lower()
                    published = str(entry.get("published") or "")
                    env_key = (
                        _SANDBOX_SERVICE_PORT_MAP.get((svc_name, f"{target}/tcp"))
                        if protocol == "tcp"
                        else None
                    )
                    if env_key and env_key in run_env:
                        published = run_env[env_key]
                    rewritten.append(
                        {
                            "host_ip": bind_host.strip("[]"),
                            "published": published,
                            "target": target,
                            "protocol": protocol,
                        }
                    )
                if rewritten:
                    port_overrides[svc_name] = rewritten
            override_services[svc_name] = svc_override

        if non_loopback and ("app" in cfg_services or "web" in cfg_services):
            upstream = "web:3000" if "web" in cfg_services else "app:8000"
            dep_svc = "web" if "web" in cfg_services else "app"
            caddy_host = public_host.strip("[]")
            tls_port_int = int(ports["TLS"])
            caddy_addr = f"https://{url_host}:{tls_port_int}"
            caddyfile = (
                f"{caddy_addr} {{\n"
                "  tls internal\n"
                f"  reverse_proxy {upstream} {{\n"
                "    header_up Host {http.request.hostport}\n"
                "    header_up X-Forwarded-Proto https\n"
                "  }\n"
                "}\n"
            )
            tls_svc: dict[str, Any] = {
                "image": _CADDY_IMAGE,
                "labels": labels,
                "command": [
                    "sh",
                    "-ec",
                    "printf '%s' \"$$SANDBOX_CADDYFILE\" > /tmp/Caddyfile && "
                    "exec caddy run --config /tmp/Caddyfile --adapter caddyfile",
                ],
                "environment": {"SANDBOX_CADDYFILE": caddyfile},
                "depends_on": {dep_svc: {"condition": "service_healthy"}},
            }
            if not _is_ip_literal(caddy_host) and "app" in override_services:
                existing_hosts = list((cfg_services.get("app") or {}).get("extra_hosts") or [])
                mapping = f"{caddy_host}:host-gateway"
                if not any(
                    str(h).startswith((f"{caddy_host}:", f"{caddy_host}=")) for h in existing_hosts
                ):
                    existing_hosts.append(mapping)
                override_services["app"]["extra_hosts"] = existing_hosts
            override_services["tls"] = tls_svc
            port_overrides["tls"] = [
                {
                    "host_ip": bind_host.strip("[]"),
                    "published": ports["TLS"],
                    "target": tls_port_int,
                    "protocol": "tcp",
                }
            ]

        override: dict[str, Any] = {"name": project, "services": override_services}
        vols = {
            name: {"labels": labels}
            for name, cfg in (config_data.get("volumes") or {}).items()
            if not (isinstance(cfg, Mapping) and cfg.get("external"))
        }
        if vols:
            override["volumes"] = vols
        nets = {
            name: {"labels": labels}
            for name, cfg in (config_data.get("networks") or {}).items()
            if not (isinstance(cfg, Mapping) and cfg.get("external"))
        }
        if nets:
            override["networks"] = nets

        override_path = ""
        recordings_path: Path | None = None
        try:
            # Mount when Compose would hand ``llm`` a path of this host, also with `-f` files. It
            # prints "$" as "$$".
            llm = cfg_services.get("llm") or {}
            passed = str((llm.get("environment") or {}).get("TESTKIT_LLM_RECORDINGS") or "")
            recordings = os.environ.get("TESTKIT_LLM_RECORDINGS", "").strip()
            if recordings and passed.replace("$$", "$").strip() == recordings:
                recordings_path = _llm_recordings_override()
            recordings_args = ["--file", str(recordings_path)] if recordings_path else []
            if port_overrides:
                # Emit YAML with `!override` on `ports` so Compose replaces the default 127.0.0.1
                # bindings instead of appending duplicate port mappings. Every scalar uses
                # json.dumps.
                lines = [f"name: {json.dumps(project)}", "services:"]
                for svc_name, svc_override in override_services.items():
                    lines.append(f"  {json.dumps(svc_name)}:")
                    for field, value in svc_override.items():
                        lines.append(f"    {field}: {json.dumps(value)}")
                    if svc_name in port_overrides:
                        lines.append("    ports: !override")
                        for entry in port_overrides[svc_name]:
                            lines.append(f"      - {json.dumps(entry)}")
                for section in ("volumes", "networks"):
                    if section in override:
                        lines.append(f"{section}: {json.dumps(override[section])}")
                suffix = ".yaml"
                payload = "\n".join(lines) + "\n"
            else:
                suffix = ".json"
                payload = json.dumps(override)
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=suffix, prefix=f"{project}-", encoding="utf-8", delete=False
            ) as handle:
                handle.write(payload)
                override_path = handle.name
            up_flags = ["--build"] if use_build else ["--force-recreate"]
            up_cmd = [
                runtime,
                "compose",
                "--project-name",
                project,
                *file_args,
                *recordings_args,
                "--file",
                override_path,
                *profile_args,
                "up",
                "--detach",
                "--wait",
                *up_flags,
                *services,
            ]
            rc = subprocess.run(
                up_cmd, cwd=work_cwd, env=run_env, stdout=sys.stderr, check=False
            ).returncode
            if rc != 0:
                return rc
        finally:
            if override_path:
                Path(override_path).unlink(missing_ok=True)
            if recordings_path is not None:
                recordings_path.unlink(missing_ok=True)

        reaper_expires_at = int(time.time()) + ttl_seconds
        _start_sandbox_reaper(runtime, project, labels, reaper_expires_at)
    finally:
        if archive_dir is not None:
            shutil.rmtree(archive_dir, ignore_errors=True)

    values = _read_sandbox_env(runtime, sandbox_id)
    if values is None:
        print(
            f"sandbox {sandbox_id!r} ({project}) started with no running containers",
            file=sys.stderr,
        )
        return 1
    print(_format_env(values, as_json=args.json))
    return 0


def _main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m infra2_sdk.testkit", description="Stand-ins for the tests of an App."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    up = commands.add_parser("up", help="start the named stand-ins and wait until they are healthy")
    up.add_argument(
        "names", nargs="+", choices=_STANDINS, metavar="NAME", help=", ".join(_STANDINS)
    )
    commands.add_parser("down", help="remove the stand-ins and their data")
    commands.add_parser("compose-file", help="print the path of the compose file")
    for command, text in (
        ("fragment", "print a compose file of the named stand-ins, for a platform's network"),
        ("fragment-env", "print the variables that point at them, as export lines"),
    ):
        printed = commands.add_parser(command, help=text)
        printed.add_argument(
            "names", nargs="+", choices=_STANDINS, metavar="NAME", help=", ".join(_STANDINS)
        )
        printed.add_argument(
            "--env-file",
            type=Path,
            default=None,
            help="what only the App knows (default: /app/testkit.env, when it is there)",
        )
        if command == "fragment":
            printed.add_argument("--network", required=True, help="an existing network")
    serve = commands.add_parser("serve", help="run one receiver (the compose file does this)")
    serve.add_argument("kind", choices=("openpanel", "llm", "otlp", "mail", "oauth"))
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, required=True, help="0 takes a free port")
    serve.add_argument(
        "--http-port",
        type=int,
        default=8025,
        help="HTTP receiver port for mail (0 takes a free port)",
    )
    serve.add_argument("--signals-file", type=Path, default=Path("/data/signals.jsonl"))
    serve.add_argument(
        "--recordings",
        type=Path,
        default=None,
        help="recordings directory for llm (falls back to TESTKIT_LLM_RECORDINGS)",
    )

    sandbox = commands.add_parser(
        "sandbox", help="manage ephemeral isolated stand-in sandboxes with TTL labels"
    )
    sb_sub = sandbox.add_subparsers(dest="sandbox_command", required=True)
    sb_up = sb_sub.add_parser("up", help="start an isolated sandbox with free ports and TTL")
    sb_up.add_argument("names", nargs="*", help="stand-ins (default: postgres redis s3 otlp)")
    sb_up.add_argument("--id", default=None, help="sandbox slug (default: derived from cwd)")
    sb_up.add_argument("--ttl", default="2h", help="time-to-live (e.g. 90m, 2h, 7200)")
    sb_up.add_argument("--bind-host", default=None, help="host IP to bind (default: 127.0.0.1)")
    sb_up.add_argument(
        "--public-host", default=None, help="host used in printed URLs (default: bind host)"
    )
    sb_up.add_argument(
        "--cors-origin",
        action="append",
        default=[],
        help="extra browser origin (exact or <scheme>://<host>:*, repeatable)",
    )
    sb_up.add_argument(
        "-f", "--file", action="append", default=[], help="custom compose file (repeatable)"
    )
    sb_up.add_argument(
        "--profile", action="append", default=[], help="compose profile to enable (repeatable)"
    )
    sb_up.add_argument(
        "--ref", default=None, help="git commit/ref to archive and run instead of the working tree"
    )
    sb_up.add_argument(
        "--prepare",
        default=None,
        help="shell command run inside the archived repo root before compose build (with --ref)",
    )
    sb_up.add_argument("--build", action="store_true", help="build services instead of recreating")
    sb_up.add_argument("--json", action="store_true", help="print resolved env as JSON")

    sb_check = sb_sub.add_parser(
        "check", help="run /app/check.py (or health probes) inside the sandbox app container"
    )
    sb_check.add_argument("--id", default=None, help="sandbox slug (default: derived from cwd)")

    sb_env = sb_sub.add_parser("env", help="print resolved env for a running sandbox")
    sb_env.add_argument("--id", default=None, help="sandbox slug (default: derived from cwd)")
    sb_env.add_argument("--json", action="store_true", help="print resolved env as JSON")

    sb_list = sb_sub.add_parser("list", help="list labeled sandboxes")
    sb_list.add_argument("--json", action="store_true", help="print sandboxes as JSON")

    sb_down = sb_sub.add_parser("down", help="destroy one sandbox by ID (containers/nets/volumes)")
    sb_down.add_argument("--id", default=None, help="sandbox slug (default: derived from cwd)")

    sb_reap = sb_sub.add_parser("reap", help="destroy expired sandboxes by TTL label")
    sb_reap.add_argument("--now", type=int, default=None, help="override current unix timestamp")
    sb_reap.add_argument("--all", action="store_true", help="destroy all labeled sandboxes")
    sb_reap.add_argument("--json", action="store_true", help="print reaped IDs as JSON")

    args = parser.parse_args(argv)

    if args.command == "serve":
        try:
            _serve(
                args.kind,
                args.host,
                args.port,
                args.signals_file,
                args.recordings,
                http_port=args.http_port,
            )
        except ValueError as exc:
            parser.error(str(exc))
    elif args.command == "compose-file":
        print(_compose_file())
    elif args.command in ("fragment", "fragment-env"):
        return _print_fragment(parser, args)
    elif args.command == "down":
        # A service of a profile is removed only when its profile is named.
        profiles = [item for name in _PROFILES for item in ("--profile", name)]
        return _compose(*profiles, "down", "--volumes")
    elif args.command == "sandbox":
        return _handle_sandbox(parser, args)
    else:
        # `otlp-signals` depends on the collector: its health is the health of both.
        services: list[str] = []
        for name in args.names:
            services += ["otlp", "otlp-signals"] if name == "otlp" else [name]
        override_path = _llm_recordings_override() if "llm" in args.names else None
        try:
            # New containers: the receivers start empty and the collector truncates its file, so
            # no check passes on what an earlier run sent. PostgreSQL, Redis and S3 keep their data.
            extra_files = (override_path,) if override_path is not None else ()
            return _compose(
                "up", "--detach", "--wait", "--force-recreate", *services, extra_files=extra_files
            )
        finally:
            if override_path is not None:
                override_path.unlink(missing_ok=True)
    return 0


def _print_fragment(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    from infra2_sdk import _testkit_fragment as parts  # needs PyYAML: not the receivers' image

    path = args.env_file or parts.APP_ENV_FILE
    try:
        env = parts.read_env_file(path) if args.env_file or path.is_file() else {}
        if not env:
            print(f"no {path}: the stand-ins run with their defaults", file=sys.stderr)
        if args.command == "fragment":
            text = parts.fragment(args.names, args.network, env)
        else:
            text = parts.export_lines(parts.variables(args.names, env))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(text, end="")
    return 0


def _env_port(env: Mapping[str, str], name: str, default: int) -> str:
    return env.get(f"TESTKIT_{name}_PORT", "").strip() or str(default)


def standin_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return the default settings for the host-exposed stand-ins, overridden by ``environ``.

    Pass an empty mapping (``{}``) for pure defaults ignoring ``os.environ``.
    """
    env = os.environ if environ is None else environ
    public_host = env.get("TESTKIT_PUBLIC_HOST", "").strip() or "127.0.0.1"
    s3_endpoint = f"http://127.0.0.1:{_env_port(env, 'S3', 29000)}"
    s3_public_endpoint = f"http://{_format_url_host(public_host)}:{_env_port(env, 'S3', 29000)}"
    values: dict[str, str] = {
        "ENVIRONMENT": "local_test",
        "DATABASE_URL": (
            f"postgresql://testkit:testkit-postgres@127.0.0.1:"
            f"{_env_port(env, 'POSTGRES', 25432)}/testkit"
        ),
        "REDIS_URL": f"redis://:testkit-redis@127.0.0.1:{_env_port(env, 'REDIS', 26379)}/0",
        "S3_ENDPOINT": s3_endpoint,
        "S3_PUBLIC_ENDPOINT": s3_public_endpoint,
        "S3_BUCKET": "testkit",
        "S3_ACCESS_KEY": "testkit-s3",
        "S3_SECRET_KEY": "testkit-s3-secret",
        "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{_env_port(env, 'OTLP', 24318)}",
        "OPENPANEL_API_URL": f"http://127.0.0.1:{_env_port(env, 'OPENPANEL', 24400)}",
        "OPENPANEL_CLIENT_ID": env.get("TESTKIT_OPENPANEL_CLIENT_ID", "").strip()
        or "testkit-client",
        "LLM_PROVIDER": "openai-compatible",
        "LLM_BASE_URL": f"http://127.0.0.1:{_env_port(env, 'LLM', 28081)}/v1",
        "LLM_API_KEY": env.get("TESTKIT_LLM_API_KEY", "").strip() or "testkit-llm-key",
        "LLM_LARGE_MODEL": "testkit",
        "LLM_SMALL_MODEL": "testkit",
        "PREFECT_API_URL": f"http://127.0.0.1:{_env_port(env, 'PREFECT', 24200)}/api",
    }
    for key in list(values):
        if override := env.get(key, "").strip():
            values[key] = override
    if env.get("S3_ENDPOINT", "").strip() and not env.get("S3_PUBLIC_ENDPOINT", "").strip():
        values["S3_PUBLIC_ENDPOINT"] = values["S3_ENDPOINT"]
    return values


_LIBPQ_OVERRIDE_PARAMS = frozenset({"host", "hostaddr", "port", "service", "user", "password"})


def _require_standin_database_url(url: str, env: Mapping[str, str]) -> SplitResult:
    parsed = urlsplit(url)
    base_scheme = parsed.scheme.split("+", 1)[0].lower()
    if base_scheme not in {"postgresql", "postgres"} or not parsed.hostname:
        raise ValueError("DATABASE_URL must be a PostgreSQL URL")
    query_keys = {k.lower() for k in parse_qs(parsed.query, keep_blank_values=True)}
    if "dbname" in query_keys:
        raise ValueError("DATABASE_URL must not set the dbname query parameter")
    is_compose_standin = parsed.hostname == "postgres" and parsed.port in (None, 5432)
    is_host_standin = parsed.hostname in {"127.0.0.1", "localhost", "::1"} and parsed.port not in (
        None,
        5432,
    )
    has_override = bool(query_keys & _LIBPQ_OVERRIDE_PARAMS)
    is_standin = (
        parsed.username == "testkit"
        and parsed.password == "testkit-postgres"
        and (is_compose_standin or is_host_standin)
        and not has_override
    )
    allowed = env.get("TESTKIT_ALLOW_EXTERNAL_DB", "").strip().lower() in {"1", "true", "yes"}
    if not is_standin and not allowed:
        location = f"{parsed.hostname}:{parsed.port or 5432}{parsed.path}"
        reason = (
            f"query override {sorted(query_keys & _LIBPQ_OVERRIDE_PARAMS)}"
            if has_override
            else location
        )
        raise RuntimeError(
            f"refusing non-testkit DATABASE_URL ({reason}); "
            "set TESTKIT_ALLOW_EXTERNAL_DB=1 to allow creating and dropping test databases "
            "on this server"
        )
    return parsed


def _close_sdk_pools() -> None:
    storage = sys.modules.get("infra2_sdk.storage")
    if storage is not None:
        storage.Postgres.close_pools()


def _terminate_backends(admin: Any, db_name: str) -> None:
    admin.execute(
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
        "WHERE datname = %s AND pid <> pg_backend_pid()",
        (db_name,),
    )


@contextmanager
def test_database(
    database_url: str | None = None,
    *,
    template: str | None = None,
    migrate: Sequence[str] | Callable[[str], object] | None = None,
    prefix: str = "testkit",
    name: str | None = None,
    environ: Mapping[str, str] | None = None,
    connect_timeout: int = 5,
) -> Iterator[str]:
    """Create an isolated PostgreSQL database (optionally from ``template``), migrate it,
    yield its URL, and drop it ``WITH (FORCE)`` on exit."""
    env = os.environ if environ is None else environ
    base_url = (database_url or env.get("DATABASE_URL") or standin_env(env)["DATABASE_URL"]).strip()
    parsed = _require_standin_database_url(base_url, env)

    import psycopg
    from psycopg import sql

    # Bind at entry so monkeypatching psycopg.connect in a test cannot break teardown (#564).
    connect = psycopg.connect

    admin_dsn = urlunsplit(("postgresql", parsed.netloc, "/postgres", parsed.query, ""))
    clean_prefix = re.sub(r"[^a-z0-9_]", "_", prefix.lower()).strip("_") or "testkit"
    db_name = name or f"{clean_prefix}_{os.getpid()}_{secrets.token_hex(6)}"
    target_url = urlunsplit((parsed.scheme, parsed.netloc, f"/{db_name}", parsed.query, ""))

    # Create is outside the teardown try so DuplicateDatabase never drops a pre-existing DB.
    with connect(admin_dsn, connect_timeout=connect_timeout, autocommit=True) as admin:
        if template is not None:
            tpl_name = urlsplit(template).path.lstrip("/") if "://" in template else template
            if not tpl_name:
                raise ValueError("template database name must not be empty")
            if tpl_name != db_name:
                _close_sdk_pools()
                _terminate_backends(admin, tpl_name)
            admin.execute(
                sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                    sql.Identifier(db_name), sql.Identifier(tpl_name)
                )
            )
        else:
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))

    try:
        if migrate is not None:
            if callable(migrate):
                migrate(target_url)
            else:
                completed = subprocess.run(
                    list(migrate),
                    env={**dict(env), "DATABASE_URL": target_url},
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=180,
                )
                if completed.returncode != 0:
                    output = (completed.stdout + completed.stderr)[-4000:]
                    raise RuntimeError(
                        f"migration command {list(migrate)!r} exited "
                        f"{completed.returncode}:\n{output}"
                    )
            _close_sdk_pools()
            with connect(admin_dsn, connect_timeout=connect_timeout, autocommit=True) as admin:
                _terminate_backends(admin, db_name)
        yield target_url
    finally:
        _close_sdk_pools()
        with connect(admin_dsn, connect_timeout=connect_timeout, autocommit=True) as admin:
            admin.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db_name))
            )


# Prevent pytest from collecting this helper when imported in a test_*.py module.
test_database.__test__ = False  # type: ignore[attr-defined]


def __dir__() -> list[str]:
    return sorted(__all__)


__all__ = ("standin_env", "test_database")


if __name__ == "__main__":
    sys.exit(_main())

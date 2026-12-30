"""Stand-ins for the services that an App talks to, for its tests (docs/testkit.md).

``python -m infra2_sdk.testkit up postgres s3 otlp`` starts them on 127.0.0.1, ``down`` removes
them, and ``compose-file`` prints the file that an App includes in its own compose file.

``serve`` is the receiver of OpenPanel, of the model (delegated to ``infra2_sdk._llm_replay``),
and of the collector's file. The image of the testkit (testkit.Dockerfile) holds this file as
``/testkit.py`` and the compose file runs it as a script, so it imports the standard library only
at top level (``_llm_replay`` also has stdlib-only top-level imports). The receivers keep what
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
import socketserver
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from email import policy as email_policy
from email.parser import BytesParser
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import SplitResult, parse_qs, urlsplit, urlunsplit

_STANDINS = ("postgres", "redis", "s3", "otlp", "openpanel", "llm", "prefect", "mail")
_PROFILES = ("openpanel", "llm", "prefect", "mail")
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
    if kind == "llm":
        from infra2_sdk import _llm_replay

        rec_dir = recordings or (os.environ.get("TESTKIT_LLM_RECORDINGS", "").strip() or None)
        answer = None if rec_dir is not None else os.environ.get("TESTKIT_LLM_ANSWER", "ok")
        api_key = os.environ.get("TESTKIT_LLM_API_KEY", "testkit-llm-key")
        server = _llm_replay.LlmReplayServer(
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

    _local_origin = re.compile(r"^http://(127\.0\.0\.1|localhost)(:\d+)?\Z")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def _cors_origin(self) -> str | None:
            origin = self.headers.get("Origin", "")
            return origin if _local_origin.match(origin) else None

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


def _compose_file() -> Path:
    return Path(__file__).resolve().parent / "data" / "testkit.yaml"


def _compose(*args: str, extra_files: Sequence[Path] = ()) -> int:
    runtime = "docker" if shutil.which("docker") else "podman"
    # One project for each directory: `down` in one repository keeps the stand-ins of another.
    here = Path.cwd().resolve()
    directory = re.sub(r"[^a-z0-9_-]", "-", here.name.lower())
    name = f"infra2-testkit-{directory}-{hashlib.sha256(bytes(here)).hexdigest()[:8]}"
    project = ["--project-name", name, "--file", str(_compose_file())]
    for extra in extra_files:
        project += ["--file", str(extra)]
    return subprocess.run([runtime, "compose", *project, *args], check=False).returncode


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
    serve = commands.add_parser("serve", help="run one receiver (the compose file does this)")
    serve.add_argument("kind", choices=("openpanel", "llm", "otlp", "mail"))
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
    elif args.command == "down":
        # A service of a profile is removed only when its profile is named.
        profiles = [item for name in _PROFILES for item in ("--profile", name)]
        return _compose(*profiles, "down", "--volumes")
    else:
        # `otlp-signals` depends on the collector: its health is the health of both.
        services: list[str] = []
        for name in args.names:
            services += ["otlp", "otlp-signals"] if name == "otlp" else [name]
        override_path: Path | None = None
        raw_rec = os.environ.get("TESTKIT_LLM_RECORDINGS", "").strip()
        try:
            if raw_rec and "llm" in args.names:
                rec_path = Path(raw_rec).expanduser().resolve()
                if not rec_path.is_dir():
                    print(
                        f"TESTKIT_LLM_RECORDINGS directory does not exist: {rec_path}",
                        file=sys.stderr,
                    )
                    return 2
                # `data/testkit.yaml` is published as an OCI artifact and cannot hold host bind
                # mounts; pass a temporary override file with JSON-quoted source path instead.
                source = json.dumps(str(rec_path).replace("$", "$$"))
                with tempfile.NamedTemporaryFile(
                    mode="w", suffix=".yaml", delete=False, encoding="utf-8"
                ) as tmp:
                    override_path = Path(tmp.name)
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


def _env_port(env: Mapping[str, str], name: str, default: int) -> str:
    return env.get(f"TESTKIT_{name}_PORT", "").strip() or str(default)


def standin_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return the default settings for the host-exposed stand-ins, overridden by ``environ``.

    Pass an empty mapping (``{}``) for pure defaults ignoring ``os.environ``.
    """
    env = os.environ if environ is None else environ
    s3_endpoint = f"http://127.0.0.1:{_env_port(env, 'S3', 29000)}"
    values: dict[str, str] = {
        "ENVIRONMENT": "local_test",
        "DATABASE_URL": (
            f"postgresql://testkit:testkit-postgres@127.0.0.1:"
            f"{_env_port(env, 'POSTGRES', 25432)}/testkit"
        ),
        "REDIS_URL": f"redis://:testkit-redis@127.0.0.1:{_env_port(env, 'REDIS', 26379)}/0",
        "S3_ENDPOINT": s3_endpoint,
        "S3_PUBLIC_ENDPOINT": s3_endpoint,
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

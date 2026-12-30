"""The two examples of the README Quick start run, as an App would run them."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import psycopg
import pytest

ROOT = Path(__file__).resolve().parents[1]


def _examples() -> list[str]:
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    return re.findall(r"```python\n(.*?)```", text, flags=re.S)


def _run(code: str, driver: str, tmp_path: Path, **env: str) -> subprocess.CompletedProcess[str]:
    """Run ``driver`` next to the example saved as ``example.py``, without an OTLP endpoint."""
    (tmp_path / "example.py").write_text(code, encoding="utf-8")
    (tmp_path / "driver.py").write_text(driver, encoding="utf-8")
    base = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("OTEL_") and k not in {"DATABASE_URL", "PRICES_URL"}
    }
    path = os.pathsep.join([str(tmp_path), str(ROOT / "src")])
    return subprocess.run(
        [sys.executable, "driver.py"],
        cwd=tmp_path,
        env={**base, **env, "PYTHONPATH": path},
        capture_output=True,
        text=True,
        timeout=60,
    )


def _result(done: subprocess.CompletedProcess[str]) -> str:
    lines = [line for line in done.stdout.splitlines() if line.startswith("RESULT ")]
    assert lines, done.stdout[-500:] + done.stderr[-500:]
    return lines[-1].removeprefix("RESULT ")


def test_the_http_app_names_a_missing_variable_and_a_failed_database(tmp_path: Path) -> None:
    app = _examples()[0]
    missing = _run(app, "import example\n", tmp_path)
    assert missing.returncode == 1
    assert "orders-api: missing 1 variable(s): DATABASE_URL" in missing.stderr

    driver = (
        "from fastapi.testclient import TestClient\n"
        "import example\n"
        "with TestClient(example.app) as client:\n"
        "    answer = client.get('/health')\n"
        "body = answer.json()\n"
        "reason = body['reasons'][0].split(':')[0]\n"
        "leaked = 'pw-secret-77' in answer.text or '127.0.0.1' in answer.text\n"
        "print('RESULT', answer.status_code, body['status'], reason, leaked)\n"
    )
    url = "postgresql://orders:pw-secret-77@127.0.0.1:1/orders"
    down = _run(app, driver, tmp_path, DATABASE_URL=url)
    assert down.returncode == 0, down.stderr[-500:]
    assert _result(down) == "200 degraded postgres False"


def _with_search_path(db_url: str, schema: str) -> str:
    parts = urlsplit(db_url)
    params = parse_qsl(parts.query, keep_blank_values=True)
    updated: list[tuple[str, str]] = []
    found = False
    for key, value in params:
        if key == "options":
            merged = f"{value} -c search_path={schema}".strip()
            updated.append((key, merged))
            found = True
        else:
            updated.append((key, value))
    if not found:
        updated.append(("options", f"-c search_path={schema}"))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(updated), parts.fragment))


def test_storage_doc_example_runs(tmp_path: Path) -> None:
    """`docs/storage.md` `Postgres.async_session()` example compiles and runs live (#505)."""
    text = (ROOT / "docs/storage.md").read_text(encoding="utf-8")
    blocks = re.findall(r"```python\n(.*?)```", text, flags=re.S)
    assert len(blocks) >= 1, "expected runnable python example in docs/storage.md"
    block = next(b for b in blocks if "async_session" in b)
    compile_driver = (
        "import inspect, example\n"
        "assert inspect.iscoroutinefunction(example.create_and_fetch_item)\n"
        "print('RESULT', 'ok')\n"
    )
    compiled = _run(
        block,
        compile_driver,
        tmp_path,
        DATABASE_URL="postgresql://u:p@127.0.0.1:1/db",
    )
    assert compiled.returncode == 0, compiled.stderr[-500:]
    assert _result(compiled) == "ok"

    db_url = os.environ.get("DATABASE_URL", "").strip()
    if not db_url:
        pytest.skip("DATABASE_URL not set")

    schema = f"doc_storage_{uuid.uuid4().hex[:8]}"
    scoped_url = _with_search_path(db_url, schema)
    with psycopg.connect(db_url, autocommit=True) as conn:
        conn.execute(f"CREATE SCHEMA {schema}")
        conn.execute(f"CREATE TABLE {schema}.items (id SERIAL PRIMARY KEY, title TEXT NOT NULL)")
    try:
        live_driver = (
            "import asyncio, json, example\n"
            "async def _main() -> list[object]:\n"
            "    try:\n"
            "        return list(await example.create_and_fetch_item('milk'))\n"
            "    finally:\n"
            "        await example.Postgres.aclose_engines()\n"
            "print('RESULT', json.dumps(asyncio.run(_main())))\n"
        )
        done = _run(block, live_driver, tmp_path, DATABASE_URL=scoped_url)
        assert done.returncode == 0, done.stderr[-500:]
        assert json.loads(_result(done)) == [1, "milk"]
    finally:
        with psycopg.connect(db_url, autocommit=True) as conn:
            conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")


def test_jobs_doc_example_runs(tmp_path: Path) -> None:
    """`docs/jobs.md` example returns a `PrefectClient` and delivers an in-process job."""
    text = (ROOT / "docs/jobs.md").read_text(encoding="utf-8")
    blocks = re.findall(r"```python\n(.*?)```", text, flags=re.S)
    assert len(blocks) >= 1, "expected runnable python example in docs/jobs.md"
    driver = (
        "from prefect.client.orchestration import PrefectClient\n"
        "import example\n"
        "assert isinstance(example.prefect_client, PrefectClient)\n"
        "assert str(example.prefect_client.api_url).rstrip('/') == 'http://127.0.0.1:4200/api'\n"
        "assert example.received == [{'order_id': '42'}]\n"
        "print('RESULT', 'ok')\n"
    )
    done = _run(
        blocks[0],
        driver,
        tmp_path,
        PREFECT_API_URL="http://127.0.0.1:4200/api",
        JOBS_QUEUE="orders",
    )
    assert done.returncode == 0, done.stderr[-500:]
    assert _result(done) == "ok"


def test_notify_doc_example_runs(tmp_path: Path) -> None:
    """`docs/notify.md` example builds an `apprise.Apprise` client and sends a JSON webhook."""
    text = (ROOT / "docs/notify.md").read_text(encoding="utf-8")
    blocks = re.findall(r"```python\n(.*?)```", text, flags=re.S)
    assert len(blocks) >= 1, "expected runnable python example in docs/notify.md"
    captured: list[dict[str, object]] = []

    class _Receiver(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            captured.append(json.loads(raw.decode("utf-8")))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *_a: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Receiver)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        driver = (
            "import apprise, example\n"
            "assert isinstance(example.apprise_client, apprise.Apprise)\n"
            "assert len(example.apprise_client) == 1\n"
            "print('RESULT', 'ok')\n"
        )
        done = _run(
            blocks[0],
            driver,
            tmp_path,
            NOTIFY_URLS=f"webhook=json://127.0.0.1:{server.server_port}/received",
        )
    finally:
        server.shutdown()
        server.server_close()
    assert done.returncode == 0, done.stderr[-500:]
    assert _result(done) == "ok"
    assert len(captured) == 1
    assert captured[0]["title"] == "Deploy done"
    assert captured[0]["message"] == "Release is healthy"


def test_auth_doc_examples_run_and_declare_metadata(tmp_path: Path) -> None:
    """`docs/auth.md` examples compile and expose `Auth.metadata` (#501, #503)."""
    text = (ROOT / "docs/auth.md").read_text(encoding="utf-8")
    assert "CREATE TABLE" not in text
    assert "api_keys=" not in text
    blocks = re.findall(r"```python\n(.*?)```", text, flags=re.S)
    assert len(blocks) >= 3, "expected public, metadata, and api_key examples in docs/auth.md"
    metadata_block = next(b for b in blocks if "Auth.metadata" in b)
    driver = (
        "import example\n"
        "tables = list(example.metadata.tables)\n"
        "assert tables == ['users', 'api_keys', 'oauth_accounts'], tables\n"
        "assert 'avatar_key' in example.metadata.tables['users'].columns\n"
        "print('RESULT', ','.join(tables))\n"
    )
    done = _run(
        metadata_block,
        driver,
        tmp_path,
        DATABASE_URL="postgresql://u:p@127.0.0.1:1/db",
        REDIS_URL="redis://:p@127.0.0.1:1/0",
    )
    assert done.returncode == 0, done.stderr[-500:]
    assert _result(done) == "users,api_keys,oauth_accounts"


def test_the_worker_reads_its_url_and_finishes(tmp_path: Path) -> None:
    class _Prices(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = json.dumps({"AAPL": 1}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_a: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Prices)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/prices"
        done = _run(
            _examples()[1],
            "import example\nprint('RESULT', example.prices)\n",
            tmp_path,
            PRICES_URL=url,
        )
    finally:
        server.shutdown()
        server.server_close()
    assert done.returncode == 0, done.stderr[-500:]
    assert _result(done) == "{'AAPL': 1}"

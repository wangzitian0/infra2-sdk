"""The two examples of the README Quick start run, as an App would run them."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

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


def test_storage_doc_example_compiles(tmp_path: Path) -> None:
    """`docs/storage.md` `Postgres.async_session()` example imports and exposes coroutine (#505)."""
    text = (ROOT / "docs/storage.md").read_text(encoding="utf-8")
    blocks = re.findall(r"```python\n(.*?)```", text, flags=re.S)
    assert blocks, "expected runnable python example in docs/storage.md"
    block = next(b for b in blocks if "async_session" in b)
    driver = (
        "import inspect, example\n"
        "assert inspect.iscoroutinefunction(example.create_and_fetch_item)\n"
        "print('RESULT', 'ok')\n"
    )
    done = _run(
        block,
        driver,
        tmp_path,
        DATABASE_URL="postgresql://u:p@127.0.0.1:1/db",
    )
    assert done.returncode == 0, done.stderr[-500:]
    assert _result(done) == "ok"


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

"""Tests for ``infra2_sdk.testkit`` Python API and pytest database fixtures (#519)."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

import psycopg
import pytest

from infra2_sdk.testkit import standin_env, test_database

_MIGRATE_SQL = (
    "import os, psycopg; "
    "c = psycopg.connect(os.environ['DATABASE_URL'], autocommit=True); "
    "c.execute('CREATE TABLE items (id SERIAL PRIMARY KEY, value TEXT NOT NULL)'); "
    "c.close()"
)


@pytest.fixture(scope="session")
def _pg_standin() -> str:
    return _require_postgres_standin()


@pytest.fixture(scope="session")
def testkit_migration_command(_pg_standin: str) -> tuple[str, ...]:
    return (sys.executable, "-c", _MIGRATE_SQL)


def _require_postgres_standin() -> str:
    url = standin_env()["DATABASE_URL"]
    parsed = urlsplit(url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 5432
    try:
        with socket.create_connection((host, port), timeout=1.0):
            return url
    except OSError as exc:
        if os.environ.get("DATABASE_URL"):
            pytest.fail(f"configured Postgres stand-in is unreachable ({host}:{port}): {exc}")
        pytest.skip(f"no local Postgres stand-in on {host}:{port}; CI runs this test")


def test_standin_env_defaults_and_environment_overrides() -> None:
    defaults = standin_env({})
    assert defaults["ENVIRONMENT"] == "local_test"
    assert (
        defaults["DATABASE_URL"] == "postgresql://testkit:testkit-postgres@127.0.0.1:25432/testkit"
    )
    assert defaults["REDIS_URL"] == "redis://:testkit-redis@127.0.0.1:26379/0"
    assert defaults["S3_ENDPOINT"] == defaults["S3_PUBLIC_ENDPOINT"] == "http://127.0.0.1:29000"
    assert defaults["PREFECT_API_URL"] == "http://127.0.0.1:24200/api"

    overridden = standin_env(
        {
            "TESTKIT_POSTGRES_PORT": "55432",
            "S3_ENDPOINT": "http://127.0.0.1:39000",
            "PREFECT_API_URL": "http://127.0.0.1:34200/api",
        }
    )
    assert overridden["DATABASE_URL"].endswith("@127.0.0.1:55432/testkit")
    assert overridden["S3_ENDPOINT"] == "http://127.0.0.1:39000"
    assert overridden["S3_PUBLIC_ENDPOINT"] == "http://127.0.0.1:39000"
    assert overridden["PREFECT_API_URL"] == "http://127.0.0.1:34200/api"


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://postgres:secret-pw@127.0.0.1:5432/app",
        "postgresql://app:secret-pw@db.example.test:5432/prod",
        "postgresql://testkit:testkit-postgres@127.0.0.1:25432/testkit?host=prod.example.test&port=5432",
        "postgresql://testkit:testkit-postgres@127.0.0.1:25432/testkit?hostaddr=10.0.0.5",
        "postgresql://testkit:testkit-postgres@127.0.0.1:25432/testkit?service=prod&password=secret-pw",
    ],
)
def test_non_standin_database_url_is_refused_and_names_allow_variable(
    url: str, tmp_path: Path
) -> None:
    with (
        pytest.raises(RuntimeError, match="TESTKIT_ALLOW_EXTERNAL_DB") as exc_info,
        test_database(url, environ={}),
    ):
        pass
    assert "secret-pw" not in str(exc_info.value)

    probe = tmp_path / "test_refuse.py"
    probe.write_text(
        "def test_fixture_refuses(migrated_database):\n    assert migrated_database\n",
        encoding="utf-8",
    )
    env = {k: v for k, v in os.environ.items() if k not in {"TESTKIT_ALLOW_EXTERNAL_DB"}} | {
        "DATABASE_URL": url
    }
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", str(probe), "-q", "--tb=line"],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )
    assert proc.returncode != 0
    combined = proc.stdout + proc.stderr
    assert "TESTKIT_ALLOW_EXTERNAL_DB" in combined
    error_lines = [line for line in combined.splitlines() if "refusing non-testkit" in line]
    assert error_lines, combined
    assert all("secret-pw" not in line for line in error_lines), error_lines


def test_dbname_query_parameter_is_rejected_even_when_allowed() -> None:
    url = "postgresql://testkit:testkit-postgres@127.0.0.1:25432/testkit?dbname=other"
    with (
        pytest.raises(ValueError, match="dbname"),
        test_database(url, environ={"TESTKIT_ALLOW_EXTERNAL_DB": "1"}),
    ):
        pass


def test_first_test_writes_rows_into_its_empty_migrated_database(
    _pg_standin: str, database: str, migrated_database: str
) -> None:
    tpl_name = urlsplit(migrated_database).path.lstrip("/")
    with psycopg.connect(database, autocommit=True) as conn:
        active = conn.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = %s",
            (tpl_name,),
        ).fetchone()
        assert active == (0,), active
        assert conn.execute("SELECT value FROM items").fetchall() == []
        conn.execute("INSERT INTO items (value) VALUES ('alpha')")
        assert [r[0] for r in conn.execute("SELECT value FROM items").fetchall()] == ["alpha"]


def test_second_test_sees_an_empty_migrated_database(_pg_standin: str, database: str) -> None:
    with psycopg.connect(database, autocommit=True) as conn:
        assert conn.execute("SELECT value FROM items").fetchall() == []
        conn.execute("INSERT INTO items (value) VALUES ('beta')")
        assert [r[0] for r in conn.execute("SELECT value FROM items").fetchall()] == ["beta"]


def test_concurrent_clones_and_force_drop_with_active_session(
    _pg_standin: str, migrated_database: str
) -> None:
    def clone_once(index: int) -> str:
        with test_database(migrated_database, template=migrated_database, prefix="conc") as url:
            name = urlsplit(url).path.lstrip("/")
            # Keep an active session open when exiting `with` to prove WITH (FORCE) works.
            conn = psycopg.connect(url, autocommit=True)
            conn.execute("INSERT INTO items (value) VALUES (%s)", (f"row-{index}",))
            count = conn.execute("SELECT count(*) FROM items").fetchone()
            assert count == (1,)
            return name

    with ThreadPoolExecutor(max_workers=8) as pool:
        created_names = list(pool.map(clone_once, range(8)))

    assert len(set(created_names)) == 8
    with psycopg.connect(standin_env()["DATABASE_URL"], autocommit=True) as conn:
        remaining = conn.execute(
            "SELECT datname FROM pg_database WHERE datname = ANY(%s)",
            (created_names,),
        ).fetchall()
        assert remaining == [], remaining


def test_database_is_dropped_when_psycopg_connect_is_replaced(
    _pg_standin: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_connect = psycopg.connect

    def _fail(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("replaced psycopg.connect")

    with test_database(_pg_standin, prefix="patched") as url:
        db_name = urlsplit(url).path.lstrip("/")
        monkeypatch.setattr(psycopg, "connect", _fail)

    with real_connect(_pg_standin, autocommit=True) as conn:
        remaining = conn.execute(
            "SELECT datname FROM pg_database WHERE datname = %s",
            (db_name,),
        ).fetchall()
        assert remaining == [], remaining


def test_live_concurrent_sandboxes_and_ttl_reap(tmp_path: Path) -> None:
    """Two sandboxes run simultaneously with distinct ports; reap removes an expired sandbox
    even after its working directory is deleted while leaving an active sibling running."""
    import json
    import shutil
    import time
    import uuid

    if not shutil.which("docker"):
        pytest.skip("docker not installed")
    probe = subprocess.run(["docker", "info"], capture_output=True, check=False, timeout=10)
    if probe.returncode != 0:
        pytest.skip("docker daemon unavailable")

    cli = [sys.executable, "-m", "infra2_sdk.testkit", "sandbox"]
    suffix = uuid.uuid4().hex[:6]
    id_a = f"t-a-{suffix}"
    id_b = f"t-b-{suffix}"
    dir_a = tmp_path / "sbx-a"
    dir_b = tmp_path / "sbx-b"
    dir_a.mkdir()
    dir_b.mkdir()
    try:
        up_a = subprocess.run(
            [*cli, "up", "postgres", "redis", "--id", id_a, "--ttl", "5m", "--json"],
            cwd=dir_a,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert up_a.returncode == 0, up_a.stderr
        env_a = json.loads(up_a.stdout)

        up_b = subprocess.run(
            [*cli, "up", "postgres", "redis", "--id", id_b, "--ttl", "2h", "--json"],
            cwd=dir_b,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert up_b.returncode == 0, up_b.stderr
        env_b = json.loads(up_b.stdout)

        assert env_a["ENVIRONMENT"] == "sandbox"
        assert env_b["ENVIRONMENT"] == "sandbox"
        assert env_a["TESTKIT_POSTGRES_PORT"] != env_b["TESTKIT_POSTGRES_PORT"]
        assert env_a["TESTKIT_REDIS_PORT"] != env_b["TESTKIT_REDIS_PORT"]
        assert env_a["COMPOSE_PROJECT_NAME"] != env_b["COMPOSE_PROJECT_NAME"]

        with psycopg.connect(env_a["DATABASE_URL"], autocommit=True) as conn_a:
            assert conn_a.execute("SELECT 1").fetchone() == (1,)
        with psycopg.connect(env_b["DATABASE_URL"], autocommit=True) as conn_b:
            assert conn_b.execute("SELECT 1").fetchone() == (1,)

        # Delete sandbox A's working directory and reap it by TTL label only.
        shutil.rmtree(dir_a)
        reap_now = int(env_a["SANDBOX_EXPIRES_AT"]) + 1
        assert reap_now < int(env_b["SANDBOX_EXPIRES_AT"])
        reaped = subprocess.run(
            [*cli, "reap", "--now", str(reap_now), "--json"],
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )
        assert id_a in json.loads(reaped.stdout)["reaped"]
        assert id_b not in json.loads(reaped.stdout)["reaped"]

        # Sandbox A containers and labeled volumes must be gone; sandbox B stays healthy.
        cids_a = subprocess.run(
            [
                "docker",
                "ps",
                "-aq",
                "--filter",
                f"label=com.docker.compose.project={env_a['COMPOSE_PROJECT_NAME']}",
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        vols_a = subprocess.run(
            [
                "docker",
                "volume",
                "ls",
                "-q",
                "--filter",
                f"label=com.docker.compose.project={env_a['COMPOSE_PROJECT_NAME']}",
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        assert cids_a == ""
        assert vols_a == ""

        with psycopg.connect(env_b["DATABASE_URL"], autocommit=True) as conn_b:
            assert conn_b.execute("SELECT 1").fetchone() == (1,)
        assert int(env_b["SANDBOX_EXPIRES_AT"]) > int(time.time()) + 3600
    finally:
        for sid in (id_a, id_b):
            subprocess.run([*cli, "down", "--id", sid], check=False, timeout=60)


def test_live_sandbox_auto_reaper_cleans_up_without_reap(tmp_path: Path) -> None:
    """A sandbox reaper container removes containers, volumes, and networks after TTL."""
    import json
    import shutil
    import time
    import uuid

    if not shutil.which("docker"):
        pytest.skip("docker not installed")
    probe = subprocess.run(["docker", "info"], capture_output=True, check=False, timeout=10)
    if probe.returncode != 0:
        pytest.skip("docker daemon unavailable")

    cli = [sys.executable, "-m", "infra2_sdk.testkit", "sandbox"]
    sbx_id = f"reap-{uuid.uuid4().hex[:6]}"
    try:
        up = subprocess.run(
            [*cli, "up", "redis", "--id", sbx_id, "--ttl", "5s", "--json"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert up.returncode == 0, up.stderr
        assert json.loads(up.stdout)["SANDBOX_ID"] == sbx_id

        deadline = time.monotonic() + 45.0
        while time.monotonic() < deadline:
            leftovers = [
                subprocess.run(
                    ["docker", *args, "--filter", f"label=com.infra2_sdk.sandbox.id={sbx_id}"],
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.strip()
                for args in (["ps", "-aq"], ["volume", "ls", "-q"], ["network", "ls", "-q"])
            ]
            if not any(leftovers):
                return
            time.sleep(1.0)
        raise AssertionError(f"sandbox {sbx_id} leftovers after TTL: {leftovers}")
    finally:
        subprocess.run([*cli, "down", "--id", sbx_id], check=False, timeout=60)

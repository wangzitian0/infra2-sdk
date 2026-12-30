"""Black-box tests for `infra2_sdk.jobs`."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import prefect
import prefect.client.orchestration as pf_orch
import prefect.runner as pf_runner
import prefect.runtime.flow_run as pf_runtime_fr
import pytest
from prefect.exceptions import ObjectNotFound

from infra2_sdk.jobs import Jobs, JobSchedule
from infra2_sdk.telemetry import Telemetry


def test_from_env_requires_api_url_and_queue_and_never_falls_back(monkeypatch) -> None:
    monkeypatch.delenv("PREFECT_API_URL", raising=False)
    monkeypatch.delenv("JOBS_QUEUE", raising=False)

    with pytest.raises(ValueError, match="PREFECT_API_URL"):
        Jobs.from_env({})
    with pytest.raises(ValueError, match="JOBS_QUEUE"):
        Jobs.from_env({"PREFECT_API_URL": "http://127.0.0.1:4200/api"})
    with pytest.raises(ValueError, match="PREFECT_API_URL"):
        Jobs.from_env({"JOBS_QUEUE": "orders"})
    with pytest.raises(ValueError, match="PREFECT_API_URL"):
        Jobs(queue="orders")
    with pytest.raises(ValueError, match="JOBS_QUEUE"):
        Jobs(queue="   ", api_url="http://127.0.0.1:4200/api")
    with pytest.raises(ValueError, match="no spaces or slashes"):
        Jobs(queue="orders/prod", api_url="http://127.0.0.1:4200/api")

    jobs = Jobs.from_env({"PREFECT_API_URL": "http://127.0.0.1:4200/api/", "JOBS_QUEUE": "orders"})
    assert jobs.api_url == "http://127.0.0.1:4200/api"
    assert jobs.queue == "orders"
    assert jobs.mode == "prefect"
    assert jobs.queue_deployment_name == "orders-job"
    assert jobs.schedule_deployment_name("nightly") == "orders-sched-nightly"


def test_in_process_runs_handlers_payloads_unknown_kind_and_timeouts() -> None:
    seen: list[tuple[str, dict[str, str]]] = []

    async def handle_ok(payload: dict[str, str]) -> None:
        seen.append(("ok", payload))

    async def handle_slow(_payload: dict[str, str]) -> None:
        await asyncio.sleep(1.0)

    jobs = Jobs.in_process(
        "unit",
        handlers={"ok": handle_ok, "slow": handle_slow},
        timeouts={"slow": 0.05},
    )
    assert jobs.probe().ok is True
    assert jobs.registered() is True

    run_id = jobs.enqueue_sync("ok", {"item": "42"})
    assert run_id and seen == [("ok", {"item": "42"})]

    with pytest.raises(ValueError, match="unknown job kind"):
        jobs.enqueue_sync("missing", {"item": "1"})

    with pytest.raises(TimeoutError, match="timed out"):
        jobs.enqueue_sync("slow", {})

    # After timeout, the slot is free and subsequent jobs run normally.
    jobs.enqueue_sync("ok", {"item": "43"})
    assert seen == [("ok", {"item": "42"}), ("ok", {"item": "43"})]


def test_in_process_queue_and_run_with_at_start_and_no_server() -> None:
    events: list[str] = []

    async def at_start() -> None:
        events.append("start")

    async def handle_work(payload: dict[str, str]) -> None:
        events.append(f"work:{payload['id']}")

    async def handle_stuck(_payload: dict[str, str]) -> None:
        await asyncio.sleep(1.0)

    jobs = Jobs.in_process("q-run")
    jobs.enqueue_sync("work", {"id": "1"})
    jobs.enqueue_sync("unknown", {"id": "2"})
    jobs.enqueue_sync("stuck", {"id": "3"})
    jobs.enqueue_sync("work", {"id": "4"})

    jobs.run(
        {"work": handle_work, "stuck": handle_stuck},
        at_start=at_start,
        timeouts={"stuck": 0.05},
    )
    # at_start runs first; unknown and timed-out runs fail without blocking subsequent jobs.
    assert events == ["start", "work:1", "work:4"]


def test_sync_handler_timeout_fails_promptly_and_frees_slot(
    capsys: pytest.CaptureFixture[str],
) -> None:
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    observed: dict[str, Any] = {}
    events: list[str] = []
    logger = logging.getLogger("test.jobs.sync")

    def handle_blocking(payload: dict[str, str]) -> None:
        observed["thread_is_main"] = threading.current_thread() is threading.main_thread()
        observed["thread_daemon"] = threading.current_thread().daemon
        observed["payload"] = payload
        logger.warning("sync-blocking-started")
        started.set()
        release.wait(timeout=5.0)
        finished.set()

    def handle_fast(payload: dict[str, str]) -> None:
        events.append(f"fast:{payload['id']}:blocked={not finished.is_set()}")

    jobs = Jobs.in_process("sync-timeout")
    slow_id = jobs.enqueue_sync("blocking", {"job": "slow"})
    jobs.enqueue_sync("fast", {"id": "next"})

    t0 = time.monotonic()
    try:
        with Telemetry.init("sync-timeout-test"):
            jobs.run(
                {"blocking": handle_blocking, "fast": handle_fast},
                timeouts={"blocking": 0.1, "fast": 2.0},
            )
        elapsed = time.monotonic() - t0
    finally:
        release.set()

    assert started.is_set()
    assert elapsed < 1.5, f"sync timeout blocked event loop: {elapsed:.2f}s"
    assert observed["thread_is_main"] is False
    assert observed["thread_daemon"] is True
    assert observed["payload"] == {"job": "slow"}
    # Next job ran immediately while the timed-out sync thread was still blocked.
    assert events == ["fast:next:blocked=True"]

    log_lines = [
        json.loads(line)
        for line in capsys.readouterr().out.splitlines()
        if line.strip().startswith("{")
    ]
    handler_log = next(line for line in log_lines if line["message"] == "sync-blocking-started")
    assert handler_log["kind"] == "blocking"
    assert handler_log["run_id"] == slow_id
    timeout_log = next(line for line in log_lines if "job timed out" in line["message"])
    assert timeout_log["kind"] == "blocking"
    assert timeout_log["run_id"] == slow_id

    # Immediate in-process mode also raises TimeoutError promptly and frees the caller.
    release_immediate = threading.Event()
    finished_immediate = threading.Event()
    immediate_seen: list[str] = []

    def handle_blocking_immediate(_payload: dict[str, str]) -> None:
        release_immediate.wait(timeout=5.0)
        finished_immediate.set()

    def handle_ok_immediate(payload: dict[str, str]) -> None:
        immediate_seen.append(f"{payload['id']}:blocked={not finished_immediate.is_set()}")

    immediate = Jobs.in_process(
        "sync-timeout-immediate",
        handlers={"blocking": handle_blocking_immediate, "ok": handle_ok_immediate},
        timeouts={"blocking": 0.1, "ok": 2.0},
    )
    t1 = time.monotonic()
    try:
        with pytest.raises(TimeoutError, match="timed out"):
            immediate.enqueue_sync("blocking", {})
        assert time.monotonic() - t1 < 1.5
        immediate.enqueue_sync("ok", {"id": "after"})
    finally:
        release_immediate.set()
    assert immediate_seen == ["after:blocked=True"]


def test_sync_handler_within_timeout_completes_and_propagates_errors() -> None:
    seen: list[dict[str, str]] = []

    def handle_ok(payload: dict[str, str]) -> str:
        seen.append(payload)
        return f"done:{payload['item']}"

    def handle_boom(_payload: dict[str, str]) -> None:
        raise RuntimeError("sync boom")

    def handle_returns_coro(payload: dict[str, str]) -> Any:
        async def _inner() -> str:
            await asyncio.sleep(0.5)
            return f"coro:{payload['item']}"

        return _inner()

    immediate = Jobs.in_process(
        "sync-ok-immediate",
        handlers={"ok": handle_ok, "boom": handle_boom, "coro": handle_returns_coro},
        timeouts={"ok": 2.0, "boom": 2.0, "coro": 0.05},
    )
    assert immediate.enqueue_sync("ok", {"item": "7"})

    with pytest.raises(RuntimeError, match="sync boom"):
        immediate.enqueue_sync("boom", {})

    t0 = time.monotonic()
    with pytest.raises(TimeoutError, match="timed out"):
        immediate.enqueue_sync("coro", {"item": "x"})
    assert time.monotonic() - t0 < 0.5
    assert seen == [{"item": "7"}]

    jobs = Jobs.in_process("sync-ok")
    jobs.enqueue_sync("ok", {"item": "8"})
    jobs.run({"ok": handle_ok}, timeouts={"ok": 2.0})
    assert seen == [{"item": "7"}, {"item": "8"}]


def test_async_handler_timeout_and_success_unchanged() -> None:
    seen: list[str] = []

    async def handle_fast(payload: dict[str, str]) -> str:
        await asyncio.sleep(0.01)
        seen.append(payload["id"])
        return "async-ok"

    async def handle_slow(_payload: dict[str, str]) -> None:
        await asyncio.sleep(2.0)

    jobs = Jobs.in_process(
        "async-check",
        handlers={"fast": handle_fast, "slow": handle_slow},
        timeouts={"fast": 1.0, "slow": 0.05},
    )
    assert jobs.enqueue_sync("fast", {"id": "a1"})
    t0 = time.monotonic()
    with pytest.raises(TimeoutError, match="timed out"):
        jobs.enqueue_sync("slow", {})
    assert time.monotonic() - t0 < 0.5
    assert seen == ["a1"]


def test_schedule_validation_and_duplicate_or_missing_handler_rejected() -> None:
    sched = JobSchedule(kind="sweep", cron="0 * * * *", timezone="UTC", payload={"scope": "all"})
    assert sched.kind == "sweep"
    assert sched.payload == {"scope": "all"}

    with pytest.raises(ValueError, match="cron"):
        JobSchedule(kind="sweep", cron="   ")
    with pytest.raises(ValueError, match="max_lateness_seconds"):
        JobSchedule(kind="sweep", cron="0 * * * *", max_lateness_seconds=0)
    with pytest.raises(ValueError):
        JobSchedule(kind="sweep", cron="0 * * * *", timezone="Not/A_Zone")

    jobs = Jobs.in_process("sched-check")
    with pytest.raises(ValueError, match="no handler"):
        jobs.run({}, schedules=(sched,))
    with pytest.raises(ValueError, match="duplicate schedule kind"):
        jobs.run({"sweep": lambda _p: None}, schedules=(sched, sched))


def test_naive_scheduled_time_is_rejected() -> None:
    jobs = Jobs.in_process("tz-check", handlers={"ping": lambda _p: None})
    with pytest.raises(ValueError, match="timezone-aware"):
        jobs.enqueue_sync("ping", {}, at=datetime(2026, 12, 29, 12, 0, 0))


def test_probe_redacts_secrets_and_never_raises(monkeypatch) -> None:
    jobs = Jobs(queue="probe-q", api_url="http://127.0.0.1:4200/api")

    class _FakeResp:
        status = 200

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *_exc: object) -> bool:
            return False

        def getcode(self) -> int:
            return 200

    monkeypatch.setattr("urllib.request.urlopen", lambda _req, timeout=5.0: _FakeResp())
    ok = jobs.probe()
    assert ok.name == "jobs" and ok.ok is True and ok.detail == "http 200"

    def _boom(_req: Any, timeout: float = 5.0) -> Any:
        raise RuntimeError("failed connecting with Bearer sk-secret-token-123456")

    monkeypatch.setattr("urllib.request.urlopen", _boom)
    bad = jobs.probe()
    assert bad.ok is False and "sk-secret-token" not in bad.detail

    def _http_err(_req: Any, timeout: float = 5.0) -> Any:
        raise urllib.error.HTTPError(
            "http://127.0.0.1:4200/api/health", 503, "unavailable", hdrs=None, fp=None
        )

    monkeypatch.setattr("urllib.request.urlopen", _http_err)
    http_bad = jobs.probe()
    assert http_bad.ok is False and "503" in http_bad.detail


def test_two_deployment_isolation_and_concurrent_enqueue(monkeypatch) -> None:
    """100 concurrent enqueue calls create `<queue>-job` once and call
    `create_flow_run_from_deployment` once each, never touching scheduled deployments."""
    state: dict[str, Any] = {
        "deployments": {"job-scheduled/iso-sched-cron": SimpleNamespace(id="dep-sched-1")},
        "create_flow_calls": 0,
        "create_dep_calls": [],
        "create_run_calls": [],
    }

    class _FakeClient:
        def __init__(self, api: str) -> None:
            self.api = api

        async def __aenter__(self) -> _FakeClient:
            return self

        async def __aexit__(self, *_exc: object) -> bool:
            return False

        async def read_deployment_by_name(self, name: str) -> Any:
            await asyncio.sleep(0.002)
            dep = state["deployments"].get(name)
            if dep is None:
                raise ObjectNotFound(Exception(name))
            return dep

        async def create_flow_from_name(self, flow_name: str) -> str:
            state["create_flow_calls"] += 1
            return f"flow-{flow_name}"

        async def create_deployment(
            self, flow_id: str, name: str, schedules: list[Any] | None = None
        ) -> str:
            state["create_dep_calls"].append((flow_id, name, schedules))
            dep_id = f"dep-{name}"
            state["deployments"][f"{flow_id.removeprefix('flow-')}/{name}"] = SimpleNamespace(
                id=dep_id
            )
            return dep_id

        async def create_flow_run_from_deployment(
            self,
            deployment_id: str,
            *,
            name: str,
            parameters: dict[str, Any],
            state: Any = None,
        ) -> Any:
            runs = state_runs()
            run_id = f"run-{len(runs)}"
            runs.append((deployment_id, name, parameters, state))
            return SimpleNamespace(id=run_id)

    def state_runs() -> list[Any]:
        return state["create_run_calls"]

    monkeypatch.setattr(pf_orch, "PrefectClient", _FakeClient)

    async def _run_burst() -> list[str]:
        jobs = Jobs(queue="iso", api_url="http://127.0.0.1:4299/api")
        return await asyncio.gather(*(jobs.enqueue("send", {"i": str(i)}) for i in range(100)))

    run_ids = asyncio.run(_run_burst())
    assert len(run_ids) == 100
    assert state["create_flow_calls"] == 1
    assert state["create_dep_calls"] == [("flow-job", "iso-job", [])]
    assert len(state["create_run_calls"]) == 100
    assert all(call[0] == "dep-iso-job" for call in state["create_run_calls"])
    # Existing scheduled deployment was untouched.
    assert "job-scheduled/iso-sched-cron" in state["deployments"]


def test_worker_stale_cleanup_late_run_skip_and_concurrent_cancel(monkeypatch) -> None:
    """Exercise `Jobs.run()` end-to-end against stubbed Prefect client & runner."""
    added: list[dict[str, Any]] = []
    deleted: list[str] = []
    cancelled: list[str] = []
    handled: list[tuple[str, dict[str, str]]] = []
    started_flag: list[bool] = []
    active = [f"fr-{i}" for i in range(5)]

    class _FakeProcessManager:
        def flow_run_ids(self) -> list[str]:
            return list(active)

        def get(self, fid: str) -> object:
            return object() if fid in active else None

    class _FakeCancelManager:
        def __init__(self) -> None:
            self._process_manager = _FakeProcessManager()
            self._client = SimpleNamespace(read_flow_run=self._read)

        async def _read(self, fid: str) -> Any:
            return SimpleNamespace(id=fid)

        async def cancel(self, flow_run: Any, state_msg: str = "") -> None:
            await asyncio.sleep(0.1)
            cancelled.append(flow_run.id)

    class _FakeRunner:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            self._cancellation_manager = _FakeCancelManager()
            self.cancel_elapsed = 0.0

        async def aadd_flow(self, fn: Any, **kwargs: Any) -> str:
            added.append({"fn": fn, **kwargs})
            return f"dep-{kwargs['name']}"

        async def start(self) -> None:
            t0 = time.monotonic()
            await self.cancel_all()  # type: ignore[attr-defined]
            self.cancel_elapsed = time.monotonic() - t0
            assert self.cancel_elapsed < 0.35, f"cancel_all not concurrent: {self.cancel_elapsed}"

    class _FakeClient:
        def __init__(self, api: str) -> None:
            self.api = api

        async def __aenter__(self) -> _FakeClient:
            return self

        async def __aexit__(self, *_exc: object) -> bool:
            return False

        async def read_deployments(self, **_kwargs: Any) -> list[Any]:
            return [
                SimpleNamespace(id="d-keep", name="app-sched-tick"),
                SimpleNamespace(id="d-stale", name="app-sched-removed"),
                SimpleNamespace(id="d-other", name="other-sched-removed"),
            ]

        async def delete_deployment(self, dep_id: str) -> None:
            deleted.append(dep_id)

    def _fake_flow(*, name: str, retries: int = 0, log_prints: bool = False) -> Any:
        def _wrap(fn: Any) -> Any:
            fn.name = name
            fn.retries = retries
            return fn

        return _wrap

    monkeypatch.setattr(prefect, "flow", _fake_flow)
    monkeypatch.setattr(pf_orch, "PrefectClient", _FakeClient)
    monkeypatch.setattr(pf_runner, "Runner", _FakeRunner)

    sched = JobSchedule(kind="tick", cron="* * * * *", timezone="America/New_York")
    jobs = Jobs(queue="app", api_url="http://127.0.0.1:4299/api")
    jobs.run(
        {"tick": lambda p: handled.append(("tick", p))},
        at_start=lambda: started_flag.append(True),
        schedules=(sched,),
    )

    assert started_flag == [True]
    assert deleted == ["d-stale"]
    assert sorted(cancelled) == sorted(active)
    assert [entry["name"] for entry in added] == ["app-job", "app-sched-tick"]
    sched_entry = added[1]
    assert sched_entry["schedule"].cron == "* * * * *"
    assert sched_entry["schedule"].timezone == "America/New_York"
    assert sched_entry["concurrency_limit"].limit == 1
    assert sched_entry["concurrency_limit"].collision_strategy.name == "CANCEL_NEW"

    # Late scheduled run (> 60s lag on 1-minute cron) is skipped without calling handler.
    late_time = datetime.now(UTC) - timedelta(seconds=120)
    monkeypatch.setattr(pf_runtime_fr, "id", "run-late", raising=False)
    monkeypatch.setattr(pf_runtime_fr, "scheduled_start_time", late_time, raising=False)
    asyncio.run(sched_entry["fn"]("tick", {"from": "late"}))
    assert handled == []

    # On-time scheduled run executes the handler.
    on_time = datetime.now(UTC) - timedelta(seconds=10)
    monkeypatch.setattr(pf_runtime_fr, "id", "run-ontime", raising=False)
    monkeypatch.setattr(pf_runtime_fr, "scheduled_start_time", on_time, raising=False)
    asyncio.run(sched_entry["fn"]("tick", {"from": "ontime"}))
    assert handled == [("tick", {"from": "ontime"})]


def test_import_jobs_sets_no_prefect_at_import_time() -> None:
    code = (
        "import sys\n"
        "import infra2_sdk.jobs\n"
        "assert 'prefect' not in sys.modules, 'prefect loaded at import time'\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env={**os.environ},
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_cancel_all_before_aenter_is_safe(monkeypatch) -> None:
    """Calling cancel_all before Runner.__aenter__ sets _cancellation_manager must not crash."""

    class _BareRunner:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def aadd_flow(self, fn: Any, **_kwargs: Any) -> str:
            return "dep-bare"

        async def start(self) -> None:
            await self.cancel_all()  # type: ignore[attr-defined]

    class _NoopClient:
        def __init__(self, api: str) -> None:
            self.api = api

        async def __aenter__(self) -> _NoopClient:
            return self

        async def __aexit__(self, *_exc: object) -> bool:
            return False

        async def read_deployments(self, **_kwargs: Any) -> list[Any]:
            return []

    monkeypatch.setattr(prefect, "flow", lambda **_kw: lambda fn: fn)
    monkeypatch.setattr(pf_orch, "PrefectClient", _NoopClient)
    monkeypatch.setattr(pf_runner, "Runner", _BareRunner)

    Jobs(queue="bare", api_url="http://127.0.0.1:4299/api").run({"noop": lambda _p: None})


# ---------------------------------------------------------------------------
# Live Prefect 3.9.9 integration tests (gated on PREFECT_TEST_API_URL)
# ---------------------------------------------------------------------------

_LIVE_PREFECT_URL = os.environ.get("PREFECT_TEST_API_URL", "").strip().rstrip("/")
_skip_no_live_prefect = pytest.mark.skipif(
    not _LIVE_PREFECT_URL,
    reason="PREFECT_TEST_API_URL not set",
)


def _wait_until(predicate: Any, *, timeout: float = 60.0, interval: float = 0.25) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def _start_worker(
    tmp_path: Path,
    api_url: str,
    queue: str,
    body: str,
) -> subprocess.Popen[str]:
    script = tmp_path / f"worker_{uuid.uuid4().hex[:8]}.py"
    script.write_text(body, encoding="utf-8")
    env = {
        **os.environ,
        "DO_NOT_TRACK": "1",
        "PREFECT_API_URL": api_url,
        "JOBS_QUEUE": queue,
        "PREFECT_HOME": str(tmp_path / f"prefect_home_{uuid.uuid4().hex[:6]}"),
    }
    return subprocess.Popen(
        [sys.executable, str(script)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def _stop_worker(proc: subprocess.Popen[str], *, timeout: float = 30.0) -> tuple[int, float, str]:
    t0 = time.monotonic()
    if proc.poll() is None:
        proc.send_signal(signal.SIGTERM)
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate(timeout=10)
        return -9, time.monotonic() - t0, out or ""
    return proc.returncode, time.monotonic() - t0, out or ""


async def _read_flow_run_state(api_url: str, run_id: str) -> str:
    async with pf_orch.PrefectClient(api=api_url) as client:
        fr = await client.read_flow_run(uuid.UUID(run_id))
        return str(fr.state.type.value if fr.state and fr.state.type else "")


async def _read_deployment(api_url: str, full_name: str) -> Any:
    async with pf_orch.PrefectClient(api=api_url) as client:
        return await client.read_deployment_by_name(full_name)


@_skip_no_live_prefect
def test_live_prefect_enqueue_before_worker_starts_runs(tmp_path: Path) -> None:
    queue = f"live-early-{uuid.uuid4().hex[:8]}"
    marker_dir = tmp_path / "markers"
    marker_dir.mkdir()
    jobs = Jobs(queue=queue, api_url=_LIVE_PREFECT_URL)
    assert jobs.probe().ok is True

    run_id = asyncio.run(jobs.enqueue("work", {"token": "before-worker"}))
    assert run_id

    proc = _start_worker(
        tmp_path,
        _LIVE_PREFECT_URL,
        queue,
        f"""
from pathlib import Path
from infra2_sdk.jobs import Jobs

MARKER_DIR = Path({str(marker_dir)!r})

async def handle_work(payload: dict[str, str]) -> None:
    (MARKER_DIR / payload["token"]).write_text("done", encoding="utf-8")

if __name__ == "__main__":
    Jobs.from_env().run({{"work": handle_work}}, query_seconds=0.5)
""",
    )
    try:
        assert _wait_until(lambda: (marker_dir / "before-worker").is_file(), timeout=60.0), (
            "job queued before worker start did not run"
        )
        assert _wait_until(
            lambda: asyncio.run(_read_flow_run_state(_LIVE_PREFECT_URL, run_id)) == "COMPLETED",
            timeout=30.0,
        )
    finally:
        _rc, _elapsed, out = _stop_worker(proc)
        if not (marker_dir / "before-worker").is_file():
            pytest.fail(f"worker output:\n{out}")


@_skip_no_live_prefect
def test_live_prefect_concurrent_enqueue_keeps_schedule(tmp_path: Path) -> None:
    queue = f"live-burst-{uuid.uuid4().hex[:8]}"
    sched_name = f"job-scheduled/{queue}-sched-cronjob"
    jobs = Jobs(queue=queue, api_url=_LIVE_PREFECT_URL)

    proc = _start_worker(
        tmp_path,
        _LIVE_PREFECT_URL,
        queue,
        """
from infra2_sdk.jobs import Jobs, JobSchedule

async def handle_noop(payload: dict[str, str]) -> None:
    return None

if __name__ == "__main__":
    Jobs.from_env().run(
        {"noop": handle_noop, "cronjob": handle_noop},
        schedules=(JobSchedule(kind="cronjob", cron="*/5 * * * *", timezone="UTC"),),
        query_seconds=2.0,
    )
""",
    )
    try:

        def _sched_exists() -> bool:
            try:
                dep = asyncio.run(_read_deployment(_LIVE_PREFECT_URL, sched_name))
                return bool(dep.schedules)
            except Exception:  # noqa: BLE001
                return False

        assert _wait_until(_sched_exists, timeout=60.0), "scheduled deployment not registered"

        async def _burst() -> list[str]:
            return await asyncio.gather(*(jobs.enqueue("noop", {"i": str(i)}) for i in range(100)))

        run_ids = asyncio.run(_burst())
        assert len(run_ids) == 100 and all(run_ids)

        dep_after = asyncio.run(_read_deployment(_LIVE_PREFECT_URL, sched_name))
        assert len(dep_after.schedules) == 1
        assert dep_after.schedules[0].active is True
        assert dep_after.schedules[0].schedule.cron == "*/5 * * * *"
    finally:
        _stop_worker(proc)


@_skip_no_live_prefect
def test_live_prefect_timeout_frees_slot(tmp_path: Path) -> None:
    queue = f"live-to-{uuid.uuid4().hex[:8]}"
    marker_dir = tmp_path / "markers"
    marker_dir.mkdir()
    jobs = Jobs(queue=queue, api_url=_LIVE_PREFECT_URL)

    proc = _start_worker(
        tmp_path,
        _LIVE_PREFECT_URL,
        queue,
        f"""
import asyncio
from pathlib import Path
from infra2_sdk.jobs import Jobs

MARKER_DIR = Path({str(marker_dir)!r})

async def handle_slow(payload: dict[str, str]) -> None:
    (MARKER_DIR / "slow-started").write_text("1", encoding="utf-8")
    await asyncio.sleep(30.0)

async def handle_fast(payload: dict[str, str]) -> None:
    (MARKER_DIR / "fast-done").write_text("1", encoding="utf-8")

if __name__ == "__main__":
    Jobs.from_env().run(
        {{"slow": handle_slow, "fast": handle_fast}},
        timeouts={{"slow": 1.0, "fast": 15.0}},
        query_seconds=0.5,
        limit=1,
    )
""",
    )
    try:
        assert _wait_until(jobs.registered, timeout=60.0), "worker queue deployment not ready"
        slow_id = asyncio.run(jobs.enqueue("slow", {}))
        assert _wait_until(lambda: (marker_dir / "slow-started").is_file(), timeout=60.0)
        assert _wait_until(
            lambda: asyncio.run(_read_flow_run_state(_LIVE_PREFECT_URL, slow_id)) == "FAILED",
            timeout=45.0,
        ), "timed-out job did not end FAILED"

        fast_id = asyncio.run(jobs.enqueue("fast", {}))
        assert _wait_until(lambda: (marker_dir / "fast-done").is_file(), timeout=60.0), (
            "slot was not freed after timeout"
        )
        assert _wait_until(
            lambda: asyncio.run(_read_flow_run_state(_LIVE_PREFECT_URL, fast_id)) == "COMPLETED",
            timeout=30.0,
        )
    finally:
        _rc, _elapsed, out = _stop_worker(proc)
        if not (marker_dir / "fast-done").is_file():
            pytest.fail(f"worker output:\n{out}")


@_skip_no_live_prefect
def test_live_prefect_sigterm_five_jobs_and_at_start_recovery(tmp_path: Path) -> None:
    queue = f"live-stop-{uuid.uuid4().hex[:8]}"
    marker_dir = tmp_path / "markers"
    marker_dir.mkdir()
    job_ids = [f"j{i}" for i in range(5)]
    jobs = Jobs(queue=queue, api_url=_LIVE_PREFECT_URL)

    worker_one = _start_worker(
        tmp_path,
        _LIVE_PREFECT_URL,
        queue,
        f"""
import asyncio
from pathlib import Path
from infra2_sdk.jobs import Jobs

MARKER_DIR = Path({str(marker_dir)!r})

async def handle_long(payload: dict[str, str]) -> None:
    (MARKER_DIR / f"started-{{payload['id']}}").write_text("1", encoding="utf-8")
    await asyncio.sleep(60.0)

if __name__ == "__main__":
    Jobs.from_env().run({{"long": handle_long}}, query_seconds=0.5, limit=5)
""",
    )
    try:
        assert _wait_until(jobs.registered, timeout=60.0), "worker queue deployment not ready"
        for jid in job_ids:
            asyncio.run(jobs.enqueue("long", {"id": jid}))
        assert _wait_until(
            lambda: all((marker_dir / f"started-{jid}").is_file() for jid in job_ids),
            timeout=60.0,
        ), "not all 5 jobs started"
    finally:
        _rc, elapsed, out = _stop_worker(worker_one, timeout=35.0)

    # Docs bound is 45s stop_grace_period (Prefect kill fallback 30s).
    assert elapsed < 30.0, f"SIGTERM stop took {elapsed:.2f}s (expected < 30s)\n{out}"

    worker_two = _start_worker(
        tmp_path,
        _LIVE_PREFECT_URL,
        queue,
        f"""
from pathlib import Path
from infra2_sdk.jobs import Jobs

MARKER_DIR = Path({str(marker_dir)!r})
EXPECTED = {job_ids!r}

async def at_start() -> None:
    jobs = Jobs.from_env()
    for jid in EXPECTED:
        if not (MARKER_DIR / f"done-{{jid}}").is_file():
            await jobs.enqueue("finish", {{"id": jid}})

async def handle_finish(payload: dict[str, str]) -> None:
    (MARKER_DIR / f"done-{{payload['id']}}").write_text("1", encoding="utf-8")

if __name__ == "__main__":
    Jobs.from_env().run({{"finish": handle_finish}}, at_start=at_start, query_seconds=0.5, limit=5)
""",
    )
    try:
        assert _wait_until(
            lambda: all((marker_dir / f"done-{jid}").is_file() for jid in job_ids),
            timeout=60.0,
        ), "at_start recovery did not complete all 5 jobs"
    finally:
        _rc2, _elapsed2, out2 = _stop_worker(worker_two)
        if not all((marker_dir / f"done-{jid}").is_file() for jid in job_ids):
            pytest.fail(f"recovery worker output:\n{out2}")

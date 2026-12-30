"""Black-box tests for `infra2_sdk.jobs`."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from contextlib import contextmanager, suppress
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
from prefect.states import Scheduled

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


def test_in_process_sync_handler_stopiteration_fails_cleanly_and_redacts(
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake_bearer = "sk-stopiter-secret-123456"
    seen: list[str] = []

    def handle_empty_iter(_payload: dict[str, str]) -> None:
        next(iter([]))

    def handle_secret_stopiter(_payload: dict[str, str]) -> None:
        raise StopIteration(f"failed auth Bearer {fake_bearer}")

    def handle_ok(payload: dict[str, str]) -> None:
        seen.append(payload["id"])

    immediate = Jobs.in_process(
        "sync-stopiter-immediate",
        handlers={
            "empty": handle_empty_iter,
            "secret": handle_secret_stopiter,
            "ok": handle_ok,
        },
        timeouts={"empty": 2.0, "secret": 2.0, "ok": 2.0},
    )

    with caplog.at_level(logging.ERROR, logger="infra2_sdk.jobs"):
        t0 = time.monotonic()
        with pytest.raises(RuntimeError) as empty_info:
            immediate.enqueue_sync("empty", {})
        assert time.monotonic() - t0 < 1.0
        assert str(empty_info.value) == "StopIteration"
        assert empty_info.value.__cause__ is None
        assert empty_info.value.__context__ is None
        assert empty_info.value.__suppress_context__ is True

        t1 = time.monotonic()
        with pytest.raises(RuntimeError) as secret_info:
            immediate.enqueue_sync("secret", {})
        assert time.monotonic() - t1 < 1.0
        assert "StopIteration" in str(secret_info.value)
        assert fake_bearer not in str(secret_info.value)
        assert secret_info.value.__cause__ is None
        assert secret_info.value.__context__ is None
        assert secret_info.value.__suppress_context__ is True

        immediate.enqueue_sync("ok", {"id": "after-immediate"})

    joined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert fake_bearer not in joined_logs
    assert "StopIteration" in joined_logs

    queued = Jobs.in_process("sync-stopiter-queued")
    queued.enqueue_sync("empty", {})
    queued.enqueue_sync("secret", {})
    queued.enqueue_sync("ok", {"id": "after-queued"})
    t2 = time.monotonic()
    queued.run(
        {
            "empty": handle_empty_iter,
            "secret": handle_secret_stopiter,
            "ok": handle_ok,
        },
        timeouts={"empty": 2.0, "secret": 2.0, "ok": 2.0},
    )
    assert time.monotonic() - t2 < 1.0
    assert seen == ["after-immediate", "after-queued"]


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


def test_worker_stale_cleanup_late_run_skip_and_concurrent_cancel(
    monkeypatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Exercise `Jobs.run()` end-to-end against stubbed Prefect client & runner."""
    added: list[dict[str, Any]] = []
    deleted: list[str] = []
    deleted_limits: list[str] = []
    state_updates: list[tuple[Any, Any, bool]] = []
    cancelled: list[str] = []
    handled: list[tuple[str, dict[str, str]]] = []
    started_flag: list[bool] = []
    active = [f"fr-{i}" for i in range(5)]
    now = datetime.now(UTC)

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

    tick_dep_id = uuid.uuid5(uuid.NAMESPACE_DNS, "dep-app-sched-tick")

    class _FakeRunner:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            self._cancellation_manager = _FakeCancelManager()
            self.cancel_elapsed = 0.0

        async def aadd_flow(self, fn: Any, **kwargs: Any) -> uuid.UUID:
            added.append({"fn": fn, **kwargs})
            return uuid.uuid5(uuid.NAMESPACE_DNS, f"dep-{kwargs['name']}")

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

        async def delete_global_concurrency_limit_by_name(self, name: str) -> None:
            deleted_limits.append(name)

        async def read_flow_runs(self, *, flow_run_filter: Any = None, **_kwargs: Any) -> list[Any]:
            types = flow_run_filter.state.type.any_
            if any(t.value == "RUNNING" for t in types):
                return [
                    SimpleNamespace(
                        id="orphan-1",
                        deployment_id=tick_dep_id,
                        state=SimpleNamespace(name="Running"),
                    ),
                ]
            if any(t.value == "SCHEDULED" for t in types):
                return [
                    SimpleNamespace(
                        id="stale-1",
                        deployment_id=tick_dep_id,
                        expected_start_time=now - timedelta(seconds=120),
                    ),
                    SimpleNamespace(
                        id="due-1",
                        deployment_id=tick_dep_id,
                        expected_start_time=now - timedelta(seconds=10),
                    ),
                ]
            return []

        async def set_flow_run_state(self, run_id: Any, state: Any, force: bool = False) -> None:
            state_updates.append((run_id, state, force))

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
    with caplog.at_level(logging.WARNING, logger="infra2_sdk.jobs"):
        jobs.run(
            {"tick": lambda p: handled.append(("tick", p))},
            at_start=lambda: started_flag.append(True),
            schedules=(sched,),
        )

    assert started_flag == [True]
    assert deleted == ["d-stale"]
    assert deleted_limits == []
    assert any(
        "scheduled kind has an active run blocking new ticks: "
        "kind=tick run_id=orphan-1 state=Running" in rec.getMessage()
        for rec in caplog.records
    )
    assert [(rid, st.type.value, st.name, force) for rid, st, force in state_updates] == [
        ("stale-1", "CANCELLED", "Skipped", True),
    ]
    assert sorted(cancelled) == sorted(active)
    assert [entry["name"] for entry in added] == ["app-job", "app-sched-tick"]
    sched_entry = added[1]
    assert sched_entry["schedule"].cron == "* * * * *"
    assert sched_entry["schedule"].timezone == "America/New_York"
    assert sched_entry["concurrency_limit"].limit == 1
    assert sched_entry["concurrency_limit"].collision_strategy.name == "CANCEL_NEW"

    # Late scheduled run (> 60s lag on 1-minute cron) returns CANCELLED/Skipped, not COMPLETED.
    late_time = datetime.now(UTC) - timedelta(seconds=120)
    monkeypatch.setattr(pf_runtime_fr, "id", "run-late", raising=False)
    monkeypatch.setattr(pf_runtime_fr, "scheduled_start_time", late_time, raising=False)
    late_state = asyncio.run(sched_entry["fn"]("tick", {"from": "late"}))
    assert late_state is not None
    assert late_state.type.value == "CANCELLED"
    assert late_state.name == "Skipped"
    assert handled == []

    # On-time scheduled run executes the handler.
    on_time = datetime.now(UTC) - timedelta(seconds=10)
    monkeypatch.setattr(pf_runtime_fr, "id", "run-ontime", raising=False)
    monkeypatch.setattr(pf_runtime_fr, "scheduled_start_time", on_time, raising=False)
    ok_state = asyncio.run(sched_entry["fn"]("tick", {"from": "ontime"}))
    assert ok_state is None
    assert handled == [("tick", {"from": "ontime"})]


def test_handler_exception_redaction_in_process_and_plain_error_preserved(
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake_bearer = "sk-secret-token-123456"
    fake_db_secret = "supersecret-pg-pass"

    class _LeakyError(Exception):
        def __init__(self, message: str) -> None:
            super().__init__(message)
            self.raw_response = f"Bearer {fake_bearer}"

    def handle_leaky(_payload: dict[str, str]) -> None:
        raise RuntimeError(
            f"failed auth Bearer {fake_bearer} and "
            f"postgresql://appuser:{fake_db_secret}@db.internal:5432/app"
        )

    def handle_custom(_payload: dict[str, str]) -> None:
        raise _LeakyError(f"upstream failed with Bearer {fake_bearer}")

    def handle_plain(_payload: dict[str, str]) -> None:
        raise ValueError("plain failure detail")

    jobs = Jobs.in_process(
        "redact-unit",
        handlers={
            "leaky": handle_leaky,
            "custom": handle_custom,
            "plain": handle_plain,
        },
    )

    with caplog.at_level(logging.ERROR, logger="infra2_sdk.jobs"):
        with pytest.raises(RuntimeError) as exc_info:
            jobs.enqueue_sync("leaky", {})
        assert fake_bearer not in str(exc_info.value)
        assert fake_db_secret not in str(exc_info.value)
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None
        assert exc_info.value.__suppress_context__ is True
        assert exc_info.value.__dict__ == {}
        assert "postgresql://db.internal:5432/app" in str(exc_info.value)

        with pytest.raises(Exception) as custom_info:
            jobs.enqueue_sync("custom", {})
        assert type(custom_info.value).__name__ == "_LeakyError"
        assert fake_bearer not in str(custom_info.value)
        assert custom_info.value.__dict__ == {}
        assert not hasattr(custom_info.value, "raw_response")
        assert custom_info.value.__suppress_context__ is True

        with pytest.raises(ValueError) as plain_info:
            jobs.enqueue_sync("plain", {})
        assert type(plain_info.value).__name__ == "ValueError"
        assert str(plain_info.value) == "plain failure detail"

    joined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert fake_bearer not in joined_logs
    assert fake_db_secret not in joined_logs
    assert "error_type=ValueError" in joined_logs
    assert "plain failure detail" in joined_logs


def test_irregular_weekday_cron_and_dst_lateness_via_public_api(monkeypatch) -> None:
    """Weekday cron `0 9 * * 1-5` uses a 24h interval (not 72h), and DST avoids 1h drift."""
    added: list[dict[str, Any]] = []
    handled: list[str] = []
    fixed_now = {"value": datetime(2026, 12, 24, 9, 0, tzinfo=UTC)}

    class _FakeDateTime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            val = fixed_now["value"]
            return val.astimezone(tz) if tz is not None else val.replace(tzinfo=None)

    class _FakeRunner:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def aadd_flow(self, fn: Any, **kwargs: Any) -> uuid.UUID:
            added.append({"fn": fn, **kwargs})
            return uuid.uuid5(uuid.NAMESPACE_DNS, f"dep-{kwargs['name']}")

        async def start(self) -> None:
            return None

    class _NoopClient:
        def __init__(self, api: str) -> None:
            self.api = api

        async def __aenter__(self) -> _NoopClient:
            return self

        async def __aexit__(self, *_exc: object) -> bool:
            return False

        async def read_deployments(self, **_kwargs: Any) -> list[Any]:
            return []

        async def delete_global_concurrency_limit_by_name(self, _name: str) -> None:
            return None

        async def read_flow_runs(self, **_kwargs: Any) -> list[Any]:
            return []

    monkeypatch.setattr(prefect, "flow", lambda **_kw: lambda fn: fn)
    monkeypatch.setattr(pf_orch, "PrefectClient", _NoopClient)
    monkeypatch.setattr(pf_runner, "Runner", _FakeRunner)
    monkeypatch.setattr("infra2_sdk.jobs.datetime", _FakeDateTime)

    weekday = JobSchedule(kind="weekday", cron="0 9 * * 1-5", timezone="UTC")
    dst_daily = JobSchedule(kind="daily_ny", cron="0 9 * * *", timezone="America/New_York")
    Jobs(queue="cronq", api_url="http://127.0.0.1:4299/api").run(
        {
            "weekday": lambda p: handled.append(p["case"]),
            "daily_ny": lambda p: handled.append(p["case"]),
        },
        schedules=(weekday, dst_daily),
    )

    weekday_fn = next(e["fn"] for e in added if e["name"] == "cronq-sched-weekday")
    dst_fn = next(e["fn"] for e in added if e["name"] == "cronq-sched-daily_ny")

    thu_0900 = _FakeDateTime(2026, 12, 24, 9, 0, tzinfo=UTC)
    fri_0900 = _FakeDateTime(2026, 12, 25, 9, 0, tzinfo=UTC)
    monkeypatch.setattr(pf_runtime_fr, "id", "run-cron", raising=False)

    # Thursday 09:00 + 47h -> late (> 24h), skipped as CANCELLED/Skipped
    monkeypatch.setattr(pf_runtime_fr, "scheduled_start_time", thu_0900, raising=False)
    fixed_now["value"] = thu_0900 + timedelta(hours=47)
    st_thu_47 = asyncio.run(weekday_fn("weekday", {"case": "thu-47h"}))
    assert st_thu_47 is not None and st_thu_47.type.value == "CANCELLED"
    assert st_thu_47.name == "Skipped"

    # Friday 09:00 + 25h -> late (> 24h), skipped as CANCELLED/Skipped
    monkeypatch.setattr(pf_runtime_fr, "scheduled_start_time", fri_0900, raising=False)
    fixed_now["value"] = fri_0900 + timedelta(hours=25)
    st_fri_25 = asyncio.run(weekday_fn("weekday", {"case": "fri-25h"}))
    assert st_fri_25 is not None and st_fri_25.type.value == "CANCELLED"
    assert st_fri_25.name == "Skipped"

    # Friday 09:00 + 23h -> within 24h interval, executes handler
    fixed_now["value"] = fri_0900 + timedelta(hours=23)
    st_fri_23 = asyncio.run(weekday_fn("weekday", {"case": "fri-23h"}))
    assert st_fri_23 is None

    # DST spring-forward in America/New_York (2026-03-08 09:00 UTC): 2h late must NOT be late
    spring_utc = _FakeDateTime(2026, 3, 8, 9, 0, tzinfo=UTC)
    monkeypatch.setattr(pf_runtime_fr, "scheduled_start_time", spring_utc, raising=False)
    fixed_now["value"] = spring_utc + timedelta(hours=2)
    st_dst = asyncio.run(dst_fn("daily_ny", {"case": "dst-2h"}))
    assert st_dst is None

    assert handled == ["fri-23h", "dst-2h"]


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
        start_new_session=True,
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


# ---------------------------------------------------------------------------
# Dedicated temp Prefect server tests (#599 & #600)
# ---------------------------------------------------------------------------

_CACHED_PREFECT_IMAGE = (
    "docker.io/prefecthq/prefect@"
    "sha256:cb6874b745d3c61b0bcfd6a1d65c6bf7bd1427aaceea203625ce5923ce8a61f8"
)


def _free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_health(api_url: str, *, timeout: float = 90.0) -> bool:
    def _ok() -> bool:
        try:
            with urllib.request.urlopen(f"{api_url}/health", timeout=2.0) as resp:
                return int(getattr(resp, "status", resp.getcode())) == 200
        except Exception:  # noqa: BLE001
            return False

    return _wait_until(_ok, timeout=timeout, interval=0.5)


class _TempPrefectServer:
    """Ephemeral SQLite Prefect server supporting clean restart on the same PREFECT_HOME/port."""

    def __init__(self, tmp_path: Path) -> None:
        self.prefect_home = tmp_path / "server_prefect_home"
        self.prefect_home.mkdir(parents=True, exist_ok=True)
        self.prefect_home.chmod(0o777)
        self.port = _free_local_port()
        self.api_url = f"http://127.0.0.1:{self.port}/api"
        self.backend = self._detect_backend()
        self._proc: subprocess.Popen[str] | None = None
        self._container = f"infra2-sdk-prefect-test-{uuid.uuid4().hex[:10]}"

    @staticmethod
    def _detect_backend() -> str:
        if shutil.which("prefect"):
            return "cli"
        if shutil.which("podman"):
            probe = subprocess.run(
                ["podman", "image", "exists", _CACHED_PREFECT_IMAGE],
                capture_output=True,
                check=False,
            )
            if probe.returncode == 0:
                return "podman"
        return ""

    def start(self) -> None:
        if self.backend == "cli":
            env = {
                **os.environ,
                "DO_NOT_TRACK": "1",
                "PREFECT_HOME": str(self.prefect_home),
                "PREFECT_SERVER_ANALYTICS_ENABLED": "false",
                "PREFECT_SERVER_API_HOST": "127.0.0.1",
                "PREFECT_SERVER_API_PORT": str(self.port),
                "PREFECT_SERVER_CONCURRENCY_LEASE_STORAGE": (
                    "prefect.server.concurrency.lease_storage.filesystem"
                ),
                "PREFECT_SERVER_SERVICES_REPOSSESSOR_LOOP_SECONDS": "2",
            }
            self._proc = subprocess.Popen(
                ["prefect", "server", "start", "--host", "127.0.0.1", "--port", str(self.port)],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
        elif self.backend == "podman":
            subprocess.run(
                ["podman", "--cgroup-manager=cgroupfs", "rm", "-f", self._container],
                capture_output=True,
                check=False,
            )
            cmd = [
                "podman",
                "--cgroup-manager=cgroupfs",
                "run",
                "-d",
                "--name",
                self._container,
                "-p",
                f"127.0.0.1:{self.port}:4200",
                "-v",
                f"{self.prefect_home}:/prefect-home:Z",
                "-e",
                "PREFECT_HOME=/prefect-home",
                "-e",
                "PREFECT_SERVER_ANALYTICS_ENABLED=false",
                "-e",
                "PREFECT_SERVER_CONCURRENCY_LEASE_STORAGE="
                "prefect.server.concurrency.lease_storage.filesystem",
                "-e",
                "PREFECT_SERVER_SERVICES_REPOSSESSOR_LOOP_SECONDS=2",
                "-e",
                "DO_NOT_TRACK=1",
                _CACHED_PREFECT_IMAGE,
                "prefect",
                "server",
                "start",
                "--host",
                "0.0.0.0",
                "--port",
                "4200",
            ]
            res = subprocess.run(cmd, capture_output=True, text=True, check=False)
            if res.returncode != 0:
                raise RuntimeError(f"failed to start temp prefect container: {res.stderr}")
        else:
            pytest.skip("neither prefect server CLI nor cached podman Prefect image available")

        if not _wait_health(self.api_url, timeout=90.0):
            raise RuntimeError(f"temp Prefect server failed healthcheck at {self.api_url}")

    def stop(self) -> None:
        if self.backend == "cli" and self._proc is not None:
            if self._proc.poll() is None:
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
                    self._proc.wait(timeout=5)
            self._proc = None
        elif self.backend == "podman":
            subprocess.run(
                ["podman", "--cgroup-manager=cgroupfs", "rm", "-f", self._container],
                capture_output=True,
                check=False,
            )

    def restart(self) -> None:
        self.stop()
        self.start()


@contextmanager
def _temp_prefect_server(tmp_path: Path) -> Any:
    server = _TempPrefectServer(tmp_path)
    if not server.backend:
        pytest.skip("neither prefect server CLI nor cached podman Prefect image available")
    try:
        server.start()
        yield server
    finally:
        server.stop()


async def _read_flow_run_full(api_url: str, run_id: str) -> Any:
    async with pf_orch.PrefectClient(api=api_url) as client:
        return await client.read_flow_run(uuid.UUID(run_id))


async def _read_flow_run_logs(api_url: str, run_id: str) -> list[str]:
    from prefect.client.schemas.filters import LogFilter, LogFilterFlowRunId

    async with pf_orch.PrefectClient(api=api_url) as client:
        logs = await client.read_logs(
            log_filter=LogFilter(flow_run_id=LogFilterFlowRunId(any_=[uuid.UUID(run_id)]))
        )
        return [str(entry.message) for entry in logs]


async def _create_scheduled_run(
    api_url: str,
    dep_id: Any,
    *,
    kind: str,
    payload: dict[str, str],
    scheduled_at: datetime,
) -> str:
    async with pf_orch.PrefectClient(api=api_url) as client:
        run = await client.create_flow_run_from_deployment(
            dep_id,
            name=f"{kind}-{uuid.uuid4().hex[:6]}",
            parameters={"kind": kind, "payload": payload},
            state=Scheduled(scheduled_time=scheduled_at.astimezone(UTC)),
        )
        return str(run.id)


def test_live_temp_prefect_redacts_handler_exceptions_and_keeps_plain(tmp_path: Path) -> None:
    fake_bearer = "sk-secret-token-123456"
    fake_db_secret = "supersecret-pg-pass"
    queue = f"live-redact-{uuid.uuid4().hex[:8]}"

    with _temp_prefect_server(tmp_path) as server:
        jobs = Jobs(queue=queue, api_url=server.api_url)
        proc = _start_worker(
            tmp_path,
            server.api_url,
            queue,
            f"""
from infra2_sdk.jobs import Jobs

async def handle_leaky(_payload: dict[str, str]) -> None:
    raise RuntimeError(
        "boom Bearer {fake_bearer} "
        "postgresql://appuser:{fake_db_secret}@db.internal:5432/app"
    )

async def handle_plain(_payload: dict[str, str]) -> None:
    raise ValueError("plain failure detail")

if __name__ == "__main__":
    Jobs.from_env().run({{"leaky": handle_leaky, "plain": handle_plain}}, query_seconds=0.5)
""",
        )
        try:
            assert _wait_until(jobs.registered, timeout=60.0)
            leaky_id = asyncio.run(jobs.enqueue("leaky", {}))
            plain_id = asyncio.run(jobs.enqueue("plain", {}))
            assert _wait_until(
                lambda: (
                    asyncio.run(_read_flow_run_state(server.api_url, leaky_id)) == "FAILED"
                    and asyncio.run(_read_flow_run_state(server.api_url, plain_id)) == "FAILED"
                ),
                timeout=45.0,
            )
            leaky_run = asyncio.run(_read_flow_run_full(server.api_url, leaky_id))
            plain_run = asyncio.run(_read_flow_run_full(server.api_url, plain_id))
            leaky_logs = "\n".join(asyncio.run(_read_flow_run_logs(server.api_url, leaky_id)))
        finally:
            _rc, _elapsed, worker_out = _stop_worker(proc)

        leaky_msg = str(leaky_run.state.message or "")
        plain_msg = str(plain_run.state.message or "")
        for surface_name, text in (
            ("state.message", leaky_msg),
            ("prefect.logs", leaky_logs),
            ("worker.output", worker_out),
        ):
            assert fake_bearer not in text, f"bearer leaked in {surface_name}: {text}"
            assert fake_db_secret not in text, f"db password leaked in {surface_name}: {text}"
        assert "RuntimeError" in leaky_msg
        assert "ValueError" in plain_msg
        assert "plain failure detail" in plain_msg


def _age_persisted_leases(prefect_home: Path) -> list[str]:
    """Expire all filesystem-backed concurrency leases so Repossessor revokes them promptly."""
    lease_dir = prefect_home / "concurrency_leases"
    exp_path = lease_dir / "expirations.json"
    expired_iso = (datetime.now(UTC) - timedelta(seconds=60)).isoformat()
    aged_ids: list[str] = []
    if exp_path.is_file():
        index = json.loads(exp_path.read_text(encoding="utf-8"))
        for lease_id in list(index):
            index[lease_id] = expired_iso
            aged_ids.append(lease_id)
            lease_file = lease_dir / f"{lease_id}.json"
            if lease_file.is_file():
                payload = json.loads(lease_file.read_text(encoding="utf-8"))
                payload["expiration"] = expired_iso
                lease_file.write_text(json.dumps(payload), encoding="utf-8")
        exp_path.write_text(json.dumps(index), encoding="utf-8")
    return aged_ids


def test_live_temp_prefect_sigkill_restart_recovers_scheduled_kind(tmp_path: Path) -> None:
    queue = f"live-sigkill-{uuid.uuid4().hex[:8]}"
    sched_full = f"job-scheduled/{queue}-sched-beat"
    marker_dir = tmp_path / "markers"
    marker_dir.mkdir()

    worker_script = f"""
import asyncio
from pathlib import Path
from infra2_sdk.jobs import Jobs, JobSchedule

MARKER_DIR = Path({str(marker_dir)!r})

async def handle_beat(payload: dict[str, str]) -> None:
    tag = payload.get("tag", "cron")
    (MARKER_DIR / f"started-{{tag}}").write_text("1", encoding="utf-8")
    if payload.get("sleep") == "1":
        await asyncio.sleep(60.0)
    (MARKER_DIR / f"done-{{tag}}").write_text("1", encoding="utf-8")

if __name__ == "__main__":
    Jobs.from_env().run(
        {{"beat": handle_beat}},
        schedules=(
            JobSchedule(
                kind="beat",
                cron="* * * * *",
                timezone="UTC",
                max_lateness_seconds=30.0,
            ),
        ),
        query_seconds=0.5,
    )
"""

    with _temp_prefect_server(tmp_path) as server:
        worker_one = _start_worker(tmp_path, server.api_url, queue, worker_script)
        dep_id: Any = None
        orphan_id = ""
        try:

            def _sched_ready() -> bool:
                try:
                    dep = asyncio.run(_read_deployment(server.api_url, sched_full))
                    return bool(dep.schedules)
                except Exception:  # noqa: BLE001
                    return False

            assert _wait_until(_sched_ready, timeout=60.0), "scheduled deployment not registered"
            dep = asyncio.run(_read_deployment(server.api_url, sched_full))
            dep_id = dep.id
            assert dep.global_concurrency_limit is not None
            assert dep.global_concurrency_limit.limit == 1

            orphan_id = asyncio.run(
                _create_scheduled_run(
                    server.api_url,
                    dep_id,
                    kind="beat",
                    payload={"tag": "orphan", "sleep": "1"},
                    scheduled_at=datetime.now(UTC) - timedelta(seconds=1),
                )
            )
            assert _wait_until(lambda: (marker_dir / "started-orphan").is_file(), timeout=45.0)
            # Confirm the filesystem lease was persisted before killing the worker.
            assert _wait_until(
                lambda: (
                    (server.prefect_home / "concurrency_leases" / "expirations.json").is_file()
                    and bool(
                        json.loads(
                            (
                                server.prefect_home / "concurrency_leases" / "expirations.json"
                            ).read_text(encoding="utf-8")
                        )
                    )
                ),
                timeout=15.0,
            ), "concurrency lease was not persisted to filesystem"
        finally:
            if worker_one.poll() is None:
                with suppress(ProcessLookupError):
                    os.killpg(worker_one.pid, signal.SIGKILL)
            worker_one.communicate(timeout=10)

        # Stop server, age persisted leases so Repossessor revokes the orphaned slot promptly,
        # and restart on the exact same PREFECT_HOME (SQLite) and port.
        server.stop()
        aged_ids = _age_persisted_leases(server.prefect_home)
        assert aged_ids, "expected at least one persisted concurrency lease"
        server.start()

        # Schedule the next tick right as the replacement worker starts.
        next_id = asyncio.run(
            _create_scheduled_run(
                server.api_url,
                dep_id,
                kind="beat",
                payload={"tag": "after-restart"},
                scheduled_at=datetime.now(UTC) + timedelta(seconds=1),
            )
        )

        worker_two = _start_worker(tmp_path, server.api_url, queue, worker_script)
        try:
            assert _wait_until(
                lambda: (marker_dir / "done-after-restart").is_file(),
                timeout=35.0,
            ), "scheduled kind stayed wedged after SIGKILL + server restart"
            assert _wait_until(
                lambda: asyncio.run(_read_flow_run_state(server.api_url, next_id)) == "COMPLETED",
                timeout=20.0,
            )
        finally:
            _rc, _elapsed, worker_two_out = _stop_worker(worker_two)

        assert "scheduled kind has an active run blocking new ticks" in worker_two_out
        assert "kind=beat" in worker_two_out
        assert orphan_id in worker_two_out
        orphan_run = asyncio.run(_read_flow_run_full(server.api_url, orphan_id))
        assert orphan_run.state.type.value != "CRASHED"


def test_live_temp_prefect_downtime_skips_stale_and_runs_due(tmp_path: Path) -> None:
    queue = f"live-downtime-{uuid.uuid4().hex[:8]}"
    sched_full = f"job-scheduled/{queue}-sched-sweep"
    marker_dir = tmp_path / "markers"
    marker_dir.mkdir()

    script = f"""
from pathlib import Path
from infra2_sdk.jobs import Jobs, JobSchedule

MARKER_DIR = Path({str(marker_dir)!r})

async def handle_sweep(payload: dict[str, str]) -> None:
    (MARKER_DIR / payload["tag"]).write_text("ran", encoding="utf-8")

if __name__ == "__main__":
    Jobs.from_env().run(
        {{"sweep": handle_sweep}},
        schedules=(
            JobSchedule(
                kind="sweep",
                cron="* * * * *",
                timezone="UTC",
                max_lateness_seconds=8.0,
            ),
        ),
        query_seconds=0.5,
    )
"""

    with _temp_prefect_server(tmp_path) as server:
        # Register deployment, then stop worker to simulate downtime.
        w1 = _start_worker(tmp_path, server.api_url, queue, script)
        try:
            assert _wait_until(
                lambda: _read_dep_exists(server.api_url, sched_full),
                timeout=60.0,
            )
            dep = asyncio.run(_read_deployment(server.api_url, sched_full))
            dep_id = dep.id
        finally:
            _stop_worker(w1)

        now = datetime.now(UTC)
        stale1 = asyncio.run(
            _create_scheduled_run(
                server.api_url,
                dep_id,
                kind="sweep",
                payload={"tag": "stale-1"},
                scheduled_at=now - timedelta(seconds=45),
            )
        )
        stale2 = asyncio.run(
            _create_scheduled_run(
                server.api_url,
                dep_id,
                kind="sweep",
                payload={"tag": "stale-2"},
                scheduled_at=now - timedelta(seconds=25),
            )
        )
        due = asyncio.run(
            _create_scheduled_run(
                server.api_url,
                dep_id,
                kind="sweep",
                payload={"tag": "due"},
                scheduled_at=now + timedelta(seconds=1),
            )
        )

        w2 = _start_worker(tmp_path, server.api_url, queue, script)
        try:
            assert _wait_until(lambda: (marker_dir / "due").is_file(), timeout=45.0)
            assert _wait_until(
                lambda: asyncio.run(_read_flow_run_state(server.api_url, due)) == "COMPLETED",
                timeout=20.0,
            )
            for stale_id in (stale1, stale2):
                fr = asyncio.run(_read_flow_run_full(server.api_url, stale_id))
                assert fr.state.type.value == "CANCELLED"
                assert fr.state.name == "Skipped"
        finally:
            _stop_worker(w2)

        assert not (marker_dir / "stale-1").exists()
        assert not (marker_dir / "stale-2").exists()


def _read_dep_exists(api_url: str, full_name: str) -> bool:
    try:
        asyncio.run(_read_deployment(api_url, full_name))
        return True
    except Exception:  # noqa: BLE001
        return False


def test_live_temp_prefect_scheduled_non_overlap(tmp_path: Path) -> None:
    queue = f"live-overlap-{uuid.uuid4().hex[:8]}"
    sched_full = f"job-scheduled/{queue}-sched-slow"
    marker_dir = tmp_path / "markers"
    marker_dir.mkdir()
    events_file = marker_dir / "events.log"

    script = f"""
import asyncio
import time
from pathlib import Path
from infra2_sdk.jobs import Jobs, JobSchedule

EVENTS = Path({str(events_file)!r})

async def handle_slow(payload: dict[str, str]) -> None:
    tag = payload["tag"]
    with EVENTS.open("a", encoding="utf-8") as fh:
        fh.write(f"enter:{{tag}}:{{time.monotonic()}}\\n")
    await asyncio.sleep(4.0)
    with EVENTS.open("a", encoding="utf-8") as fh:
        fh.write(f"exit:{{tag}}:{{time.monotonic()}}\\n")

if __name__ == "__main__":
    Jobs.from_env().run(
        {{"slow": handle_slow}},
        schedules=(
            JobSchedule(
                kind="slow",
                cron="* * * * *",
                timezone="UTC",
                max_lateness_seconds=30.0,
            ),
        ),
        query_seconds=0.5,
        limit=3,
    )
"""

    with _temp_prefect_server(tmp_path) as server:
        worker = _start_worker(tmp_path, server.api_url, queue, script)
        try:
            assert _wait_until(
                lambda: _read_dep_exists(server.api_url, sched_full),
                timeout=60.0,
            )
            dep = asyncio.run(_read_deployment(server.api_url, sched_full))
            now = datetime.now(UTC)
            first_id = asyncio.run(
                _create_scheduled_run(
                    server.api_url,
                    dep.id,
                    kind="slow",
                    payload={"tag": "r1"},
                    scheduled_at=now - timedelta(seconds=1),
                )
            )
            assert _wait_until(
                lambda: events_file.is_file() and "enter:r1:" in events_file.read_text(),
                timeout=45.0,
            )
            # Schedule an overlapping run due immediately while r1 sleeps 4s (worker limit=3).
            overlap_id = asyncio.run(
                _create_scheduled_run(
                    server.api_url,
                    dep.id,
                    kind="slow",
                    payload={"tag": "r2"},
                    scheduled_at=datetime.now(UTC) - timedelta(seconds=0.2),
                )
            )
            assert _wait_until(
                lambda: (
                    asyncio.run(_read_flow_run_state(server.api_url, overlap_id)) == "CANCELLED"
                    and asyncio.run(_read_flow_run_state(server.api_url, first_id)) == "COMPLETED"
                ),
                timeout=45.0,
            )
            overlap_run = asyncio.run(_read_flow_run_full(server.api_url, overlap_id))
            assert overlap_run.state.type.value == "CANCELLED"
            assert overlap_run.state.name in {"Cancelled", "Skipped"}
        finally:
            _stop_worker(worker)

        lines = [ln for ln in events_file.read_text(encoding="utf-8").splitlines() if ln]
        active = 0
        max_active = 0
        for line in lines:
            kind = line.split(":", 1)[0]
            if kind == "enter":
                active += 1
                max_active = max(max_active, active)
            elif kind == "exit":
                active -= 1
        assert max_active == 1, f"overlapping executions observed: {lines}"
        assert not any("enter:r2:" in ln for ln in lines)


def test_live_temp_prefect_sync_stopiteration_fails_and_next_job_completes(
    tmp_path: Path,
) -> None:
    queue = f"live-stopiter-{uuid.uuid4().hex[:8]}"
    marker_dir = tmp_path / "markers"
    marker_dir.mkdir()

    with _temp_prefect_server(tmp_path) as server:
        jobs = Jobs(queue=queue, api_url=server.api_url)
        proc = _start_worker(
            tmp_path,
            server.api_url,
            queue,
            f"""
from pathlib import Path
from infra2_sdk.jobs import Jobs

MARKER_DIR = Path({str(marker_dir)!r})

def handle_stopiter(_payload: dict[str, str]) -> None:
    next(iter([]))

def handle_ok(payload: dict[str, str]) -> None:
    (MARKER_DIR / payload["token"]).write_text("done", encoding="utf-8")

if __name__ == "__main__":
    Jobs.from_env().run(
        {{"stopiter": handle_stopiter, "ok": handle_ok}},
        query_seconds=0.5,
        limit=1,
    )
""",
        )
        try:
            assert _wait_until(jobs.registered, timeout=60.0)
            stop_id = asyncio.run(jobs.enqueue("stopiter", {}))
            ok_id = asyncio.run(jobs.enqueue("ok", {"token": "after-stopiter"}))

            t0 = time.monotonic()
            assert _wait_until(
                lambda: (
                    asyncio.run(_read_flow_run_state(server.api_url, stop_id)) == "FAILED"
                    and asyncio.run(_read_flow_run_state(server.api_url, ok_id)) == "COMPLETED"
                ),
                timeout=25.0,
            ), "StopIteration job hung or blocked next job"
            assert time.monotonic() - t0 < 25.0

            stop_run = asyncio.run(_read_flow_run_full(server.api_url, stop_id))
            stop_msg = str(stop_run.state.message or "")
            assert "StopIteration" in stop_msg
            assert "interacts badly" not in stop_msg
            assert (marker_dir / "after-stopiter").read_text(encoding="utf-8") == "done"
        finally:
            _stop_worker(proc)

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


def test_client_returns_prefect_client_and_refuses_in_process() -> None:
    jobs = Jobs(queue="orders", api_url="http://127.0.0.1:4200/api")
    client = jobs.client()
    assert isinstance(client, pf_orch.PrefectClient)
    assert str(client.api_url).rstrip("/") == "http://127.0.0.1:4200/api"

    with pytest.raises(ValueError, match="PREFECT_API_URL"):
        Jobs.in_process("orders").client()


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


def test_plain_sync_handler_rejected_at_start() -> None:
    async def handle_ok(_payload: dict[str, str]) -> None:
        return None

    def handle_plain(_payload: dict[str, str]) -> None:
        return None

    with pytest.raises(TypeError, match="plain_sync"):
        Jobs.in_process(
            "sync-refuse-ctor",
            handlers={"ok": handle_ok, "plain_sync": handle_plain},  # type: ignore[dict-item]
        )

    with pytest.raises(TypeError, match="plain_sync"):
        Jobs.in_process("sync-refuse-run").run(
            {"ok": handle_ok, "plain_sync": lambda p: None}  # type: ignore[dict-item]
        )

    with pytest.raises(TypeError, match="plain_sync"):
        Jobs(queue="sync-refuse-prefect", api_url="http://127.0.0.1:4299/api").run(
            {"plain_sync": lambda p: None}  # type: ignore[dict-item]
        )


def test_async_handler_timeout_frees_slot_and_within_limit_completes() -> None:
    seen: list[str] = []

    async def handle_fast(payload: dict[str, str]) -> str:
        await asyncio.sleep(0.01)
        seen.append(payload["id"])
        return "async-ok"

    async def handle_slow(_payload: dict[str, str]) -> None:
        await asyncio.sleep(2.0)

    immediate = Jobs.in_process(
        "async-check",
        handlers={"fast": handle_fast, "slow": handle_slow},
        timeouts={"fast": 1.0, "slow": 0.05},
    )
    assert immediate.enqueue_sync("fast", {"id": "a1"})
    t0 = time.monotonic()
    with pytest.raises(TimeoutError, match="timed out"):
        immediate.enqueue_sync("slow", {})
    assert time.monotonic() - t0 < 0.5
    # Slot is free after timeout.
    assert immediate.enqueue_sync("fast", {"id": "a2"})
    assert seen == ["a1", "a2"]

    queued = Jobs.in_process("async-queued")
    queued.enqueue_sync("slow", {})
    queued.enqueue_sync("fast", {"id": "a3"})
    t1 = time.monotonic()
    queued.run(
        {"fast": handle_fast, "slow": handle_slow},
        timeouts={"fast": 1.0, "slow": 0.05},
    )
    assert time.monotonic() - t1 < 0.5
    assert seen == ["a1", "a2", "a3"]


def test_timeout_cancels_the_handler_and_logs_carry_kind_and_run_id(
    capsys: pytest.CaptureFixture[str],
) -> None:
    events: list[str] = []
    logger = logging.getLogger("test.jobs.limit")

    async def handle_slow(_payload: dict[str, str]) -> None:
        await asyncio.to_thread(logger.warning, "blocking-work-ran")
        try:
            await asyncio.sleep(5.0)
        finally:
            events.append("slow-cancelled")

    jobs = Jobs.in_process("limit")
    slow_id = jobs.enqueue_sync("slow", {})
    with Telemetry.init("limit-test"):
        jobs.run({"slow": handle_slow}, timeouts={"slow": 0.1})

    assert events == ["slow-cancelled"]
    log_lines = [
        json.loads(line)
        for line in capsys.readouterr().out.splitlines()
        if line.strip().startswith("{")
    ]
    for message in ("blocking-work-ran", "job timed out"):
        line = next(entry for entry in log_lines if message in entry["message"])
        assert (line["kind"], line["run_id"]) == ("slow", slow_id)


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

    async def _noop(_payload: dict[str, str]) -> None:
        return None

    jobs = Jobs.in_process("sched-check")
    with pytest.raises(ValueError, match="no handler"):
        jobs.run({}, schedules=(sched,))
    with pytest.raises(ValueError, match="duplicate schedule kind"):
        jobs.run({"sweep": _noop}, schedules=(sched, sched))


def test_naive_scheduled_time_is_rejected() -> None:
    async def _ping(_payload: dict[str, str]) -> None:
        return None

    jobs = Jobs.in_process("tz-check", handlers={"ping": _ping})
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

    async def _handle_tick(p: dict[str, str]) -> None:
        handled.append(("tick", p))

    sched = JobSchedule(kind="tick", cron="* * * * *", timezone="America/New_York")
    jobs = Jobs(queue="app", api_url="http://127.0.0.1:4299/api")
    with caplog.at_level(logging.WARNING, logger="infra2_sdk.jobs"):
        jobs.run(
            {"tick": _handle_tick},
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

    async def handle_leaky(_payload: dict[str, str]) -> None:
        raise RuntimeError(
            f"failed auth Bearer {fake_bearer} and "
            f"postgresql://appuser:{fake_db_secret}@db.internal:5432/app"
        )

    async def handle_custom(_payload: dict[str, str]) -> None:
        raise _LeakyError(f"upstream failed with Bearer {fake_bearer}")

    async def handle_plain(_payload: dict[str, str]) -> None:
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

    async def _handle_case(p: dict[str, str]) -> None:
        handled.append(p["case"])

    weekday = JobSchedule(kind="weekday", cron="0 9 * * 1-5", timezone="UTC")
    dst_daily = JobSchedule(kind="daily_ny", cron="0 9 * * *", timezone="America/New_York")
    Jobs(queue="cronq", api_url="http://127.0.0.1:4299/api").run(
        {
            "weekday": _handle_case,
            "daily_ny": _handle_case,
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

    async def _noop(_payload: dict[str, str]) -> None:
        return None

    Jobs(queue="bare", api_url="http://127.0.0.1:4299/api").run({"noop": _noop})


def test_at_start_exception_is_redacted(
    monkeypatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_pw = "super-secret-pw"
    raw_error = f"dsn postgresql://u:{secret_pw}@db:5432/app"

    async def _noop(_payload: dict[str, str]) -> None:
        return None

    async def _failing_at_start() -> None:
        raise RuntimeError(raw_error)

    with caplog.at_level(logging.ERROR, logger="infra2_sdk.jobs"):
        with pytest.raises(RuntimeError) as in_proc_exc:
            Jobs.in_process("redact-at-start-ip").run(
                {"noop": _noop},
                at_start=_failing_at_start,
            )
        assert secret_pw not in str(in_proc_exc.value)
        assert "postgresql://db:5432/app" in str(in_proc_exc.value)
        assert in_proc_exc.value.__cause__ is None
        assert in_proc_exc.value.__suppress_context__ is True
        assert in_proc_exc.value.__dict__ == {}

        class _NoopRunner:
            def __init__(self, **_kwargs: Any) -> None:
                pass

            async def aadd_flow(self, fn: Any, **_kwargs: Any) -> str:
                return "dep-noop"

            async def start(self) -> None:
                pytest.fail("runner.start() must not run when at_start fails")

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
        monkeypatch.setattr(pf_runner, "Runner", _NoopRunner)

        with pytest.raises(RuntimeError) as pf_exc:
            Jobs(queue="redact-at-start-pf", api_url="http://127.0.0.1:4299/api").run(
                {"noop": _noop},
                at_start=_failing_at_start,
            )
        assert secret_pw not in str(pf_exc.value)
        assert "postgresql://db:5432/app" in str(pf_exc.value)
        assert pf_exc.value.__cause__ is None
        assert pf_exc.value.__suppress_context__ is True
        assert pf_exc.value.__dict__ == {}

    joined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert secret_pw not in joined_logs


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
    run_tag = uuid.uuid4().hex[:8]
    script = tmp_path / f"worker_{run_tag}.py"
    script.write_text(body, encoding="utf-8")
    log_path = tmp_path / f"worker_{run_tag}.log"
    env = {
        **os.environ,
        "DO_NOT_TRACK": "1",
        "PYTHONUNBUFFERED": "1",
        "PREFECT_API_URL": api_url,
        "JOBS_QUEUE": queue,
        "PREFECT_HOME": str(tmp_path / f"prefect_home_{uuid.uuid4().hex[:6]}"),
    }
    with log_path.open("w", encoding="utf-8") as log_fh:
        proc = subprocess.Popen(
            [sys.executable, str(script)],
            env=env,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
    proc._infra2_log_path = log_path  # type: ignore[attr-defined]
    return proc


def _read_worker_log(proc: subprocess.Popen[str]) -> str:
    log_path: Path | None = getattr(proc, "_infra2_log_path", None)
    if log_path is None or not log_path.is_file():
        return ""
    return log_path.read_text(encoding="utf-8", errors="replace")


def _tail(text: str, lines: int = 120) -> str:
    if not text:
        return "<empty>"
    return "\n".join(text.splitlines()[-lines:])


def _stop_worker(proc: subprocess.Popen[str], *, timeout: float = 30.0) -> tuple[int, float, str]:
    t0 = time.monotonic()
    if proc.poll() is None:
        proc.send_signal(signal.SIGTERM)
    try:
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=10)
        return -9, time.monotonic() - t0, _read_worker_log(proc)
    return rc, time.monotonic() - t0, _read_worker_log(proc)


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
from infra2_sdk.telemetry import Telemetry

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
    except BaseException:
        print(f"=== worker_log_tail ===\n{_tail(_read_worker_log(proc))}", file=sys.stderr)
        raise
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


def _pid_exited(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def _read_tick_rows(path: Path, tag: str) -> list[tuple[int, float]]:
    if not path.is_file():
        return []
    rows: list[tuple[int, float]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[0] == tag:
            rows.append((int(parts[1]), float(parts[2])))
    return rows


@_skip_no_live_prefect
def test_live_prefect_timeout_kills_to_thread_without_overlap_or_slot_starvation(
    tmp_path: Path,
) -> None:
    queue = f"live-kill-thr-{uuid.uuid4().hex[:8]}"
    tick_log = tmp_path / "ticks.log"
    after_marker = tmp_path / "after-done"
    jobs = Jobs(queue=queue, api_url=_LIVE_PREFECT_URL)

    proc = _start_worker(
        tmp_path,
        _LIVE_PREFECT_URL,
        queue,
        f"""
import asyncio
import os
import time
from pathlib import Path
from infra2_sdk.jobs import Jobs

TICK_LOG = Path({str(tick_log)!r})
AFTER_MARKER = Path({str(after_marker)!r})

async def handle_tick(payload: dict[str, str]) -> None:
    tag = payload.get("tag", "1")

    def _blocking() -> None:
        pid = os.getpid()
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            with TICK_LOG.open("a", encoding="utf-8") as fh:
                fh.write(f"{{tag}} {{pid}} {{time.monotonic():.6f}}\\n")
            time.sleep(0.3)

    await asyncio.to_thread(_blocking)

async def handle_after(_payload: dict[str, str]) -> None:
    AFTER_MARKER.write_text("done", encoding="utf-8")

if __name__ == "__main__":
    Jobs.from_env().run(
        {{"tick": handle_tick, "after": handle_after}},
        timeouts={{"tick": 2.0, "after": 15.0}},
        query_seconds=0.5,
        limit=1,
    )
""",
    )
    try:
        assert _wait_until(jobs.registered, timeout=60.0), "worker queue deployment not ready"
        first_id = asyncio.run(jobs.enqueue("tick", {"tag": "t1"}))
        assert _wait_until(lambda: bool(_read_tick_rows(tick_log, "t1")), timeout=45.0), (
            "first tick never started writing"
        )
        assert _wait_until(
            lambda: asyncio.run(_read_flow_run_state(_LIVE_PREFECT_URL, first_id)) == "FAILED",
            timeout=15.0,
        ), "timed-out blocking tick did not reach FAILED within 15s"

        first_rows = _read_tick_rows(tick_log, "t1")
        child_pid = first_rows[0][0]
        assert _wait_until(lambda: _pid_exited(child_pid), timeout=3.0, interval=0.1), (
            f"timed-out child process {child_pid} did not exit within 3s"
        )
        count_after_exit = len(_read_tick_rows(tick_log, "t1"))
        time.sleep(0.8)
        assert len(_read_tick_rows(tick_log, "t1")) == count_after_exit, (
            "orphaned thread kept writing after child exit"
        )

        after_id = asyncio.run(jobs.enqueue("after", {}))
        assert _wait_until(
            lambda: asyncio.run(_read_flow_run_state(_LIVE_PREFECT_URL, after_id)) == "COMPLETED",
            timeout=15.0,
        ), "after job did not complete within 15s despite limit=1"
        assert after_marker.is_file()

        second_id = asyncio.run(jobs.enqueue("tick", {"tag": "t2"}))
        assert _wait_until(lambda: bool(_read_tick_rows(tick_log, "t2")), timeout=45.0), (
            "second tick never started writing"
        )
        assert _wait_until(
            lambda: asyncio.run(_read_flow_run_state(_LIVE_PREFECT_URL, second_id)) == "FAILED",
            timeout=15.0,
        ), "second timed-out tick did not reach FAILED within 15s"

        t1_final = _read_tick_rows(tick_log, "t1")
        t2_final = _read_tick_rows(tick_log, "t2")
        second_pid = t2_final[0][0]
        assert second_pid != child_pid, f"second tick reused timed-out child PID {child_pid}"
        assert max(ts for _pid, ts in t1_final) < min(ts for _pid, ts in t2_final), (
            f"ticks overlapped: t1_last={t1_final[-1]} t2_first={t2_final[0]}"
        )
    finally:
        _rc, _elapsed, out = _stop_worker(proc)
        if not after_marker.is_file():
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
        self.log_path = tmp_path / "prefect_server.log"
        self.port = _free_local_port()
        self.api_url = f"http://127.0.0.1:{self.port}/api"
        self.backend, self._image = self._detect_backend()
        self._proc: subprocess.Popen[str] | None = None
        self._container = f"infra2-sdk-prefect-test-{uuid.uuid4().hex[:10]}"

    @staticmethod
    def _candidate_images() -> tuple[str, ...]:
        return tuple(
            img
            for img in (
                os.environ.get("TESTKIT_PREFECT_IMAGE", "").strip(),
                "docker.io/prefecthq/prefect:3.9.9-python3.12",
                "prefecthq/prefect:3.9.9-python3.12",
                _CACHED_PREFECT_IMAGE,
            )
            if img
        )

    @classmethod
    def _detect_backend(cls) -> tuple[str, str]:
        if shutil.which("prefect"):
            return "cli", ""
        if shutil.which("docker"):
            for image in cls._candidate_images():
                probe = subprocess.run(
                    ["docker", "image", "inspect", image],
                    capture_output=True,
                    check=False,
                )
                if probe.returncode == 0:
                    return "docker", image
        if shutil.which("podman"):
            for image in cls._candidate_images():
                probe = subprocess.run(
                    ["podman", "image", "exists", image],
                    capture_output=True,
                    check=False,
                )
                if probe.returncode == 0:
                    return "podman", image
        return "", ""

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
                "PREFECT_SERVER_LOG_RETRYABLE_ERRORS": "true",
            }
            with self.log_path.open("a", encoding="utf-8") as fh:
                self._proc = subprocess.Popen(
                    ["prefect", "server", "start", "--host", "127.0.0.1", "--port", str(self.port)],
                    env=env,
                    stdout=fh,
                    stderr=subprocess.STDOUT,
                    text=True,
                )
        elif self.backend in {"podman", "docker"}:
            env_flags = [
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
                "PREFECT_SERVER_LOG_RETRYABLE_ERRORS=true",
                "-e",
                "DO_NOT_TRACK=1",
            ]
            if self.backend == "podman":
                base = ["podman", "--cgroup-manager=cgroupfs"]
                volume = f"{self.prefect_home}:/prefect-home:Z"
                user_flags: list[str] = []
            else:
                base = ["docker"]
                volume = f"{self.prefect_home}:/prefect-home"
                user_flags = [
                    "-u",
                    f"{os.getuid()}:{os.getgid()}",
                    "-e",
                    "HOME=/prefect-home",
                ]
            subprocess.run(
                [*base, "rm", "-f", self._container],
                capture_output=True,
                check=False,
            )
            cmd = [
                *base,
                "run",
                "-d",
                *user_flags,
                "--name",
                self._container,
                "-p",
                f"127.0.0.1:{self.port}:4200",
                "-v",
                volume,
                *env_flags,
                self._image,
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
            pytest.skip("neither prefect server CLI nor cached podman/docker Prefect image found")

        if not _wait_health(self.api_url, timeout=90.0):
            raise RuntimeError(
                f"temp Prefect server failed healthcheck at {self.api_url}\n"
                f"=== server_log_tail ===\n{_tail(self.read_logs())}"
            )

    def _container_cmd(self) -> list[str]:
        if self.backend == "podman":
            return ["podman", "--cgroup-manager=cgroupfs"]
        return ["docker"]

    def _container_logs(self) -> str:
        if self.backend not in {"podman", "docker"} or not self._container:
            return ""
        res = subprocess.run(
            [*self._container_cmd(), "logs", self._container],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            return ""
        return (res.stdout or "") + (res.stderr or "")

    def read_logs(self) -> str:
        stored = (
            self.log_path.read_text(encoding="utf-8", errors="replace")
            if self.log_path.is_file()
            else ""
        )
        live = self._container_logs()
        return f"{stored}\n{live}".strip() if live else stored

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
        elif self.backend in {"podman", "docker"}:
            logs = self._container_logs()
            if logs:
                with self.log_path.open("a", encoding="utf-8") as fh:
                    fh.write(f"\n--- container stop ({self._container}) ---\n{logs}\n")
            subprocess.run(
                [*self._container_cmd(), "rm", "-f", self._container],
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
        pytest.skip("neither prefect server CLI nor cached podman/docker Prefect image found")
    try:
        server.start()
        yield server
    finally:
        server.stop()


@contextmanager
def _live_or_temp_prefect_url(tmp_path: Path) -> Any:
    if _LIVE_PREFECT_URL:
        yield _LIVE_PREFECT_URL
        return
    for tool in ("docker", "podman"):
        if not shutil.which(tool):
            continue
        probe = subprocess.run(
            [tool, "image", "inspect", "prefecthq/prefect:3.9.9-python3.12"],
            capture_output=True,
            check=False,
        )
        if probe.returncode == 0:
            with _temp_prefect_server(tmp_path) as server:
                yield server.api_url
            return
    pytest.skip("PREFECT_TEST_API_URL not set and prefecthq/prefect:3.9.9-python3.12 not cached")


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


def _format_sigkill_diagnostics(
    server: _TempPrefectServer,
    worker_proc: subprocess.Popen[str],
    orphan_id: str,
    next_id: str,
) -> str:
    state_lines: list[str] = []
    for label, run_id in (("orphan_id", orphan_id), ("next_id", next_id)):
        if not run_id:
            state_lines.append(f"{label}: <unset>")
            continue
        try:
            run = asyncio.run(_read_flow_run_full(server.api_url, run_id))
            state = run.state
            state_lines.append(
                f"{label}={run_id} type={state.type.value if state and state.type else None} "
                f"name={state.name if state else None!r} "
                f"message={state.message if state else None!r} "
                f"scheduled_start_time={getattr(run, 'expected_start_time', None)} "
                f"start_time={getattr(run, 'start_time', None)}"
            )
            logs = asyncio.run(_read_flow_run_logs(server.api_url, run_id))
            if logs:
                state_lines.append(f"{label}_logs={logs[-10:]!r}")
        except Exception as exc:  # noqa: BLE001
            state_lines.append(f"{label}={run_id} <error: {type(exc).__name__}: {exc}>")

    lease_dir = server.prefect_home / "concurrency_leases"
    exp_path = lease_dir / "expirations.json"
    lease_lines: list[str] = []
    if exp_path.is_file():
        lease_lines.append(f"expirations.json: {exp_path.read_text(encoding='utf-8').strip()}")
        for lease_file in sorted(lease_dir.glob("*.json")):
            if lease_file.name == "expirations.json":
                continue
            lease_lines.append(
                f"{lease_file.name}: {lease_file.read_text(encoding='utf-8').strip()}"
            )
    else:
        lease_lines.append("expirations.json: <missing>")

    return "\n".join(
        [
            "=== run_states ===",
            *state_lines,
            "=== concurrency_leases ===",
            *lease_lines,
            "=== server_log_tail ===",
            _tail(server.read_logs(), 120),
            "=== worker_log_tail ===",
            _tail(_read_worker_log(worker_proc), 120),
        ]
    )


def _run_sigkill_restart_recovery(tmp_path: Path, *, wait_timeout: float = 35.0) -> None:
    queue = f"live-sigkill-{uuid.uuid4().hex[:8]}"
    sched_full = f"job-scheduled/{queue}-sched-beat"
    marker_dir = tmp_path / "markers"
    marker_dir.mkdir()

    worker_script = f"""
import asyncio
from pathlib import Path
from infra2_sdk.jobs import Jobs, JobSchedule
from infra2_sdk.telemetry import Telemetry

MARKER_DIR = Path({str(marker_dir)!r})

async def handle_beat(payload: dict[str, str]) -> None:
    tag = payload.get("tag", "cron")
    (MARKER_DIR / f"started-{{tag}}").write_text("1", encoding="utf-8")
    if payload.get("sleep") == "1":
        await asyncio.sleep(60.0)
    (MARKER_DIR / f"done-{{tag}}").write_text("1", encoding="utf-8")

if __name__ == "__main__":
    print("worker booted", flush=True)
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

            assert _wait_until(_sched_ready, timeout=60.0), (
                "scheduled deployment not registered\n"
                + _format_sigkill_diagnostics(server, worker_one, orphan_id, "")
            )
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
            assert _wait_until(lambda: (marker_dir / "started-orphan").is_file(), timeout=45.0), (
                "orphan run did not start\n"
                + _format_sigkill_diagnostics(server, worker_one, orphan_id, "")
            )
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
            ), "concurrency lease was not persisted to filesystem\n" + _format_sigkill_diagnostics(
                server, worker_one, orphan_id, ""
            )
        finally:
            if worker_one.poll() is None:
                with suppress(ProcessLookupError):
                    os.killpg(worker_one.pid, signal.SIGKILL)
            worker_one.wait(timeout=10)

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
            if wait_timeout == 0.0:
                _wait_until(lambda: bool(_read_worker_log(worker_two)), timeout=10.0)
            if not _wait_until(
                lambda: (marker_dir / "done-after-restart").is_file(),
                timeout=wait_timeout,
            ):
                raise AssertionError(
                    "scheduled kind stayed wedged after SIGKILL + server restart\n"
                    + _format_sigkill_diagnostics(server, worker_two, orphan_id, next_id)
                )
            if not _wait_until(
                lambda: asyncio.run(_read_flow_run_state(server.api_url, next_id)) == "COMPLETED",
                timeout=20.0,
            ):
                raise AssertionError(
                    "scheduled kind stayed wedged waiting for COMPLETED state\n"
                    + _format_sigkill_diagnostics(server, worker_two, orphan_id, next_id)
                )
        finally:
            _rc, _elapsed, worker_two_out = _stop_worker(worker_two)

        assert "scheduled kind has an active run blocking new ticks" in worker_two_out
        assert "kind=beat" in worker_two_out
        assert orphan_id in worker_two_out
        orphan_run = asyncio.run(_read_flow_run_full(server.api_url, orphan_id))
        assert orphan_run.state.type.value != "CRASHED"


def test_live_temp_prefect_sigkill_restart_recovers_scheduled_kind(tmp_path: Path) -> None:
    _run_sigkill_restart_recovery(tmp_path, wait_timeout=35.0)


def test_live_temp_prefect_sigkill_forced_zero_wait_prints_full_diagnostics(
    tmp_path: Path,
) -> None:
    with pytest.raises(AssertionError) as exc_info:
        _run_sigkill_restart_recovery(tmp_path, wait_timeout=0.0)
    message = str(exc_info.value)
    assert "scheduled kind stayed wedged after SIGKILL + server restart" in message
    assert "=== run_states ===" in message
    assert "orphan_id=" in message and "type=" in message
    assert "next_id=" in message
    assert "=== concurrency_leases ===" in message
    assert "expirations.json:" in message and "<missing>" not in message
    assert "=== server_log_tail ===" in message
    assert "=== worker_log_tail ===" in message
    assert "<empty>" not in message.split("=== server_log_tail ===", 1)[1].split("===", 1)[0]
    assert "<empty>" not in message.split("=== worker_log_tail ===", 1)[1].split("===", 1)[0]


def test_live_temp_prefect_downtime_skips_stale_and_runs_due(tmp_path: Path) -> None:
    queue = f"live-downtime-{uuid.uuid4().hex[:8]}"
    sched_full = f"job-scheduled/{queue}-sched-sweep"
    marker_dir = tmp_path / "markers"
    marker_dir.mkdir()

    script = f"""
from pathlib import Path
from infra2_sdk.jobs import Jobs, JobSchedule
from infra2_sdk.telemetry import Telemetry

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
from infra2_sdk.telemetry import Telemetry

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


@_skip_no_live_prefect
def test_live_temp_prefect_queued_job_survives_server_restart(tmp_path: Path) -> None:
    queue = f"live-restart-{uuid.uuid4().hex[:8]}"
    received_file = tmp_path / "received.jsonl"

    with _temp_prefect_server(tmp_path) as server:
        jobs = Jobs(queue=queue, api_url=server.api_url)
        run_id = asyncio.run(jobs.enqueue("deliver", {"order": "99"}))
        assert run_id

        server.restart()

        worker = _start_worker(
            tmp_path,
            server.api_url,
            queue,
            f"""
import json
from pathlib import Path
from infra2_sdk.jobs import Jobs

RECEIVED = Path({str(received_file)!r})

async def handle_deliver(payload: dict[str, str]) -> None:
    with RECEIVED.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(payload) + "\\n")

if __name__ == "__main__":
    Jobs.from_env().run({{"deliver": handle_deliver}}, query_seconds=0.5)
""",
        )
        try:
            assert _wait_until(
                lambda: asyncio.run(_read_flow_run_state(server.api_url, run_id)) == "COMPLETED",
                timeout=60.0,
            ), "queued job did not complete after server restart"
        finally:
            _rc, _elapsed, out = _stop_worker(worker)
            if not received_file.is_file():
                pytest.fail(f"worker output:\n{out}")

        lines = [
            json.loads(line)
            for line in received_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert lines == [{"order": "99"}]


def test_live_prefect_killed_worker_at_start_reruns_job(tmp_path: Path) -> None:
    queue = f"live-kill-rerun-{uuid.uuid4().hex[:8]}"
    started_file = tmp_path / "started-j1"
    done_file = tmp_path / "done-j1"
    attempts_file = tmp_path / "attempts.log"
    requeued_file = tmp_path / "requeued-id"

    with _live_or_temp_prefect_url(tmp_path) as api_url:
        jobs = Jobs(queue=queue, api_url=api_url)

        worker_one = _start_worker(
            tmp_path,
            api_url,
            queue,
            f"""
import asyncio
import json
from pathlib import Path
from infra2_sdk.jobs import Jobs

STARTED = Path({str(started_file)!r})
DONE = Path({str(done_file)!r})
ATTEMPTS = Path({str(attempts_file)!r})

async def handle_process(payload: dict[str, str]) -> None:
    with ATTEMPTS.open("a", encoding="utf-8") as fh:
        fh.write("worker_one\\n")
    STARTED.write_text("1", encoding="utf-8")
    await asyncio.sleep(60.0)
    DONE.write_text(json.dumps(payload), encoding="utf-8")

if __name__ == "__main__":
    Jobs.from_env().run({{"process": handle_process}}, query_seconds=0.5)
""",
        )
        try:
            assert _wait_until(jobs.registered, timeout=60.0), "worker queue deployment not ready"
            asyncio.run(jobs.enqueue("process", {"id": "j1", "item": "abc"}))
            assert _wait_until(started_file.is_file, timeout=60.0), "worker_one never started j1"
        finally:
            if worker_one.poll() is None:
                with suppress(ProcessLookupError):
                    os.killpg(worker_one.pid, signal.SIGKILL)
            worker_one.communicate(timeout=10)

        assert not done_file.exists(), "worker_one unexpectedly finished j1 before SIGKILL"

        worker_two = _start_worker(
            tmp_path,
            api_url,
            queue,
            f"""
import json
from pathlib import Path
from infra2_sdk.jobs import Jobs

DONE = Path({str(done_file)!r})
ATTEMPTS = Path({str(attempts_file)!r})
REQUEUED = Path({str(requeued_file)!r})

async def at_start() -> None:
    if not DONE.exists():
        requeued_id = await Jobs.from_env().enqueue("process", {{"id": "j1", "item": "abc"}})
        REQUEUED.write_text(requeued_id, encoding="utf-8")

async def handle_process(payload: dict[str, str]) -> None:
    with ATTEMPTS.open("a", encoding="utf-8") as fh:
        fh.write("worker_two\\n")
    DONE.write_text(json.dumps(payload), encoding="utf-8")

if __name__ == "__main__":
    Jobs.from_env().run({{"process": handle_process}}, at_start=at_start, query_seconds=0.5)
""",
        )
        try:
            assert _wait_until(requeued_file.is_file, timeout=60.0), "at_start did not requeue j1"
            requeued_id = requeued_file.read_text(encoding="utf-8").strip()
            assert _wait_until(
                lambda: asyncio.run(_read_flow_run_state(api_url, requeued_id)) == "COMPLETED",
                timeout=60.0,
            ), "requeued job did not complete"
        finally:
            _rc2, _elapsed2, out2 = _stop_worker(worker_two)
            if not done_file.is_file():
                pytest.fail(f"worker_two output:\n{out2}")

        assert json.loads(done_file.read_text(encoding="utf-8")) == {"id": "j1", "item": "abc"}
        attempts = [
            line for line in attempts_file.read_text(encoding="utf-8").splitlines() if line.strip()
        ]
        assert len(attempts) == 2


def test_handler_raised_timeout_error_is_redacted_not_treated_as_deadline() -> None:
    """A TimeoutError raised by handler code (not asyncio.timeout) is scrubbed, not rewritten."""

    async def raise_timeout(_payload: dict[str, str]) -> None:
        raise TimeoutError("upstream token=top-secret-99 timed out")

    for timeouts in (None, {"k": 10.0}):
        jobs = Jobs.in_process(
            "handler-timeout",
            handlers={"k": raise_timeout},
            timeouts=timeouts,
        )
        with pytest.raises(TimeoutError) as exc_info:
            jobs.enqueue_sync("k", {})
        msg = str(exc_info.value)
        assert "top-secret-99" not in msg
        assert "timed out after 10.0s" not in msg
        assert "[REDACTED]" in msg

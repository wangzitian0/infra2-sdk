#!/usr/bin/env python3
"""Canary Todo background worker proving `Telemetry`, `assert_env`, and `create_http_client`."""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import signal
import sys
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from opentelemetry import trace as otel_trace

from infra2_sdk.config import EnvironmentManifest, assert_env
from infra2_sdk.http import create_http_client, request_with_retry
from infra2_sdk.telemetry import Telemetry, bind_log_context, redact

try:
    from canary_settings import CanarySettings
except ImportError:
    _todo_dir = str(Path(__file__).resolve().parent)
    if _todo_dir not in sys.path:
        sys.path.insert(0, _todo_dir)
    from canary_settings import CanarySettings

LOGGER = logging.getLogger("platform-todo-worker")
DEFAULT_SERVICE_NAME = "platform-todo-worker"


def run_once(
    *,
    health_url: str,
    timeout: float = 5.0,
    max_attempts: int = 3,
    backoff_base: float = 0.5,
    client: Any | None = None,
    tracer: Any | None = None,
) -> dict[str, Any]:
    """Probe the web health endpoint once with retrying `httpx.Client` inside an OTel span."""
    active_tracer = tracer if tracer is not None else otel_trace.get_tracer(DEFAULT_SERVICE_NAME)
    client_cm: Any = (
        contextlib.nullcontext(client)
        if client is not None
        else create_http_client(timeout=timeout)
    )

    with active_tracer.start_as_current_span("canary.worker.tick") as span:
        try:
            with client_cm as http_client:
                response = request_with_retry(
                    http_client,
                    "GET",
                    health_url,
                    max_attempts=max_attempts,
                    backoff_base=backoff_base,
                )
            status_code = int(response.status_code)
            payload = response.json() if hasattr(response, "json") else {}
            service = payload.get("service") if isinstance(payload, Mapping) else None
            ok = (
                status_code == 200
                and isinstance(payload, Mapping)
                and (payload.get("ok") is True or payload.get("status") in {"healthy", "ok"})
            )
            detail = (
                f"health ok (service={service or 'unknown'})"
                if ok
                else f"unexpected health response status={status_code}"
            )
        except Exception as exc:  # noqa: BLE001
            status_code = 0
            service = None
            ok = False
            detail = redact(exc)

        span.set_attribute("canary.worker.health_url", health_url)
        span.set_attribute("canary.worker.status_code", status_code)
        span.set_attribute("canary.worker.ok", ok)
        if ok:
            LOGGER.info("canary worker tick ok status=%d url=%s", status_code, health_url)
        else:
            LOGGER.error("canary worker tick failed detail=%s url=%s", detail, health_url)
        return {
            "ok": ok,
            "status_code": status_code,
            "service": service,
            "health_url": health_url,
            "detail": detail,
        }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Canary Todo background health worker")
    parser.add_argument("--once", action="store_true", help="Run one probe tick and exit.")
    parser.add_argument(
        "--interval",
        type=float,
        default=0.0,
        help="Repeat probe ticks every N seconds until SIGTERM/SIGINT (0 = single run).",
    )
    parser.add_argument(
        "--health-url", default="", help="Health URL; default /health of the App on PORT."
    )
    parser.add_argument("--validate-env", action="store_true")
    args = parser.parse_args(argv)
    if args.interval < 0:
        parser.error("--interval must be non-negative")

    manifest = EnvironmentManifest.from_model(CanarySettings, source="canary/todo")
    if args.validate_env:
        assert_env(manifest, environ=os.environ)

    cfg = CanarySettings.from_environ(os.environ)
    health_url = args.health_url.strip() or f"http://127.0.0.1:{cfg.port}/health"
    interval = 0.0 if args.once else float(args.interval)
    stop_event = threading.Event()
    prev_handlers: dict[signal.Signals, Any] = {}

    def _handle_stop(_signum: int, _frame: Any) -> None:
        stop_event.set()

    if interval > 0.0:
        for sig in (signal.SIGTERM, signal.SIGINT):
            with contextlib.suppress(ValueError):
                prev_handlers[sig] = signal.signal(sig, _handle_stop)
    try:
        with Telemetry.init(f"{cfg.canary_service_name}-worker", manifest=manifest):
            if interval == 0.0:
                worker_mode = "once" if args.once else "single"
                with bind_log_context(worker_mode=worker_mode):
                    result = run_once(health_url=health_url)
                print(json.dumps(result), flush=True)
                return 0 if result["ok"] else 1

            # Telemetry.__enter__ installs a SIGTERM handler that exits 143; restore
            # _handle_stop inside the block so the resident loop exits 0 cleanly.
            for sig in (signal.SIGTERM, signal.SIGINT):
                with contextlib.suppress(ValueError):
                    signal.signal(sig, _handle_stop)
            with bind_log_context(worker_mode="interval"):
                while not stop_event.is_set():
                    result = run_once(health_url=health_url)
                    print(json.dumps(result), flush=True)
                    if stop_event.wait(interval):
                        break
            return 0
    finally:
        for sig, handler in prev_handlers.items():
            with contextlib.suppress(ValueError):
                signal.signal(sig, handler)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

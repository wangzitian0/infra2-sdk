"""Shared fixtures: process-state isolation and a local OTLP receiver."""

from __future__ import annotations

import gzip
import logging
import sys
import threading
import time
from collections import Counter
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from opentelemetry import _logs, metrics, trace
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import (
    ExportMetricsServiceRequest,
)
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

from infra2_sdk import _core

_MONITORED_LOGGERS = ("httpx", "httpcore", "botocore.credentials", "uvicorn.access")


def _reset_otel_globals() -> None:
    for mod_name, set_attr, val_attr in (
        ("opentelemetry.trace", "_TRACER_PROVIDER_SET_ONCE", "_TRACER_PROVIDER"),
        ("opentelemetry.metrics._internal", "_METER_PROVIDER_SET_ONCE", "_METER_PROVIDER"),
        ("opentelemetry._logs._internal", "_LOGGER_PROVIDER_SET_ONCE", "_LOGGER_PROVIDER"),
    ):
        if (mod := sys.modules.get(mod_name)) is not None:
            if (once := getattr(mod, set_attr, None)) is not None:
                once._done = False
            if hasattr(mod, val_attr):
                setattr(mod, val_attr, None)


def _stop_telemetry() -> None:
    providers = [
        provider
        for provider in (
            trace.get_tracer_provider(),
            metrics.get_meter_provider(),
            _logs.get_logger_provider(),
        )
        if type(provider).__module__.startswith("opentelemetry.sdk")
    ]
    # A shutdown without a collector waits up to 30 s for its exporter: do not wait for it.
    stopper = threading.Thread(target=lambda: [p.shutdown() for p in providers], daemon=True)
    stopper.start()
    stopper.join(2)


@pytest.fixture(autouse=True)
def _isolate_process_singletons() -> Iterator[None]:
    """Restore root logger, OTel globals, and redaction snapshots after every test."""
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    saved_levels = {name: logging.getLogger(name).level for name in _MONITORED_LOGGERS}
    access_logger = logging.getLogger("uvicorn.access")
    saved_access_filters = list(access_logger.filters)
    with _core._REDACTION_LOCK:
        saved_keys = set(_core._REGISTERED_SENSITIVE_KEYS)
        saved_declared = set(_core._REGISTERED_DECLARED_KEYS)
        saved_snapshot = _core._REDACTION_SNAPSHOT

    try:
        yield
    finally:
        for h in list(root.handlers):
            if h not in saved_handlers:
                root.removeHandler(h)
        for h in saved_handlers:
            if h not in root.handlers:
                root.addHandler(h)
        root.setLevel(saved_level)
        for name, lvl in saved_levels.items():
            logging.getLogger(name).setLevel(lvl)
        access_logger.filters[:] = saved_access_filters

        _stop_telemetry()
        _reset_otel_globals()

        with _core._REDACTION_LOCK:
            _core._REGISTERED_SENSITIVE_KEYS.clear()
            _core._REGISTERED_SENSITIVE_KEYS.update(saved_keys)
            _core._REGISTERED_DECLARED_KEYS.clear()
            _core._REGISTERED_DECLARED_KEYS.update(saved_declared)
            _core._REDACTION_SNAPSHOT = saved_snapshot


class _Collector:
    """A local OTLP receiver that decodes what arrives."""

    def __init__(self) -> None:
        self.bodies: dict[str, list[bytes]] = {"traces": [], "metrics": [], "logs": []}
        self.headers: dict[str, dict[str, str]] = {}
        #: Seconds before each answer: a collector that is slow but works.
        self.delay = 0.0
        collector = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                kind = self.path.rsplit("/", 1)[1]
                collector.headers[kind] = {k.lower(): v for k, v in self.headers.items()}
                collector.bodies[kind].append(body)
                time.sleep(collector.delay)
                self.send_response(200)
                self.end_headers()

            def log_message(self, *_a: object) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        self._open = True

    def close(self) -> None:
        if self._open:
            self._open = False
            self._server.shutdown()
            self._server.server_close()

    def spans(self) -> dict[str, Any]:
        return {
            span.name: span
            for body in self.bodies["traces"]
            for resource in ExportTraceServiceRequest.FromString(body).resource_spans
            for scope in resource.scope_spans
            for span in scope.spans
        }

    def span_counts(self) -> Counter[str]:
        """How many times each span name arrived: ``spans()`` hides a duplicate."""
        return Counter(
            span.name
            for body in self.bodies["traces"]
            for resource in ExportTraceServiceRequest.FromString(body).resource_spans
            for scope in resource.scope_spans
            for span in scope.spans
        )

    def span_scopes(self) -> dict[str, str]:
        return {
            span.name: scope.scope.name
            for body in self.bodies["traces"]
            for resource in ExportTraceServiceRequest.FromString(body).resource_spans
            for scope in resource.scope_spans
            for span in scope.spans
        }

    def resource(self) -> dict[str, str]:
        request = ExportTraceServiceRequest.FromString(self.bodies["traces"][0])
        attributes = request.resource_spans[0].resource.attributes
        return {item.key: item.value.string_value for item in attributes}

    def metric_names(self) -> set[str]:
        return {
            metric.name
            for body in self.bodies["metrics"]
            for resource in ExportMetricsServiceRequest.FromString(body).resource_metrics
            for scope in resource.scope_metrics
            for metric in scope.metrics
        }

    def logs(self) -> list[Any]:
        return [
            record
            for body in self.bodies["logs"]
            for resource in ExportLogsServiceRequest.FromString(body).resource_logs
            for scope in resource.scope_logs
            for record in scope.log_records
        ]


@pytest.fixture
def collector() -> Iterator[_Collector]:
    server = _Collector()
    try:
        yield server
    finally:
        # Stop the exporters first: an exporter without its receiver tries again for seconds.
        _stop_telemetry()
        server.close()

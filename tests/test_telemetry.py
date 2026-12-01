"""Black-box tests for `infra2_sdk.telemetry`: environ -> OTel SDK pipeline, context & redaction."""

from __future__ import annotations

import io
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import warnings
from collections import namedtuple
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import ModuleType

import httpx
import pytest
from opentelemetry import metrics as otel_metrics
from opentelemetry import trace as otel_trace
from pydantic import ValidationError

from infra2_sdk.config import EnvironmentField, EnvironmentManifest
from infra2_sdk.http import create_http_client
from infra2_sdk.llm import LlmSettings
from infra2_sdk.storage import Postgres, Redis
from infra2_sdk.telemetry import Telemetry, bind_log_context, current_request_id, redact


class _Ok200Handler(BaseHTTPRequestHandler):
    captured_headers: list[dict[str, str]] = []
    captured_paths: list[str] = []

    def do_POST(self) -> None:  # noqa: N802
        self.captured_paths.append(self.path)
        self.captured_headers.append({k.lower(): v for k, v in self.headers.items()})
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length:
            self.rfile.read(length)
        self.send_response(200)
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


def _issued_attrs(deployment_env: str = "staging") -> str:
    return (
        f"deployment.environment.name={deployment_env},"
        "infra.service.id=platform/demo,"
        "service.version=4.15.1,"
        "infra.iac.ref=0123456789abcdef0123456789abcdef01234567"
    )


def _find_json_handler() -> logging.Handler:
    for h in logging.getLogger().handlers:
        fmt = getattr(h, "formatter", None)
        if fmt is not None and type(fmt).__module__.startswith("infra2_sdk"):
            return h
    raise AssertionError("SDK JSON handler not attached to root logger")


def test_standard_otel_api_noop_before_sdk_and_telemetry_init_gates() -> None:
    tracer = otel_trace.get_tracer("unit-noop")
    meter = otel_metrics.get_meter("unit-noop")
    with tracer.start_as_current_span("noop") as span:
        span.set_attribute("k", "v")
    meter.create_counter("c").add(1)

    with pytest.raises(ValueError, match="blank"):
        Telemetry.init("   ", log_level=None)

    local_t = Telemetry.init(
        "w-local",
        environ={"ENVIRONMENT": "local_dev"},
        strict=True,
        log_level=None,
    )
    assert local_t.enabled is False and local_t.tracer_provider is None
    assert local_t.force_flush() is True
    local_t.shutdown()

    # Deployed tier requires all 5 issued coordinates (OTEL_SERVICE_NAME + 4 infra attributes).
    with pytest.raises(ValueError, match="infra.service.id"):
        Telemetry.init(
            "w-missing-infra",
            environ={
                "ENVIRONMENT": "staging",
                "OTEL_SERVICE_NAME": "w-missing-infra",
                "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:4318",
                "OTEL_RESOURCE_ATTRIBUTES": (
                    "deployment.environment.name=staging,service.version=1.0"
                ),
            },
            strict=True,
            log_level=None,
        )

    # Active OTLP endpoint without ENVIRONMENT or deployment.environment.name fails closed.
    with pytest.raises(ValueError, match="ENVIRONMENT"):
        Telemetry.init(
            "w-missing-env",
            environ={
                "OTEL_SERVICE_NAME": "w-missing-env",
                "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:4318",
            },
            strict=True,
            log_level=None,
        )

    # Preview slot overrides ENVIRONMENT=staging, while production overrides fail.
    with pytest.raises(ValueError, match="deployment_environment"):
        Telemetry.init(
            "w-preview",
            environ={
                "ENVIRONMENT": "preview",
                "OTEL_SERVICE_NAME": "w-preview",
                "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:4318",
                "OTEL_RESOURCE_ATTRIBUTES": _issued_attrs("production"),
            },
            strict=True,
            log_level=None,
        )

    # local_test does not require infra.service.id / infra.iac.ref even when endpoint is set.
    local_ep = Telemetry.init(
        "w-local-ep",
        environ={
            "ENVIRONMENT": "local_test",
            "OTEL_SERVICE_NAME": "w-local-ep",
            "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:9",
            "OTEL_RESOURCE_ATTRIBUTES": "deployment.environment.name=local_test",
        },
        strict=True,
        log_level=None,
    )
    assert local_ep.enabled is True
    local_ep.shutdown()

    # Invalid OTLP scheme + strict=True triggers ValueError.
    with pytest.raises(ValueError, match="OTLP endpoint"):
        Telemetry.init(
            "w-bad",
            environ={
                "ENVIRONMENT": "staging",
                "OTEL_SERVICE_NAME": "w-bad",
                "OTEL_EXPORTER_OTLP_ENDPOINT": "ftp://bad.internal",
                "OTEL_RESOURCE_ATTRIBUTES": _issued_attrs("staging"),
            },
            strict=True,
            log_level=None,
        )

    # Under strict=False, real tier (production) is preserved on logs even when sampler is invalid.
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        res = Telemetry.init(
            "w-prod-lenient",
            environ={
                "ENVIRONMENT": "production",
                "OTEL_SERVICE_NAME": "w-prod-lenient",
                "OTEL_TRACES_SAMPLER": "bad_sampler",
            },
            strict=False,
            log_level=logging.INFO,
        )
    assert res.enabled is False
    assert any("OTEL_TRACES_SAMPLER" in str(w.message) for w in caught)
    handler = _find_json_handler()
    assert handler.formatter is not None
    rec = logging.LogRecord("w-prod-lenient", logging.INFO, "", 0, "ok", (), None)
    assert json.loads(handler.formatter.format(rec))["deployment.environment.name"] == "production"

    # OTEL_SDK_DISABLED suppresses export cleanly even when endpoint is configured.
    disabled_t = Telemetry.init(
        "w-disabled",
        environ={
            "ENVIRONMENT": "staging",
            "OTEL_SERVICE_NAME": "w-disabled",
            "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:4318",
            "OTEL_SDK_DISABLED": "true",
        },
        log_level=None,
    )
    assert disabled_t.enabled is False


def test_telemetry_preview_headers_signals_interval_structlog_and_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _Ok200Handler.captured_headers.clear()
    _Ok200Handler.captured_paths.clear()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Ok200Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    manifest = EnvironmentManifest(
        source="worker-manifest",
        fields=(
            EnvironmentField(
                field="custom_tok", env="CUSTOM_WORKER_KEY", sensitive=True, empty_ok=True
            ),
        ),
    )
    telemetry: Telemetry | None = None
    try:
        telemetry = Telemetry.init(
            "demo-worker",
            environ={
                "ENVIRONMENT": "staging",
                "OTEL_SERVICE_NAME": "demo-worker",
                "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{srv.server_port}",
                "OTEL_EXPORTER_OTLP_HEADERS": (
                    "Authorization=Bearer%20otlp-hdr-secret-88,X-Tenant=acme"
                ),
                "OTEL_RESOURCE_ATTRIBUTES": _issued_attrs("pr-12"),
                "OTEL_TRACES_SAMPLER": "parentbased_traceidratio",
                "OTEL_TRACES_SAMPLER_ARG": "0.25",
                "OTEL_METRIC_EXPORT_INTERVAL": "15000",
                "CUSTOM_WORKER_KEY": "worker-secret-alpha-991",
            },
            manifest=manifest,
            strict=True,
            log_level=logging.INFO,
        )
        assert telemetry.enabled is True
        assert telemetry.tracer_provider is not None
        assert telemetry.meter_provider is not None
        attrs = dict(telemetry.tracer_provider.resource.attributes)
        assert attrs["service.name"] == "demo-worker"
        assert attrs["deployment.environment.name"] == "pr-12"
        assert attrs["infra.service.id"] == "platform/demo"
        assert attrs["service.version"] == "4.15.1"
        assert "0.25" in telemetry.tracer_provider.sampler.get_description()
        readers = list(telemetry.meter_provider._metric_readers)
        assert readers[0]._export_interval_millis == 15000

        # Emit spans (40 tries so 0.25 ratio sampler reliably exports >= 1), metric, and log.
        tracer = otel_trace.get_tracer("hdr-test")
        for idx in range(40):
            tracer.start_span(f"ping-{idx}").end()
        otel_metrics.get_meter("hdr-test").create_counter("cnt").add(1)
        logging.getLogger("hdr-test").info("Bearer tok-11 hello")
        assert telemetry.force_flush() is True
        assert {"/v1/traces", "/v1/metrics", "/v1/logs"} <= set(_Ok200Handler.captured_paths)
        assert any(
            h.get("authorization") == "Bearer otlp-hdr-secret-88" and h.get("x-tenant") == "acme"
            for h in _Ok200Handler.captured_headers
        )

        # Log context merges loaded structlog.contextvars and bind_log_context (incl. request_id).
        fake_sl = ModuleType("structlog.contextvars")
        fake_sl.get_contextvars = lambda: {  # type: ignore[attr-defined]
            "structlog_key": "sl-val",
            "token": "sl-secret-should-redact",
            "request_id": "stale-sl-rid",
        }
        monkeypatch.setitem(sys.modules, "structlog.contextvars", fake_sl)

        buf = io.StringIO()
        handler = logging.StreamHandler(buf)
        sdk_fmt = _find_json_handler().formatter
        assert sdk_fmt is not None
        handler.setFormatter(sdk_fmt)
        logger = logging.getLogger("worker.blackbox")
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
        Point = namedtuple("Point", ["x", "y"])

        class _BrokenStr:
            def __str__(self) -> str:
                raise RuntimeError("boom-str")

        try:
            with bind_log_context(
                **{
                    "infra.llm.call_site": "jobs.sync",
                    "api_key": "raw-should-scrub",
                    "job_id": "ambient-job",
                    "request_id": "req-bound-77",
                }
            ):
                assert current_request_id() == "req-bound-77"
                logger.info(
                    '{"email":"alice@example.com"} postgres://u:supersecret@/db?host=/var/run/postgresql',
                    extra={
                        "infra.llm.decoding_version": "v1",
                        "job_id": "per-call-job",
                        "pt": Point(1, float("nan")),
                        "bad_dict": {1: "int-key-safe"},
                        "DATABASE_URL": "postgresql://u:pw@host/db",
                    },
                )
            # Active OTLP LoggingHandler never crashes caller on bad format args or broken __str__.
            root_logger = logging.getLogger("otlp.resilience")
            root_logger.info("bad placeholders %s %s", "only-one")
            with bind_log_context(broken_obj=_BrokenStr()):
                root_logger.info("safe despite broken ctx obj")

            # Unsafe request_id injected via bind_log_context is sanitized before outbound httpx.
            with bind_log_context(request_id="bad\r\ninjection"):
                assert current_request_id() != "bad\r\ninjection"
                with create_http_client(
                    transport=httpx.MockTransport(lambda req: httpx.Response(200, request=req))
                ) as hc:
                    assert hc.get("https://example.test/ok").status_code == 200
        finally:
            logger.removeHandler(handler)

        record = json.loads(buf.getvalue().splitlines()[0])
        assert record["infra.llm.call_site"] == "jobs.sync"
        assert record["infra.llm.decoding_version"] == "v1"
        assert record["structlog_key"] == "sl-val"
        assert record["token"] == "[REDACTED]"
        assert record["request_id"] == "req-bound-77"
        assert record["job_id"] == "per-call-job"
        assert record["api_key"] == "[REDACTED]"
        assert record["DATABASE_URL"] == "[REDACTED]"
        assert record["pt"] == [1, "nan"]
        assert record["bad_dict"] == {"1": "int-key-safe"}
        assert '{"email":"[EMAIL]"}' in record["message"]
        assert "supersecret" not in record["message"]

        scrubbed = redact(
            'leak otlp-hdr-secret-88 acme bearer tok-11 ops_12345678 client_secret="s1" '
            "worker-secret-alpha-991",
            extra_secrets=("extra-sec",),
        )
        assert "otlp-hdr-secret-88" not in scrubbed
        assert "acme" in scrubbed
        assert "tok-11" not in scrubbed
        assert "ops_12345678" not in scrubbed
        assert "s1" not in scrubbed
        assert "worker-secret-alpha-991" not in scrubbed
        assert "extra-sec" not in scrubbed
        assert current_request_id() == "stale-sl-rid"
        monkeypatch.delitem(sys.modules, "structlog.contextvars")
        assert current_request_id() is None
    finally:
        if telemetry is not None:
            telemetry.shutdown()
        srv.shutdown()
        srv.server_close()


def test_adversarial_redaction_corpus_and_pydantic_error_hiding() -> None:
    json_blob = (
        '{"password": "MyS3cret(Pass) with, spaces", '
        '"Authorization": "CustomTok99", '
        '"private_key": "pk_live_12345"}'
    )
    corpus = (
        ("[postgresql://admin:MyUltraSecretPw@postgres:5432]", "MyUltraSecretPw"),
        ("redis://:SuperSecretPass99@127.0.0.1:6379, retrying", "SuperSecretPass99"),
        (json_blob, "MyS3cret(Pass)"),
        (json_blob, "CustomTok99"),
        (json_blob, "pk_live_12345"),
    )
    for raw, secret in corpus:
        assert secret not in redact(raw), f"secret leaked for {raw!r}"

    with pytest.raises(ValidationError) as pg_err:
        Postgres(url="mysql://u:MyPgSecret99@localhost/db")
    assert "MyPgSecret99" not in str(pg_err.value)

    with pytest.raises(ValidationError) as rds_err:
        Redis(url="http://:MyRedisSecret99@localhost")
    assert "MyRedisSecret99" not in str(rds_err.value)

    with pytest.raises(ValidationError) as llm_err:
        LlmSettings(provider="unknown", api_key="sk-MyLlmSecret99")
    assert "sk-MyLlmSecret99" not in str(llm_err.value)


def test_telemetry_context_manager_reinit_sequential_and_env_isolation() -> None:
    _Ok200Handler.captured_headers.clear()
    _Ok200Handler.captured_paths.clear()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Ok200Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    seen_sigterm: list[str] = []
    prev_sigterm = signal.getsignal(signal.SIGTERM)
    endpoint = f"http://127.0.0.1:{srv.server_port}"
    try:
        env = {
            "ENVIRONMENT": "staging",
            "OTEL_SERVICE_NAME": "batch-worker",
            "OTEL_EXPORTER_OTLP_ENDPOINT": endpoint,
            "OTEL_RESOURCE_ATTRIBUTES": _issued_attrs("staging"),
        }
        with Telemetry.init(
            "batch-worker",
            environ=env,
            log_level=logging.INFO,
            on_sigterm=lambda: seen_sigterm.append("sigterm"),
        ) as tel:
            assert tel.enabled is True
            assert tel.tracer_provider is not None
            attrs = dict(tel.tracer_provider.resource.attributes)
            assert attrs["service.instance.id"]
            # Second init() preserves OTLP LoggingHandler without mismatch warning.
            with warnings.catch_warnings(record=True) as reinit_warns:
                warnings.simplefilter("always")
                tel2 = Telemetry.init("batch-worker", environ=env, log_level=logging.INFO)
                assert tel2.enabled is True
            assert not reinit_warns
            handler_types = [type(h).__name__ for h in logging.getLogger().handlers]
            assert any("LoggingHandler" in t for t in handler_types)

            sig_handler = signal.getsignal(signal.SIGTERM)
            assert callable(sig_handler)
            with pytest.raises(SystemExit) as exc_info:
                sig_handler(signal.SIGTERM, None)
            assert exc_info.value.code == 128 + signal.SIGTERM
            sig_handler(signal.SIGTERM, None)
            assert seen_sigterm == ["sigterm"]
        assert signal.getsignal(signal.SIGTERM) == prev_sigterm

        # Sequential Telemetry.init contexts in one process keep global providers live.
        _Ok200Handler.captured_paths.clear()
        with Telemetry.init("batch-worker-2", environ=env, log_level=logging.INFO) as tel3:
            assert tel3.enabled is True
            otel_trace.get_tracer("seq").start_span("second-cycle").end()
            assert tel3.force_flush() is True
        assert "/v1/traces" in _Ok200Handler.captured_paths

        # Subprocess verifies explicit environ={} ignores host OTEL_* and headers.
        clean_env = {k: v for k, v in os.environ.items() if not k.startswith("OTEL_")}
        clean_env["OTEL_RESOURCE_ATTRIBUTES"] = "leaked.host.attr=forbidden"
        clean_env["OTEL_EXPORTER_OTLP_HEADERS"] = "X-Host-Leak=forbidden-hdr"
        clean_env["AMBIENT_LEAK_TOKEN"] = "host-ambient-secret-123"
        code = (
            "from infra2_sdk.telemetry import Telemetry, redact\n"
            f"t = Telemetry.init('iso-svc', environ={{'ENVIRONMENT': 'local_test', "
            f"'OTEL_SERVICE_NAME': 'iso-svc', 'OTEL_EXPORTER_OTLP_ENDPOINT': '{endpoint}'}}, "
            "log_level=None)\n"
            "attrs = dict(t.tracer_provider.resource.attributes)\n"
            "assert 'leaked.host.attr' not in attrs, attrs\n"
            "assert 'host-ambient-secret-123' in redact('host-ambient-secret-123')\n"
            "t.shutdown()\n"
        )
        sub = subprocess.run(
            [sys.executable, "-c", code],
            env=clean_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert sub.returncode == 0, sub.stderr + sub.stdout
    finally:
        srv.shutdown()
        srv.server_close()

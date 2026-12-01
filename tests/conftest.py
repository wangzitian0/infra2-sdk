"""Shared pytest isolation fixtures for global logging, OTel, and redaction state."""

from __future__ import annotations

import logging
import sys
from collections.abc import Iterator

import pytest

from infra2_sdk import _core, _telemetry_runtime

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

        with _telemetry_runtime._GLOBAL_LOCK:
            if _telemetry_runtime._ACTIVE_GLOBAL is not None:
                active, _ = _telemetry_runtime._ACTIVE_GLOBAL
                active.shutdown()
            _telemetry_runtime._ACTIVE_GLOBAL = None
        _reset_otel_globals()

        with _core._REDACTION_LOCK:
            _core._REGISTERED_SENSITIVE_KEYS.clear()
            _core._REGISTERED_SENSITIVE_KEYS.update(saved_keys)
            _core._REDACTION_SNAPSHOT = saved_snapshot

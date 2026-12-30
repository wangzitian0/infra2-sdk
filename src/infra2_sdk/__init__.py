"""Clean MECE config, telemetry, analytics, HTTP, service, storage, auth, LLM, jobs, notify,
delivery, testkit."""

from __future__ import annotations

import importlib as _importlib
from types import ModuleType as _ModuleType
from typing import TYPE_CHECKING as _TYPE_CHECKING
from typing import Any as _Any

if _TYPE_CHECKING:
    from infra2_sdk import (
        analytics,
        auth,
        config,
        delivery,
        http,
        jobs,
        llm,
        notify,
        service,
        storage,
        telemetry,
        testkit,
    )

    __version__: str

__all__ = (
    "config",
    "telemetry",
    "analytics",
    "http",
    "service",
    "storage",
    "auth",
    "llm",
    "jobs",
    "notify",
    "delivery",
    "testkit",
)

_SUBMODULES = frozenset(__all__)


def __getattr__(name: str) -> _Any:
    if name == "__version__":
        from importlib.metadata import PackageNotFoundError, version

        try:
            resolved = version("infra2-sdk")
        except PackageNotFoundError:  # pragma: no cover
            resolved = "0.0.0"
        globals()["__version__"] = resolved
        return resolved
    if name in _SUBMODULES:
        mod: _ModuleType = _importlib.import_module(f"{__name__}.{name}")
        globals()[name] = mod
        return mod
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted([*__all__, "__version__"])

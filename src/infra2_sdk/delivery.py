"""Delivery stage cell policies, runtime hooks manifest validation, and health polling."""

from __future__ import annotations

import argparse as _argparse
import functools as _functools
import json as _json
import math as _math
import re as _re
import sys as _sys
import time as _time
from collections.abc import Callable as _Callable
from collections.abc import Mapping as _Mapping
from collections.abc import Sequence as _Sequence
from datetime import UTC as _UTC
from datetime import datetime as _datetime
from importlib import resources as _importlib_resources
from pathlib import Path as _Path
from types import MappingProxyType as _MappingProxyType
from typing import TYPE_CHECKING as _TYPE_CHECKING
from typing import Any as _Any
from typing import Literal as _Literal
from urllib import error as _urllib_error
from urllib import request as _urllib_request

from pydantic import Field as _Field
from pydantic import field_validator as _field_validator
from pydantic import model_validator as _model_validator

from infra2_sdk import _schema_gate
from infra2_sdk._core import (
    ContractModel as _ContractModel,
)
from infra2_sdk._core import (
    default_user_agent as _default_user_agent,
)
from infra2_sdk._core import (
    parse_iso_utc as _parse_iso_utc,
)
from infra2_sdk._core import (
    redact_value as _redact_value,
)
from infra2_sdk._core import (
    require_contract_version as _require_contract_version,
)
from infra2_sdk._core import (
    sensitive_shared_env_names as _sensitive_shared_env_names,
)
from infra2_sdk._core import (
    validate_http_url as _validate_http_url,
)

_POLICY_VERSION = 1
_HOOKS_SCHEMA_VERSION = 3
_HEX_SHA_RE = _re.compile(r"^[0-9a-fA-F]{7,64}$")

_INFRA_FORBIDDEN_HOOK_ENV_NAMES: frozenset[str] = frozenset(
    {
        "GITHUB_TOKEN",
        "GH_TOKEN",
    }
)
_FORBIDDEN_HOOK_ENV_PREFIXES: tuple[str, ...] = (
    "AWS_",
    "CLOUDFLARE_",
    "DOKPLOY_",
    "INFRA2_SECRET_",
    "OP_",
    "PRIVATE_",
    "SECRET_",
    "SSH_",
    "VAULT_",
)

_NeedKind = _Literal[
    "code",
    "recorded_llm",
    "running_service",
    "real_llm",
    "staging_data",
    "real_provider",
]
_CODE_ONLY_NEEDS: frozenset[str] = frozenset({"code", "recorded_llm"})
_ENV_NAME_RE = _re.compile(r"\A[A-Z][A-Z0-9_]*\Z")


def _forbidden_hook_env_names() -> frozenset[str]:
    return _INFRA_FORBIDDEN_HOOK_ENV_NAMES | _sensitive_shared_env_names()


def _validate_hook_env_names(names: tuple[str, ...], *, label: str = "manifest") -> tuple[str, ...]:
    forbidden = _forbidden_hook_env_names()
    seen: set[str] = set()
    for name in names:
        if not _ENV_NAME_RE.fullmatch(name):
            raise ValueError(f"invalid env var {name!r} in runtime hooks {label}")
        if name in seen:
            raise ValueError(f"duplicate env var {name!r} in runtime hooks {label}")
        seen.add(name)
        if name in forbidden or name.startswith(_FORBIDDEN_HOOK_ENV_PREFIXES):
            raise ValueError(f"forbidden sensitive env var {name!r} in runtime hooks manifest")
    return names


class CellPolicy(_ContractModel):
    """Typed delivery policy definition for one pipeline cell from ``stages.yaml``."""

    stage: str
    phase: str
    stage_id: str
    owner: _Literal["app", "platform"]
    check_list: str | tuple[str, ...] | None = None
    trigger: str
    budget_seconds: int
    scale: str
    enforcement: _Literal["blocks", "reports"]
    stop_on_fail: bool
    capabilities: tuple[_NeedKind, ...] = ()

    @_field_validator("check_list", mode="before")
    @classmethod
    def _coerce_check_list(cls, value: _Any) -> str | tuple[str, ...] | None:
        if isinstance(value, list):
            return tuple(str(x) for x in value)
        return value


@_functools.cache
def _load_stages_cached() -> tuple[_Mapping[str, _Any], _Mapping[str, CellPolicy]]:
    import yaml

    raw_text = (
        _importlib_resources.files("infra2_sdk.data")
        .joinpath("stages.yaml")
        .read_text(encoding="utf-8")
    )
    doc = yaml.safe_load(raw_text)
    if not isinstance(doc, dict):
        raise ValueError("stages.yaml root must be a mapping")
    _require_contract_version(
        doc.get("policy_version"), _POLICY_VERSION, label="stages.yaml policy"
    )
    raw_stages = dict(doc.get("stages") or {})
    raw_cells = doc.get("cells")
    if not isinstance(raw_cells, dict) or not raw_cells:
        raise ValueError("stages.yaml must define cells")
    cells: dict[str, CellPolicy] = {}
    for name, spec in raw_cells.items():
        policy = CellPolicy.model_validate(spec)
        if raw_stages and policy.stage_id not in raw_stages:
            raise ValueError(f"stages.yaml cell {name!r} references unknown stage_id")
        cells[str(name)] = policy
    frozen_cells = _MappingProxyType(cells)
    payload = _MappingProxyType(
        {
            "bootstrap_cap_seconds": int(doc.get("bootstrap_cap_seconds", 120)),
        }
    )
    return payload, frozen_cells


if _TYPE_CHECKING:
    CELL_POLICIES: _Mapping[str, CellPolicy]


def _cell_policies() -> _Mapping[str, CellPolicy]:
    return _load_stages_cached()[1]


def __getattr__(name: str) -> _Any:
    if name == "CELL_POLICIES":
        return _cell_policies()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class _OverrideReason(_ContractModel):
    """Structured exception metadata explaining an explicit cell override or deactivation."""

    reason: str
    issue: str = ""
    expires_at: _datetime | None = None

    @_field_validator("reason")
    @classmethod
    def _require_reason(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("override reason must not be blank")
        return text

    @_field_validator("expires_at", mode="before")
    @classmethod
    def _coerce_expires(cls, value: _Any) -> _datetime | None:
        if value is None:
            return None
        return _parse_iso_utc(value)

    def is_active(self, now: _datetime | None = None) -> bool:
        if self.expires_at is None:
            return True
        current = now or _datetime.now(_UTC)
        current = (
            current.replace(tzinfo=_UTC) if current.tzinfo is None else current.astimezone(_UTC)
        )
        return self.expires_at > current


class _CellOverrides(_ContractModel):
    """Explicit cell additions and removals for one CheckRow."""

    add: dict[str, _OverrideReason] = _Field(default_factory=dict)
    remove: dict[str, _OverrideReason] = _Field(default_factory=dict)

    @_field_validator("add", "remove")
    @classmethod
    def _validate_cells(cls, value: dict[str, _OverrideReason]) -> dict[str, _OverrideReason]:
        known = _cell_policies()
        unknown = sorted(set(value) - set(known))
        if unknown:
            raise ValueError(f"cells override references unknown cells: {', '.join(unknown)}")
        return value

    @_model_validator(mode="after")
    def _disjoint_add_remove(self) -> _CellOverrides:
        overlap = sorted(set(self.add) & set(self.remove))
        if overlap:
            raise ValueError(f"cells cannot both add and remove: {', '.join(overlap)}")
        return self


class CheckRow(_ContractModel):
    """One executable verification step declared in Schema v3 runtime-hooks.manifest.json."""

    id: str
    argv: tuple[str, ...]
    needs: tuple[_NeedKind, ...] = ("code",)
    writes: bool = False
    accepts_scale: bool = False
    timeout_seconds: int = 60
    bootstrap: str = ""
    required_env: tuple[str, ...] = ()
    optional_env: tuple[str, ...] = ()
    checkout_lineage: bool = False
    cells: _CellOverrides = _Field(default_factory=_CellOverrides)
    off: _OverrideReason | None = None

    def resolve_cells(self, *, now: _datetime | None = None) -> tuple[str, ...]:
        """Derive the ordered delivery cells in which this CheckRow should execute."""
        return _resolve_check_cells(self, now=now)

    @_field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        text = value.strip()
        if not text or not text.replace("-", "").replace("_", "").isalnum():
            raise ValueError(f"invalid check id {value!r}")
        return text

    @_field_validator("argv")
    @classmethod
    def _validate_argv(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value or any(not str(part).strip() for part in value):
            raise ValueError("check argv must be a non-empty list of strings")
        return value

    @_field_validator("timeout_seconds")
    @classmethod
    def _validate_timeout(cls, value: int) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError("timeout_seconds must be a positive integer")
        return value

    @_field_validator("required_env", "optional_env")
    @classmethod
    def _validate_env_names(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _validate_hook_env_names(value, label="check")

    @_model_validator(mode="after")
    def _validate_env_overlap(self) -> CheckRow:
        if overlap := sorted(set(self.required_env) & set(self.optional_env)):
            raise ValueError(
                f"check {self.id!r} env var(s) in both required and optional: {overlap}"
            )
        return self


class RuntimeHooksManifest(_ContractModel):
    """Schema v3 runtime-hooks.manifest.json contract."""

    schema_version: int = _HOOKS_SCHEMA_VERSION
    service: str
    artifacts_dir: str = ".artifacts/hooks"
    required_env: tuple[str, ...] = ()
    optional_env: tuple[str, ...] = ()
    checks: tuple[CheckRow, ...]

    @_field_validator("schema_version", mode="before")
    @classmethod
    def _validate_schema_version(cls, value: _Any) -> int:
        return _require_contract_version(
            value, _HOOKS_SCHEMA_VERSION, label="runtime-hooks manifest"
        )

    @_field_validator("service", "artifacts_dir")
    @classmethod
    def _validate_non_empty(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("service and artifacts_dir must not be empty")
        return text

    @_field_validator("required_env", "optional_env")
    @classmethod
    def _validate_env_names(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _validate_hook_env_names(value, label="manifest")

    @_model_validator(mode="after")
    def _validate_manifest(self) -> RuntimeHooksManifest:
        if overlap := sorted(set(self.required_env) & set(self.optional_env)):
            raise ValueError(f"env var(s) declared in both required and optional: {overlap}")
        if not self.checks:
            raise ValueError("runtime-hooks manifest must declare at least one check")
        ids = [c.id for c in self.checks]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate check id in runtime-hooks manifest")
        for check in self.checks:
            if check.off is None and not check.resolve_cells():
                raise ValueError(f"check {check.id!r} resolves to no delivery cells")
        return self

    @classmethod
    def from_file(cls, path: str | _Path) -> RuntimeHooksManifest:
        """Load and validate a runtime-hooks.manifest.json file."""
        raw = _json.loads(_Path(path).read_text(encoding="utf-8"))
        return cls.model_validate(raw)


_DELIVERY_NS = dict(globals())
for _model_cls in (CellPolicy, _OverrideReason, _CellOverrides, CheckRow, RuntimeHooksManifest):
    _model_cls.model_rebuild(_types_namespace=_DELIVERY_NS)


def _resolve_check_cells(
    check: CheckRow,
    *,
    now: _datetime | None = None,
) -> tuple[str, ...]:
    """Derive the ordered delivery cells in which a CheckRow should execute."""
    active_policies = _cell_policies()
    current_time = now or _datetime.now(_UTC)
    if check.off is not None and check.off.is_active(current_time):
        return ()
    needed = set(check.needs)
    resolved: set[str] = set()

    for cell_name, policy in active_policies.items():
        if check.id == "smoke":
            if check.writes and policy.stage == "prod":
                continue
            if policy.check_list == "smoke" and needed <= set(policy.capabilities):
                resolved.add(cell_name)
            continue
        if policy.owner != "app" or not (needed <= set(policy.capabilities)):
            continue
        if check.writes and policy.stage == "prod":
            continue
        if needed <= _CODE_ONLY_NEEDS and not (set(policy.capabilities) <= _CODE_ONLY_NEEDS):
            continue
        if check.writes and policy.scale == "read_only":
            continue
        if not check.accepts_scale and policy.scale == "full" and policy.stage != "schedule":
            continue
        resolved.add(cell_name)

    for cell_name, override in check.cells.remove.items():
        if override.is_active(current_time):
            resolved.discard(cell_name)

    for cell_name, override in check.cells.add.items():
        if not override.is_active(current_time):
            continue
        policy = active_policies[cell_name]
        if policy.owner == "platform" and policy.check_list != "smoke":
            raise ValueError(f"check {check.id!r} cannot add platform-owned cell {cell_name!r}")
        if check.writes and policy.stage == "prod":
            raise ValueError(f"check {check.id!r} has writes=True and cannot run in prod")
        if not (needed <= set(policy.capabilities)):
            missing = sorted(needed - set(policy.capabilities))
            raise ValueError(
                f"check {check.id!r} requires {missing} which cell {cell_name!r} lacks"
            )
        resolved.add(cell_name)

    order = list(active_policies)
    return tuple(sorted(resolved, key=order.index))


_HttpGet = _Callable[[str, float], tuple[int, bytes]]


class _HealthPollResult(_ContractModel):
    ok: bool
    attempts: int
    status_code: int | None = None
    observed_version: str = ""
    detail: str = ""


class _NoRedirectHandler(_urllib_request.HTTPRedirectHandler):
    def redirect_request(self, req: _Any, fp: _Any, code: int, msg: str, hdrs: _Any, newurl: str):
        return None


_MAX_HEALTH_BODY_BYTES = 1_048_576


def _default_http_get(url: str, timeout_seconds: float) -> tuple[int, bytes]:
    req = _urllib_request.Request(
        url,
        headers={
            "User-Agent": _default_user_agent(),
            "Accept": "application/json",
        },
        method="GET",
    )
    opener = _urllib_request.build_opener(_NoRedirectHandler())
    try:
        with opener.open(req, timeout=timeout_seconds) as resp:  # noqa: S310
            return (int(resp.status), resp.read(_MAX_HEALTH_BODY_BYTES))
    except _urllib_error.HTTPError as exc:
        with exc:
            body = exc.read(_MAX_HEALTH_BODY_BYTES) if hasattr(exc, "read") else b""
            return (int(exc.code), body)


def _version_matches(expected: str, candidates: _Sequence[str]) -> bool:
    exp = expected.strip()
    if not exp:
        return True
    exp_is_sha = bool(_HEX_SHA_RE.fullmatch(exp))
    for raw in candidates:
        cand = raw.strip()
        if not cand:
            continue
        if cand == exp:
            return True
        if exp_is_sha and _HEX_SHA_RE.fullmatch(cand):
            exp_l = exp.lower()
            cand_l = cand.lower()
            if cand_l.startswith(exp_l) or exp_l.startswith(cand_l):
                return True
    return False


def _poll_until_healthy(
    url: str,
    *,
    expected_version: str | None = None,
    timeout_seconds: float = 60.0,
    request_timeout_seconds: float = 5.0,
    interval_seconds: float = 2.0,
    http_get: _HttpGet | None = None,
    monotonic: _Callable[[], float] = _time.monotonic,
    sleep: _Callable[[float], None] = _time.sleep,
) -> _HealthPollResult:
    _validate_http_url(url, label="poll url")
    for label, val in (
        ("timeout_seconds", timeout_seconds),
        ("request_timeout_seconds", request_timeout_seconds),
        ("interval_seconds", interval_seconds),
    ):
        if isinstance(val, bool) or not _math.isfinite(val) or val <= 0:
            raise ValueError(f"{label} must be positive")

    getter: _HttpGet = _default_http_get if http_get is None else http_get
    deadline = monotonic() + timeout_seconds
    attempts = 0
    last_status: int | None = None
    last_version = ""
    last_detail = ""

    while True:
        attempts += 1
        remaining = deadline - monotonic()
        effective_timeout = min(request_timeout_seconds, max(0.1, remaining))
        try:
            status_code, body = getter(url, effective_timeout)
            last_status = status_code
            payload: _Mapping[str, _Any] = {}
            json_valid = False
            if body:
                try:
                    parsed = _json.loads(body.decode("utf-8", errors="replace"))
                    if isinstance(parsed, _Mapping):
                        payload = parsed
                        json_valid = True
                except _json.JSONDecodeError:
                    payload = {}
            version_candidates = [
                str(payload.get(k) or "").strip()
                for k in ("service_version", "version", "git_sha")
                if str(payload.get(k) or "").strip()
            ]
            last_version = version_candidates[0] if version_candidates else ""
            if status_code == 200:
                status_val = str(payload.get("status") or "").strip().lower()
                if not json_valid:
                    last_detail = "invalid health JSON"
                elif payload.get("ok") is False:
                    last_detail = "ok=false"
                elif status_val in {"unhealthy", "not_ready", "fail", "failed", "error", "down"}:
                    last_detail = f"status={status_val}"
                elif not (
                    payload.get("ok") is True
                    or status_val in {"healthy", "ready", "alive", "ok", "pass"}
                ):
                    last_detail = "missing positive health indicator"
                elif not expected_version or _version_matches(expected_version, version_candidates):
                    return _HealthPollResult(
                        ok=True,
                        attempts=attempts,
                        status_code=status_code,
                        observed_version=last_version,
                        detail="ok",
                    )
                else:
                    last_detail = (
                        f"version mismatch: expected {expected_version!r}, "
                        f"got {version_candidates!r}"
                    )
            else:
                last_detail = f"HTTP {status_code}"
        except Exception as exc:  # noqa: BLE001
            last_status = None
            last_detail = _redact_value(exc)

        remaining = deadline - monotonic()
        if remaining <= 0:
            return _HealthPollResult(
                ok=False,
                attempts=attempts,
                status_code=last_status,
                observed_version=last_version,
                detail=last_detail or "health poll timed out",
            )
        sleep(min(interval_seconds, remaining))


def _main(argv: _Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``python -m infra2_sdk.delivery`` subcommands."""
    arg_list = list(_sys.argv[1:] if argv is None else argv)
    if arg_list and arg_list[0] == "check-schema":
        return _schema_gate.run_check_schema_cli(arg_list[1:])

    parser = _argparse.ArgumentParser(prog="python -m infra2_sdk.delivery")
    sub = parser.add_subparsers(dest="command", required=True)

    chk = sub.add_parser("check-hooks", help="Validate runtime-hooks.manifest.json.")
    chk.add_argument("manifest", help="Path to runtime-hooks.manifest.json")

    poll_p = sub.add_parser("poll", help="Poll a live HTTP health endpoint until convergence.")
    poll_p.add_argument("--url", required=True)
    poll_p.add_argument("--expected-version")
    poll_p.add_argument("--timeout-seconds", type=float, default=60.0)
    poll_p.add_argument("--interval-seconds", type=float, default=2.0)

    sub.add_parser("check-schema", help="Run PostgreSQL schema/enum/Alembic pre-deploy gate.")

    args = parser.parse_args(arg_list)
    try:
        if args.command == "check-hooks":
            manifest = RuntimeHooksManifest.from_file(args.manifest)
            resolved = {c.id: c.resolve_cells() for c in manifest.checks}
            print(_json.dumps({"service": manifest.service, "checks": resolved}, sort_keys=True))
            return 0

        res = _poll_until_healthy(
            args.url,
            expected_version=args.expected_version,
            timeout_seconds=args.timeout_seconds,
            interval_seconds=args.interval_seconds,
        )
        print(_json.dumps(res.to_dict(), sort_keys=True))
        return 0 if res.ok else 1
    except (ValueError, OSError) as exc:
        print(f"error: {_redact_value(exc)}", file=_sys.stderr)
        return 1


def __dir__() -> list[str]:
    return sorted(__all__)


__all__ = (
    "CELL_POLICIES",
    "CellPolicy",
    "CheckRow",
    "RuntimeHooksManifest",
)

if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_main())

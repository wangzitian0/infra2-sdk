"""Delivery stage cell policies, runtime hooks manifest validation, health/surface probing,
and process-group hook execution."""

from __future__ import annotations

import argparse
import functools
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal

from pydantic import Field, field_validator, model_validator

from infra2_sdk import _runner, _schema_gate
from infra2_sdk._core import (
    API_HEALTH_PATH,
    ENV_NAME_RE,
    HEALTH_PATH,
    ContractModel,
    compute_backoff_delay,
    default_user_agent,
    parse_iso_utc,
    parse_retry_after,
    redact_url,
    redact_value,
    require_contract_version,
    sensitive_shared_env_names,
    validate_http_url,
    validate_positive_float,
)
from infra2_sdk._runner import Step, StepResult, run_checks

_POLICY_VERSION = 1
_HOOKS_SCHEMA_VERSION = 3
_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_HTTP_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
_UNHEALTHY_STATUSES = frozenset(
    {"unhealthy", "degraded", "not_ready", "fail", "failed", "error", "down"}
)
_HEALTHY_STATUSES = frozenset({"healthy", "ready", "alive", "ok", "pass"})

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

_NeedKind = Literal[
    "code",
    "running_service",
    "real_llm",
    "staging_data",
    "real_provider",
]
_CODE_ONLY_NEEDS: frozenset[str] = frozenset({"code"})


def _forbidden_hook_env_names() -> frozenset[str]:
    return _INFRA_FORBIDDEN_HOOK_ENV_NAMES | sensitive_shared_env_names()


def _validate_hook_env_names(names: tuple[str, ...], *, label: str = "manifest") -> tuple[str, ...]:
    forbidden = _forbidden_hook_env_names()
    seen: set[str] = set()
    for name in names:
        if not ENV_NAME_RE.fullmatch(name):
            raise ValueError(f"invalid env var {name!r} in runtime hooks {label}")
        if name in seen:
            raise ValueError(f"duplicate env var {name!r} in runtime hooks {label}")
        seen.add(name)
        if name in forbidden or name.startswith(_FORBIDDEN_HOOK_ENV_PREFIXES):
            raise ValueError(f"forbidden sensitive env var {name!r} in runtime hooks manifest")
    return names


class CellPolicy(ContractModel):
    """Typed delivery policy definition for one pipeline cell from ``stages.yaml``."""

    stage: str
    phase: str
    stage_id: str
    owner: Literal["app", "platform"]
    check_list: str | tuple[str, ...] | None = None
    trigger: str
    budget_seconds: int
    scale: str
    enforcement: Literal["blocks", "reports"]
    stop_on_fail: bool
    capabilities: tuple[_NeedKind, ...] = ()

    @field_validator("check_list", mode="before")
    @classmethod
    def _coerce_check_list(cls, value: Any) -> str | tuple[str, ...] | None:
        if isinstance(value, list):
            return tuple(str(x) for x in value)
        return value


@functools.cache
def _load_stages_cached() -> tuple[Mapping[str, Any], Mapping[str, CellPolicy]]:
    import yaml

    raw_text = (
        resources.files("infra2_sdk.data").joinpath("stages.yaml").read_text(encoding="utf-8")
    )
    doc = yaml.safe_load(raw_text)
    if not isinstance(doc, dict):
        raise ValueError("stages.yaml root must be a mapping")
    require_contract_version(doc.get("policy_version"), _POLICY_VERSION, label="stages.yaml policy")
    raw_stages = doc.get("stages") or {}
    if not isinstance(raw_stages, Mapping):
        raise ValueError("stages.yaml: 'stages' must be a mapping")
    raw_flows = doc.get("operational_flows") or {}
    if not isinstance(raw_flows, Mapping):
        raise ValueError("stages.yaml: 'operational_flows' must be a mapping")
    raw_cells = doc.get("cells")
    if not isinstance(raw_cells, dict) or not raw_cells:
        raise ValueError("stages.yaml must define cells")
    known_stage_ids = set(raw_stages) | set(raw_flows)
    cells: dict[str, CellPolicy] = {}
    for name, spec in raw_cells.items():
        policy = CellPolicy.model_validate(spec)
        if known_stage_ids and policy.stage_id not in known_stage_ids:
            raise ValueError(f"stages.yaml cell {name!r} references unknown stage_id")
        cells[str(name)] = policy
    frozen_cells = MappingProxyType(cells)
    stages = MappingProxyType(
        {
            str(k): MappingProxyType(dict(v)) if isinstance(v, Mapping) else v
            for k, v in raw_stages.items()
        }
    )
    operational_flows = MappingProxyType(
        {
            str(k): MappingProxyType(dict(v)) if isinstance(v, Mapping) else v
            for k, v in raw_flows.items()
        }
    )
    payload = MappingProxyType(
        {
            "policy_version": int(doc["policy_version"]),
            "bootstrap_cap_seconds": int(doc.get("bootstrap_cap_seconds", 120)),
            "stages": stages,
            "operational_flows": operational_flows,
        }
    )
    return payload, frozen_cells


if TYPE_CHECKING:
    CELL_POLICIES: Mapping[str, CellPolicy]
    STAGE_METADATA: Mapping[str, Any]
    TRAIN_SLOT_CELLS: Mapping[str, tuple[str, ...]]

# The release train starts after this stage: it runs the cells of each later stage and of each
# flow. The cells of this stage and of the stage before it run in a git hook and in CI.
_MERGE_STAGE = "github_ci.merge_authority"


def _cell_policies() -> Mapping[str, CellPolicy]:
    return _load_stages_cached()[1]


@functools.cache
def _train_slot_cells() -> Mapping[str, tuple[str, ...]]:
    """Each slot that the release train runs, with its cells, in the order of ``stages.yaml``.

    A slot is the ``check_list`` of a cell when it is one name: the App fills that cell. A cell
    with a list of checks is a platform cell and has no slot.
    """
    metadata, cells = _load_stages_cached()
    stages = metadata["stages"]
    merge_order = int(stages[_MERGE_STAGE]["order"])
    slots: dict[str, list[str]] = {}
    for cell, policy in cells.items():
        stage = stages.get(policy.stage_id)  # a flow has no row in ``stages``
        if isinstance(policy.check_list, str) and (
            stage is None or int(stage["order"]) > merge_order
        ):
            slots.setdefault(policy.check_list, []).append(cell)
    return MappingProxyType({slot: tuple(found) for slot, found in slots.items()})


def __getattr__(name: str) -> Any:
    if name == "CELL_POLICIES":
        return _cell_policies()
    if name == "STAGE_METADATA":
        return _load_stages_cached()[0]
    if name == "TRAIN_SLOT_CELLS":
        return _train_slot_cells()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class _OverrideReason(ContractModel):
    """Structured exception metadata explaining an explicit cell override or deactivation."""

    reason: str
    issue: str = ""
    expires_at: datetime | None = None

    @field_validator("reason")
    @classmethod
    def _require_reason(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("override reason must not be blank")
        return text

    @field_validator("expires_at", mode="before")
    @classmethod
    def _coerce_expires(cls, value: Any) -> datetime | None:
        if value is None:
            return None
        return parse_iso_utc(value)

    def is_active(self, now: datetime | None = None) -> bool:
        if self.expires_at is None:
            return True
        current = now or datetime.now(UTC)
        current = current.replace(tzinfo=UTC) if current.tzinfo is None else current.astimezone(UTC)
        return self.expires_at > current


_RETIRED_CELLS: frozenset[str] = frozenset(
    {
        "local.operation",
        "local.post",
        "ci.operation",
        "ci.post",
        "preview.pre",
        "preview.operation",
    }
)


class _CellOverrides(ContractModel):
    """Explicit cell additions and removals for one CheckRow."""

    add: dict[str, _OverrideReason] = Field(default_factory=dict)
    remove: dict[str, _OverrideReason] = Field(default_factory=dict)

    @field_validator("add", "remove")
    @classmethod
    def _validate_cells(cls, value: dict[str, _OverrideReason]) -> dict[str, _OverrideReason]:
        known = _cell_policies()
        unknown = sorted(set(value) - set(known))
        if unknown:
            raise ValueError(f"cells override references unknown cells: {', '.join(unknown)}")
        return dict(value)

    @model_validator(mode="after")
    def _disjoint_add_remove(self) -> _CellOverrides:
        overlap = sorted(set(self.add) & set(self.remove))
        if overlap:
            raise ValueError(f"cells cannot both add and remove: {', '.join(overlap)}")
        return self


def _validate_cell_target(
    check_id: str,
    needed: set[str],
    writes: bool,
    cell_name: str,
    policy: CellPolicy,
) -> None:
    if policy.owner == "platform" and policy.check_list != "smoke":
        raise ValueError(f"check {check_id!r} cannot add platform-owned cell {cell_name!r}")
    if writes and policy.stage == "prod":
        raise ValueError(f"check {check_id!r} has writes=True and cannot run in prod")
    if not (needed <= set(policy.capabilities)):
        missing = sorted(needed - set(policy.capabilities))
        raise ValueError(f"check {check_id!r} requires {missing} which cell {cell_name!r} lacks")


class CheckRow(ContractModel):
    """One executable verification step declared in Schema v3 runtime-hooks.manifest.json."""

    id: str
    argv: tuple[str, ...]
    needs: tuple[_NeedKind, ...] = ("code",)
    writes: bool = False
    report_only: _OverrideReason | None = None
    accepts_scale: bool = False
    timeout_seconds: int = 60
    bootstrap: str = ""
    required_env: tuple[str, ...] = ()
    optional_env: tuple[str, ...] = ()
    checkout_lineage: bool = False
    cells: _CellOverrides | tuple[str, ...] = Field(default_factory=_CellOverrides)
    off: _OverrideReason | None = None

    def resolve_cells(self, *, now: datetime | None = None) -> tuple[str, ...]:
        """Derive the ordered delivery cells in which this CheckRow should execute."""
        return _resolve_check_cells(self, now=now)

    @field_validator("cells", mode="before")
    @classmethod
    def _coerce_cells(cls, value: Any) -> Any:
        if value is None:
            return _CellOverrides()
        if isinstance(value, (_CellOverrides, Mapping)):
            return value
        if isinstance(value, str | bytes) or not isinstance(value, Sequence):
            raise ValueError("cells must be a sequence of cell names or an override mapping")
        known = _cell_policies()
        items: list[str] = []
        seen: set[str] = set()
        for raw_cell in value:
            if not isinstance(raw_cell, str):
                raise ValueError(f"cell name must be a string, got {type(raw_cell).__name__}")
            name = raw_cell.strip()
            if name not in known:
                raise ValueError(f"cells references unknown cells: {name}")
            if name in seen:
                raise ValueError(f"duplicate cell {name!r} in cells")
            seen.add(name)
            items.append(name)
        return tuple(items)

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        text = value.strip()
        if not text or not text.replace("-", "").replace("_", "").isalnum():
            raise ValueError(f"invalid check id {value!r}")
        return text

    @field_validator("argv")
    @classmethod
    def _validate_argv(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value or any(not str(part).strip() for part in value):
            raise ValueError("check argv must be a non-empty list of strings")
        return value

    @field_validator("timeout_seconds")
    @classmethod
    def _validate_timeout(cls, value: int) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError("timeout_seconds must be a positive integer")
        return value

    @field_validator("required_env", "optional_env")
    @classmethod
    def _validate_env_names(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _validate_hook_env_names(value, label="check")

    @model_validator(mode="after")
    def _validate_report_only(self) -> CheckRow:
        # The bootstrap entries of a cell are shared and a failed one ends the run.
        if self.report_only and self.bootstrap:
            raise ValueError(f"check {self.id!r} is report_only and cannot declare a bootstrap")
        return self

    @model_validator(mode="after")
    def _validate_env_overlap(self) -> CheckRow:
        if overlap := sorted(set(self.required_env) & set(self.optional_env)):
            raise ValueError(
                f"check {self.id!r} env var(s) in both required and optional: {overlap}"
            )
        if isinstance(self.cells, tuple):
            policies = _cell_policies()
            needed = set(self.needs)
            for cell_name in self.cells:
                _validate_cell_target(self.id, needed, self.writes, cell_name, policies[cell_name])
        return self


# The default checks of the SDK (#324). A manifest gets them only with ``inherit: "sdk"``. Each
# one polls the health route that infra2 reads, so each of the six train cells has a check.
# ``smoke`` (the ``*.operation`` cells) waits for the release of the deploy. ``health`` (the
# cells after a deploy and ``scheduled_audit``) reads the health only.
_POLL_HEALTH = (
    'url="${APP_URL:?APP_URL is not set}"; '
    'exec python3 -m infra2_sdk.delivery poll --url "${url%/}/api/health"'
)
# A poll prints only at its end. It ends before a runner stops a check that prints nothing
# (`STALL_SECONDS`), so a failed poll prints its reason.
_SMOKE_POLL_SECONDS = int(_runner.STALL_SECONDS) - 10
_DEFAULT_CHECKS: tuple[Mapping[str, Any], ...] = (
    {
        "id": "smoke",
        "argv": (
            "sh",
            "-c",
            f'{_POLL_HEALTH} --expected-version "${{APP_VERSION_REF:?APP_VERSION_REF is not set}}"'
            f" --timeout-seconds {_SMOKE_POLL_SECONDS} --interval-seconds 5",
        ),
        "needs": ("running_service",),
        "timeout_seconds": _SMOKE_POLL_SECONDS + 20,
        "required_env": ("APP_URL",),
    },
    {
        "id": "health",
        "argv": ("sh", "-c", f"{_POLL_HEALTH} --timeout-seconds 20 --interval-seconds 2"),
        "needs": ("running_service",),
        "timeout_seconds": 30,
        "required_env": ("APP_URL",),
    },
)


class _SchemaCheckSpec(ContractModel):
    """App-declared PostgreSQL schema gate metadata for ``check-schema``."""

    metadata: str | None = None
    imports: tuple[str, ...] = ()
    alembic_config: str | None = None
    sql_migrations_dir: str | None = None
    ignore_tables: tuple[str, ...] = ()
    image_repository: str | None = None

    @field_validator("metadata")
    @classmethod
    def _validate_metadata(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = value.strip()
        module_name, sep, attr_path = text.partition(":")
        if not sep or not module_name.strip() or not attr_path.strip():
            raise ValueError(f"schema_check.metadata must be 'module:attr', not {value!r}")
        return text

    @field_validator("imports")
    @classmethod
    def _validate_imports(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        cleaned = tuple(item.strip() for item in value)
        if any(not item for item in cleaned):
            raise ValueError("schema_check.imports entries must be non-empty")
        return cleaned

    @field_validator("alembic_config", "sql_migrations_dir", "image_repository")
    @classmethod
    def _validate_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = value.strip()
        if not text:
            raise ValueError("schema_check optional string fields must not be blank")
        return text

    @field_validator("ignore_tables")
    @classmethod
    def _validate_ignore_tables(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for table_name in value:
            _schema_gate._qualified_table(table_name)
        return tuple(item.strip() for item in value)

    @model_validator(mode="after")
    def _require_target(self) -> _SchemaCheckSpec:
        if (
            self.metadata is None
            and self.alembic_config is None
            and self.sql_migrations_dir is None
        ):
            raise ValueError(
                "schema_check requires metadata, alembic_config, or sql_migrations_dir"
            )
        return self


class RuntimeHooksManifest(ContractModel):
    """Schema v3 runtime-hooks.manifest.json contract.

    ``inherit: "sdk"`` puts the default checks of the SDK before the checks of the manifest. A
    check of the manifest with the id of a default check replaces it.
    """

    schema_version: int = _HOOKS_SCHEMA_VERSION
    service: str
    artifacts_dir: str = ".artifacts/hooks"
    required_env: tuple[str, ...] = ()
    optional_env: tuple[str, ...] = ()
    inherit: Literal["sdk"] | None = None
    schema_check: _SchemaCheckSpec | None = None
    checks: tuple[CheckRow, ...]

    @model_validator(mode="before")
    @classmethod
    def _inherit_default_checks(cls, data: Any) -> Any:
        if not isinstance(data, Mapping) or data.get("inherit") != "sdk":
            return data
        own = data.get("checks") or ()
        if not isinstance(own, (list, tuple)):
            return data  # The validation of `checks` names the wrong type.
        # The ids as `CheckRow` keeps them: without spaces at the ends.
        own_ids = {
            c.id
            if isinstance(c, CheckRow)
            else c["id"].strip()
            if isinstance(c, Mapping) and isinstance(c.get("id"), str)
            else None
            for c in own
        }
        # A manifest that is read again holds the default checks as its own: no second copy.
        defaults = [dict(row) for row in _DEFAULT_CHECKS if row["id"] not in own_ids]
        return {**data, "checks": (*defaults, *own)}

    @field_validator("schema_version", mode="before")
    @classmethod
    def _validate_schema_version(cls, value: Any) -> int:
        return require_contract_version(
            value, _HOOKS_SCHEMA_VERSION, label="runtime-hooks manifest"
        )

    @field_validator("service", "artifacts_dir")
    @classmethod
    def _validate_non_empty(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("service and artifacts_dir must not be empty")
        return text

    @field_validator("required_env", "optional_env")
    @classmethod
    def _validate_env_names(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _validate_hook_env_names(value, label="manifest")

    @model_validator(mode="after")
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
    def _strip_unknown_override(cls, raw: Any) -> Any:
        if not isinstance(raw, Mapping):
            return raw
        allowed = set(_OverrideReason.model_fields)
        return {k: v for k, v in raw.items() if k in allowed}

    @classmethod
    def _strip_unknown_fields(cls, raw: Mapping[str, Any]) -> dict[str, Any]:
        top = {k: v for k, v in raw.items() if k in cls.model_fields}
        if isinstance(sc := top.get("schema_check"), Mapping):
            sc_allowed = set(_SchemaCheckSpec.model_fields)
            top["schema_check"] = {k: v for k, v in sc.items() if k in sc_allowed}
        if isinstance(checks := top.get("checks"), Sequence) and not isinstance(
            checks, str | bytes
        ):
            row_allowed = set(CheckRow.model_fields)
            ov_allowed = set(_CellOverrides.model_fields)
            cleaned_checks: list[Any] = []
            for item in checks:
                if not isinstance(item, Mapping):
                    cleaned_checks.append(item)
                    continue
                row = {k: v for k, v in item.items() if k in row_allowed}
                for key in ("off", "report_only"):
                    if key in row:
                        row[key] = cls._strip_unknown_override(row[key])
                if isinstance(cells := row.get("cells"), Mapping):
                    cleaned_cells = {k: v for k, v in cells.items() if k in ov_allowed}
                    for bucket in ("add", "remove"):
                        if isinstance(bmap := cleaned_cells.get(bucket), Mapping):
                            cleaned_cells[bucket] = {
                                ck: cls._strip_unknown_override(cv)
                                for ck, cv in bmap.items()
                                if ck not in _RETIRED_CELLS
                            }
                    row["cells"] = cleaned_cells
                elif isinstance(cells, Sequence) and not isinstance(cells, str | bytes):
                    kept = [
                        c for c in cells if not (isinstance(c, str) and c.strip() in _RETIRED_CELLS)
                    ]
                    if cells and not kept and row.get("off") is None:
                        row["off"] = {"reason": "retired delivery cell"}
                    row["cells"] = kept
                cleaned_checks.append(row)
            top["checks"] = cleaned_checks
        return top

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any], *, strict: bool = True) -> RuntimeHooksManifest:
        """Validate a runtime hooks manifest mapping.

        An unknown key or a retired cell is an error, so a misspelled key (``write`` for
        ``writes``) fails where it is read. ``strict=False`` strips them: use it only to read a
        manifest that another repository wrote with another SDK version.
        """
        if not isinstance(raw, Mapping):
            raise ValueError(f"{cls.__name__} requires a mapping")
        data = raw if strict else cls._strip_unknown_fields(raw)
        return cls.model_validate(data)

    @classmethod
    def from_file(cls, path: str | Path, *, strict: bool = True) -> RuntimeHooksManifest:
        """Load and validate a runtime-hooks.manifest.json file (see ``from_dict``)."""
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.from_dict(raw, strict=strict)


_DELIVERY_NS = dict(globals())
for _model_cls in (
    CellPolicy,
    _OverrideReason,
    _CellOverrides,
    _SchemaCheckSpec,
    CheckRow,
    RuntimeHooksManifest,
):
    _model_cls.model_rebuild(_types_namespace=_DELIVERY_NS)


def run_hook_process(
    argv: Sequence[str],
    *,
    timeout_seconds: float,
    env: Mapping[str, str] | None = None,
    cwd: str | Path = ".",
    stall_seconds: float = _runner.STALL_SECONDS,
) -> tuple[int, str, str, str]:
    """Execute one hook command in an isolated process group, killing the group on exit.

    Returns ``(exit_code, stdout, stderr, timeout_kind)``, where ``timeout_kind`` is
    ``""`` on normal exit, ``"overall"`` when ``timeout_seconds`` elapses, or
    ``"stall"`` when ``stall_seconds`` elapses with no output.
    """
    args = [str(part) for part in argv]
    if not args or any(not part.strip() for part in args):
        raise ValueError("argv must be a non-empty sequence of non-blank strings")
    timeout = validate_positive_float(timeout_seconds, label="timeout_seconds")
    stall = validate_positive_float(stall_seconds, label="stall_seconds", allow_zero=True)
    return _runner.run_step(
        args,
        timeout=timeout,
        env=os.environ if env is None else env,
        cwd=Path(cwd),
        stall_seconds=stall,
    )


def _resolve_check_cells(
    check: CheckRow,
    *,
    now: datetime | None = None,
) -> tuple[str, ...]:
    """Derive the ordered delivery cells in which a CheckRow should execute."""
    active_policies = _cell_policies()
    order = list(active_policies)
    current_time = now or datetime.now(UTC)
    if check.off is not None and check.off.is_active(current_time):
        return ()
    needed = set(check.needs)
    if isinstance(check.cells, tuple):
        unknown = sorted(set(check.cells) - set(active_policies))
        if unknown:
            raise ValueError(f"check {check.id!r} references unknown cells: {', '.join(unknown)}")
        for cell_name in check.cells:
            _validate_cell_target(
                check.id, needed, check.writes, cell_name, active_policies[cell_name]
            )
        return tuple(sorted(set(check.cells), key=order.index))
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
        resolved.add(cell_name)

    for cell_name, override in check.cells.remove.items():
        if override.is_active(current_time):
            resolved.discard(cell_name)

    for cell_name, override in check.cells.add.items():
        if not override.is_active(current_time):
            continue
        policy = active_policies[cell_name]
        _validate_cell_target(check.id, needed, check.writes, cell_name, policy)
        resolved.add(cell_name)

    return tuple(sorted(resolved, key=order.index))


_HttpGetResult = tuple[int, bytes] | tuple[int, bytes, Mapping[str, str]]
_HttpGet = Callable[[str, float], _HttpGetResult]


class _HealthPollResult(ContractModel):
    ok: bool
    attempts: int
    status_code: int | None = None
    observed_version: str = ""
    detail: str = ""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, hdrs: Any, newurl: str):
        return None


_MAX_HEALTH_BODY_BYTES = 1_048_576


def _default_http_get(
    url: str, timeout_seconds: float, *, include_headers: bool = False
) -> _HttpGetResult:
    status, body, headers = _default_http_request(url, timeout_seconds)
    return (status, body, headers) if include_headers else (status, body)


_DEFAULT_HTTP_GET_IMPL = _default_http_get


def _parse_expect_status(
    items: Sequence[str],
) -> tuple[tuple[str, str, tuple[int, ...]], ...]:
    parsed: list[tuple[str, str, tuple[int, ...]]] = []
    for raw in items:
        text = raw.strip()
        method_raw, sep1, rest = text.partition(":")
        path_raw, sep2, codes_raw = rest.partition("=")
        method = method_raw.strip().upper()
        path = path_raw.strip()
        if not sep1 or not sep2 or method not in _HTTP_METHODS or not path.startswith("/"):
            raise ValueError(f"invalid --expect-status {raw!r}; expected METHOD:/path=CODE[,CODE2]")
        codes: list[int] = []
        for token in codes_raw.split(","):
            part = token.strip()
            if not part.isdigit():
                raise ValueError(f"invalid status code {part!r} in --expect-status {raw!r}")
            code = int(part)
            if not (100 <= code <= 599):
                raise ValueError(f"status code {code} out of 100..599 range in {raw!r}")
            codes.append(code)
        if not codes:
            raise ValueError(f"missing expected status code(s) in --expect-status {raw!r}")
        parsed.append((method, path, tuple(dict.fromkeys(codes))))
    return tuple(parsed)


def _version_matches_exact(expected: str, payload: Mapping[str, Any]) -> tuple[bool, list[str]]:
    exp = expected.strip()
    candidates = [
        str(payload.get(k) or "").strip()
        for k in ("service_version", "version")
        if str(payload.get(k) or "").strip()
        and str(payload.get(k) or "").strip().lower() != "unknown"
    ]
    if not exp:
        return True, candidates
    return any(cand == exp for cand in candidates), candidates


def _sha_matches_hex(expected_sha: str, candidates: Sequence[str]) -> bool:
    exp_l = expected_sha.strip().lower()
    if not _HEX_SHA_RE.fullmatch(exp_l):
        return False
    for raw in candidates:
        cand_l = raw.strip().lower()
        if not cand_l or cand_l == "unknown" or not _HEX_SHA_RE.fullmatch(cand_l):
            continue
        if cand_l == exp_l or cand_l.startswith(exp_l) or exp_l.startswith(cand_l):
            return True
    return False


def _poll_until_healthy(
    url: str,
    *,
    expected_version: str | None = None,
    expected_sha: str | None = None,
    expected_digest: str | None = None,
    timeout_seconds: float = 60.0,
    request_timeout_seconds: float = 5.0,
    interval_seconds: float = 2.0,
    http_get: _HttpGet | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> _HealthPollResult:
    res = _probe_surface(
        url=url,
        expected_version=expected_version,
        expected_sha=expected_sha,
        expected_digest=expected_digest,
        timeout_seconds=timeout_seconds,
        request_timeout_seconds=request_timeout_seconds,
        interval_seconds=interval_seconds,
        http_get=http_get,
        quiet=True,
        monotonic=monotonic,
        sleep=sleep,
    )
    base = (res.get("targets") or {}).get("base") or {}
    return _HealthPollResult(
        ok=bool(res["ok"]),
        attempts=int(res["attempts"]),
        status_code=base.get("status_code"),
        observed_version=str(base.get("observed_version") or ""),
        detail="ok"
        if res["ok"]
        else str(base.get("detail") or res.get("detail") or "health poll timed out"),
    )


# ENVIRONMENT of a check: the tier of the first word of the `stage_id` of its cell
# (`scheduled_audit` is `staging.provider_regression`, so it runs as staging).
_STAGE_TIER = {
    "local": "local_test",
    "github_ci": "github_ci",
    "preview": "preview",
    "staging": "staging",
    "prod": "production",
}


def _run_cell_cli(
    cell: str,
    *,
    manifest_path: Path,
    cwd: Path,
    app_url: str | None,
    version_ref: str,
    json_path: Path | None,
    environ: Mapping[str, str],
) -> int:
    """``delivery run``: the default pipeline of an App for one cell (#324 Slice 9)."""
    metadata, cells = _load_stages_cached()
    if cell not in cells:
        raise ValueError(f"unknown cell {cell!r}; cells: {', '.join(sorted(cells))}")
    policy = cells[cell]
    if policy.owner != "app":
        raise ValueError(f"cell {cell} belongs to the platform: infra2 runs it")
    if "running_service" in policy.capabilities and not (app_url or "").strip():
        raise ValueError(f"cell {cell} checks a running service: give --app-url")
    if not cwd.is_dir():
        raise ValueError(f"--cwd {cwd} is not a directory")
    manifest_path = manifest_path if manifest_path.is_absolute() else cwd / manifest_path
    started = time.monotonic()
    manifest = RuntimeHooksManifest.from_file(manifest_path)
    rows = [c for c in manifest.checks if cell in c.resolve_cells()]
    # The check of the SDK: the manifest is valid for this SDK version.
    results = [
        StepResult(
            "hooks",
            True,
            0,
            time.monotonic() - started,
            f"{manifest_path.name}: {len(manifest.checks)} checks, {len(rows)} in {cell}",
        )
    ]
    budget = min(sum(r.timeout_seconds for r in rows), policy.budget_seconds) if rows else 0
    if not rows:
        # A cell with no check of the App is red: nothing of the App was checked.
        results.append(StepResult("checks", False, 1, 0.0, f"the manifest has no check for {cell}"))
    else:
        # A report-only check does not fail the cell, also not by a variable that it lacks.
        # An expired `report_only` blocks again, like an expired `off`.
        now = datetime.now(UTC)
        reports = {
            r.id
            for r in rows
            if policy.enforcement == "blocks"
            and r.report_only is not None
            and r.report_only.is_active(now)
        }
        if len(reports) == len(rows):
            results.append(
                StepResult(
                    "checks", False, 1, 0.0, f"every check of {cell} is report_only: none blocks"
                )
            )
        required = tuple(
            dict.fromkeys(
                [
                    *manifest.required_env,
                    *(e for r in rows if r.id not in reports for e in r.required_env),
                ]
            )
        )
        # A check that lacks a variable does not run: it must not pass without its input.
        given = {**environ, **({"APP_URL": app_url.strip()} if app_url else {})}
        lacking = {
            r.id: ", ".join(names)
            for r in rows
            if r.id in reports
            and (names := [e for e in r.required_env if not given.get(e, "").strip()])
        }
        optional = tuple(
            dict.fromkeys(
                e
                for e in [
                    *manifest.optional_env,
                    *(e for r in rows for e in r.optional_env),
                    *(e for r in rows if r.id in reports for e in r.required_env),
                ]
                if e not in required
            )
        )
        extra = {
            "HOOK_CELL": cell,
            "HOOK_POLICY_VERSION": str(_POLICY_VERSION),
            "HOOK_ARTIFACTS_DIR": manifest.artifacts_dir,
            # The tier of the stage, as in infra2: never the ENVIRONMENT of the caller.
            "ENVIRONMENT": _STAGE_TIER[policy.stage_id.split(".", 1)[0]],
            "APP_VERSION_REF": version_ref,
            "HOOK_SLOT": cell,
            **({"APP_URL": app_url.strip()} if app_url else {}),
            **({"HOOK_SCALE": policy.scale} if any(r.accepts_scale for r in rows) else {}),
        }
        try:
            # --app-url gives APP_URL, also to a check that requires it.
            env = _runner.hook_env(given, required=required, optional=optional, extra=extra)
        except ValueError as exc:
            results.append(StepResult("env", False, 2, 0.0, str(exc)))
        else:
            results += run_checks(
                [
                    Step(r.id, r.argv, r.timeout_seconds, r.id in reports)
                    for r in rows
                    if r.id not in lacking
                ],
                bootstrap=[r.bootstrap for r in rows],
                bootstrap_cap_seconds=float(metadata["bootstrap_cap_seconds"]),
                budget_seconds=budget,
                stop_on_fail=policy.stop_on_fail,
                env=env,
                cwd=cwd,
            )
            results += [
                StepResult(
                    check_id,
                    False,
                    2,
                    0.0,
                    f"not run: missing required hook env: {names}",
                    ran=False,
                    report_only=True,
                )
                for check_id, names in lacking.items()
            ]
    passed = all(r.passed for r in results if not r.report_only)
    report_failures = [r.id for r in results if r.report_only and not r.passed]
    seconds = time.monotonic() - started
    for r in results:
        line = f"{'PASS' if r.passed else 'FAIL'} {r.id} {r.seconds:.1f}s"
        if r.report_only and not r.passed:
            line += " (report only)"
        print(f"{line} {r.detail}".rstrip())
        if not r.passed:
            for tail in (r.stdout_tail, r.stderr_tail):
                if tail.strip():
                    print("  " + tail.strip().replace("\n", "\n  "))
    print(
        f"{cell}: {'passed' if passed else 'failed'} ({len(rows)} checks of {manifest.service}, "
        f"{seconds:.1f} s of {policy.budget_seconds} s)"
    )
    if json_path is not None:
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(
            json.dumps(
                {
                    "cell": cell,
                    "service": manifest.service,
                    "passed": passed,
                    "report_failures": report_failures,
                    "budget_seconds": budget,
                    "seconds": round(seconds, 3),
                    "checks": [r.to_dict() for r in results],
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    return 0 if passed else 1


_INHERIT_HINT = '"inherit": "sdk"'


def _inherited_ids(manifest: RuntimeHooksManifest) -> list[str]:
    """The ids of the checks of ``manifest`` that are default checks of the SDK."""
    if manifest.inherit is None:
        return []
    defaults = {row["id"]: CheckRow(**row) for row in _DEFAULT_CHECKS}
    return [c.id for c in manifest.checks if defaults.get(c.id) == c]


def _train_slot_problems(manifest: RuntimeHooksManifest) -> list[str]:
    """Return actionable errors for any empty train cell in ``manifest``."""
    train_cells = [cell for cells in _train_slot_cells().values() for cell in cells]
    by_cell: dict[str, list[CheckRow]] = {cell: [] for cell in train_cells}
    for check in manifest.checks:
        if check.off is not None and check.off.is_active(datetime.now(UTC)):
            continue
        for cell in check.resolve_cells():
            if cell in by_cell:
                by_cell[cell].append(check)
    problems: list[str] = []
    hint = f", or set {_INHERIT_HINT}" if manifest.inherit is None else ""
    for cell in train_cells:
        if by_cell[cell]:
            now = datetime.now(UTC)
            if _cell_policies()[cell].enforcement == "blocks" and all(
                c.report_only is not None and c.report_only.is_active(now) for c in by_cell[cell]
            ):
                problems.append(f"cell {cell!r} has only report_only checks: none blocks")
            continue
        if cell.endswith(".operation"):
            problems.append(
                f"cell {cell!r} has no check: declare a check with id='smoke' "
                f"and needs=['running_service']{hint}"
            )
        else:
            problems.append(f"cell {cell!r} has no check: declare one{hint}")
    return problems


def _budget_problems(manifest: RuntimeHooksManifest) -> list[str]:
    """Return errors for individual or per-cell aggregate check timeouts exceeding cell budgets."""
    policies = _cell_policies()
    now = datetime.now(UTC)
    problems: list[str] = []
    by_cell: dict[str, list[CheckRow]] = {}
    for check in manifest.checks:
        if check.off is not None and check.off.is_active(now):
            continue
        cells = check.resolve_cells(now=now)
        if not cells:
            continue
        for cell in cells:
            by_cell.setdefault(cell, []).append(check)
        max_budget = max(policies[cell].budget_seconds for cell in cells)
        if check.timeout_seconds > max_budget:
            problems.append(
                f"check {check.id!r} timeout_seconds={check.timeout_seconds}s exceeds "
                f"max resolved cell budget {max_budget}s"
            )
        else:
            for cell in cells:
                cell_budget = policies[cell].budget_seconds
                if check.timeout_seconds > cell_budget:
                    problems.append(
                        f"check {check.id!r} timeout_seconds={check.timeout_seconds}s exceeds "
                        f"cell {cell!r} budget {cell_budget}s"
                    )
    for cell in policies:
        active = by_cell.get(cell, ())
        if not active:
            continue
        total = sum(c.timeout_seconds for c in active)
        cell_budget = policies[cell].budget_seconds
        if total > cell_budget:
            problems.append(
                f"cell {cell!r} aggregate timeout_seconds={total}s exceeds "
                f"cell budget {cell_budget}s"
            )
    return problems


def _script_path_problems(manifest: RuntimeHooksManifest, cwd: Path) -> list[str]:
    """Verify direct .py/.sh script arguments exist relative to ``cwd`` or its ancestors."""
    problems: list[str] = []
    search_roots = (cwd, cwd.parent, cwd.parent.parent)
    for check in manifest.checks:
        if check.off is not None and check.off.is_active(datetime.now(UTC)):
            continue
        skip_next = False
        for token in check.argv:
            if skip_next:
                skip_next = False
                continue
            if token in {"-c", "--code"}:
                skip_next = True
                continue
            if (
                token.startswith("-")
                or any(ch in token for ch in ("$", "=", "*", " "))
                or not token.endswith((".py", ".sh"))
            ):
                continue
            candidate = Path(token)
            if candidate.is_absolute():
                exists = candidate.is_file()
            else:
                exists = any((root / candidate).is_file() for root in search_roots)
            if not exists:
                problems.append(f"check {check.id!r}: script {token!r} not found under {cwd}")
    return problems


def _run_doctor(
    cwd: Path,
    env_manifest_path: Path,
    hooks_manifest_path: Path,
    *,
    as_json: bool = False,
) -> int:
    """Validate an App's environment and hooks manifests against SDK and infra2 train rules."""
    base = cwd.resolve()
    env_file = env_manifest_path if env_manifest_path.is_absolute() else (base / env_manifest_path)
    hooks_file = (
        hooks_manifest_path if hooks_manifest_path.is_absolute() else (base / hooks_manifest_path)
    )

    results: list[dict[str, Any]] = []

    def _record(check_id: str, ok: bool, detail: str) -> None:
        results.append({"id": check_id, "ok": ok, "detail": detail})

    if not env_file.is_file():
        _record("env_manifest", False, f"missing file: {env_file}")
    else:
        try:
            from infra2_sdk.config import EnvironmentManifest

            env_manifest = EnvironmentManifest.from_file(env_file)
            offline_errors = env_manifest.validate_offline()
            if offline_errors:
                _record("env_manifest", False, "; ".join(offline_errors))
            else:
                _record(
                    "env_manifest",
                    True,
                    f"{env_manifest.source} ({len(env_manifest.fields)} fields)",
                )
        except (ValueError, OSError) as exc:
            _record("env_manifest", False, redact_value(exc))

    hooks_manifest: RuntimeHooksManifest | None = None
    if not hooks_file.is_file():
        _record("hooks_manifest", False, f"missing file: {hooks_file}")
    else:
        try:
            hooks_manifest = RuntimeHooksManifest.from_file(hooks_file)
            _record(
                "hooks_manifest",
                True,
                f"{hooks_manifest.service} ({len(hooks_manifest.checks)} checks)",
            )
        except (ValueError, OSError) as exc:
            _record("hooks_manifest", False, redact_value(exc))

    if hooks_manifest is None:
        _record("hooks_train_slots", False, "skipped: hooks_manifest invalid or missing")
        _record("hooks_budgets", False, "skipped: hooks_manifest invalid or missing")
        _record("hooks_scripts", False, "skipped: hooks_manifest invalid or missing")
    else:
        slot_errors = _train_slot_problems(hooks_manifest)
        _record(
            "hooks_train_slots",
            not slot_errors,
            "each train cell has a check" if not slot_errors else "; ".join(slot_errors),
        )
        budget_errors = _budget_problems(hooks_manifest)
        _record(
            "hooks_budgets",
            not budget_errors,
            "all cell timeouts within stage budgets"
            if not budget_errors
            else "; ".join(budget_errors),
        )
        script_errors = _script_path_problems(hooks_manifest, base)
        _record(
            "hooks_scripts",
            not script_errors,
            "all referenced script paths exist" if not script_errors else "; ".join(script_errors),
        )

    passed = all(item["ok"] for item in results)
    if as_json:
        print(json.dumps({"passed": passed, "checks": results}, indent=2, sort_keys=True))
    else:
        for item in results:
            tag = "PASS" if item["ok"] else "FAIL"
            print(f"{tag}  {item['id']}: {item['detail']}")
        print(f"doctor: {'passed' if passed else 'failed'}")
    return 0 if passed else 1


def _default_http_request(
    url: str,
    timeout_seconds: float,
    *,
    method: str = "GET",
    body: bytes | None = None,
) -> tuple[int, bytes, Mapping[str, str]]:
    headers: dict[str, str] = {
        "User-Agent": default_user_agent(),
        "Accept": "application/json",
    }
    data = body
    if method in {"POST", "PUT", "PATCH"}:
        if data is None:
            data = b"{}"
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        url,
        data=data,
        headers=headers,
        method=method,
    )
    opener = urllib.request.build_opener(_NoRedirectHandler())
    try:
        with opener.open(req, timeout=timeout_seconds) as resp:  # noqa: S310
            resp_body = resp.read(_MAX_HEALTH_BODY_BYTES)
            return int(resp.status), resp_body, dict(resp.headers)
    except urllib.error.HTTPError as exc:
        with exc:
            resp_body = exc.read(_MAX_HEALTH_BODY_BYTES) if hasattr(exc, "read") else b""
            return int(exc.code), resp_body, dict(exc.headers or {})


def _parse_surface_components(items: Sequence[str]) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for raw in items:
        name, sep, url = raw.partition("=")
        comp_name = name.strip()
        comp_url = url.strip()
        if not sep or not comp_name or not comp_url:
            raise ValueError(f"invalid --component {raw!r}; expected NAME=URL")
        validate_http_url(comp_url, label=f"component {comp_name!r} url")
        if comp_name == "base" or comp_name in parsed:
            raise ValueError(f"duplicate or reserved component name {comp_name!r}")
        parsed[comp_name] = comp_url
    return parsed


def _health_probe_urls(target_url: str) -> tuple[str, ...]:
    from urllib.parse import urlsplit

    path = urlsplit(target_url).path.rstrip("/")
    if path.endswith((API_HEALTH_PATH, HEALTH_PATH, ".json")):
        return (target_url,)
    base = target_url.rstrip("/")
    if not path:
        return (f"{base}{API_HEALTH_PATH}", f"{base}{HEALTH_PATH}")
    return (f"{base}{API_HEALTH_PATH}", f"{base}{HEALTH_PATH}", target_url)


def _surface_root_url(base_url: str) -> str:
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(base_url)
    cleaned_path = parts.path.rstrip("/")
    for suffix in (API_HEALTH_PATH, HEALTH_PATH):
        if cleaned_path.endswith(suffix):
            cleaned_path = cleaned_path[: -len(suffix)]
            break
    return urlunsplit((parts.scheme, parts.netloc, cleaned_path.rstrip("/"), "", "")).rstrip("/")


def _identity_field(payload: Mapping[str, Any], field: str) -> str:
    """Return a stripped identity field of a health payload, 'unknown' counting as missing."""
    val = str(payload.get(field) or "").strip()
    return "" if val.lower() == "unknown" else val


def _evaluate_surface_health(
    target_url: str,
    *,
    is_base: bool,
    has_base: bool,
    expected_version: str | None,
    expected_sha: str | None,
    expected_digest: str | None,
    timeout_seconds: float,
    http_get: _HttpGet | None = None,
) -> tuple[dict[str, Any], float | None]:
    use_default = http_get is None and _default_http_get is _DEFAULT_HTTP_GET_IMPL
    getter: _HttpGet = _default_http_get if http_get is None else http_get
    candidates = _health_probe_urls(target_url)
    last_status: int | None = None
    last_body = b""
    last_headers: Mapping[str, str] = {}
    probed_url = candidates[0]
    for idx, cand in enumerate(candidates):
        probed_url = cand
        raw_resp = (
            _default_http_get(cand, timeout_seconds, include_headers=True)
            if use_default
            else getter(cand, timeout_seconds)
        )
        if len(raw_resp) == 3:
            status_code, body, headers = raw_resp
        else:
            status_code, body = raw_resp
            headers = {}
        last_status, last_body, last_headers = status_code, body, headers
        if idx + 1 < len(candidates) and status_code in (404, 405):
            continue
        break

    payload: Mapping[str, Any] = {}
    json_valid = False
    if last_body:
        try:
            parsed = json.loads(last_body.decode("utf-8", errors="replace"))
            if isinstance(parsed, Mapping):
                payload = parsed
                json_valid = True
        except json.JSONDecodeError:
            payload = {}

    ver_ok, version_candidates = (
        _version_matches_exact(expected_version, payload)
        if expected_version
        else _version_matches_exact("", payload)
    )
    git_sha = _identity_field(payload, "git_sha")
    sha_candidates = [git_sha] if git_sha else []
    observed_version = (
        sha_candidates[0]
        if sha_candidates and not version_candidates
        else (version_candidates[0] if version_candidates else "")
    )
    if not observed_version and sha_candidates:
        observed_version = sha_candidates[0]
    digest_val = _identity_field(payload, "image_digest")
    retry_after: float | None = None
    ok = False
    detail = ""

    if last_status == 200:
        status_val = str(payload.get("status") or "").strip().lower()
        has_version_manifest_component = (
            not is_base
            and "ok" not in payload
            and not status_val
            and (bool(expected_version or expected_sha) or (not has_base and bool(expected_digest)))
            and bool(version_candidates or sha_candidates or digest_val)
        )
        if not json_valid:
            detail = "invalid health JSON"
        elif payload.get("ok") is False:
            detail = "ok=false"
        elif status_val in _UNHEALTHY_STATUSES:
            detail = f"status={status_val}"
        elif not (
            payload.get("ok") is True
            or status_val in _HEALTHY_STATUSES
            or has_version_manifest_component
        ):
            detail = "missing positive health indicator"
        elif expected_version and not ver_ok:
            detail = f"version mismatch: expected {expected_version!r}, got {version_candidates!r}"
        elif (
            expected_digest and (is_base or not has_base) and digest_val != expected_digest.strip()
        ):
            detail = (
                f"digest mismatch: expected {expected_digest.strip()!r}, got {digest_val!r}"
                if digest_val
                else f"missing image_digest for expected {expected_digest.strip()!r}"
            )
        elif expected_sha:
            if not sha_candidates:
                detail = f"missing sha for expected {expected_sha!r}"
            elif not _sha_matches_hex(expected_sha, sha_candidates):
                detail = f"sha mismatch: expected {expected_sha!r}, got {sha_candidates!r}"
            else:
                ok = True
                detail = "ok"
        else:
            ok = True
            detail = "ok"
    else:
        detail = f"HTTP {last_status}"
        if last_status == 429:
            retry_after = parse_retry_after(last_headers)

    return (
        {
            "ok": ok,
            "url": redact_url(probed_url),
            "status_code": last_status,
            "observed_version": observed_version,
            "detail": redact_value(detail),
        },
        retry_after,
    )


def _probe_surface(
    *,
    url: str | None = None,
    components: Mapping[str, str] | None = None,
    expected_version: str | None = None,
    expected_sha: str | None = None,
    expected_digest: str | None = None,
    expect_statuses: Sequence[str] = (),
    timeout_seconds: float = 80.0,
    request_timeout_seconds: float = 5.0,
    interval_seconds: float = 5.0,
    as_json: bool = False,
    quiet: bool = False,
    http_get: _HttpGet | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    comp_map = dict(components or {})
    if not url and not comp_map:
        raise ValueError("give --url or at least one --component")
    if expect_statuses and not url:
        raise ValueError("--expect-status requires --url")
    if url:
        validate_http_url(url, label="surface url")
    for comp_name, comp_url in comp_map.items():
        validate_http_url(comp_url, label=f"component {comp_name!r} url")
    if expected_sha is not None and not _HEX_SHA_RE.fullmatch(expected_sha.strip()):
        raise ValueError(f"--expected-sha must be a 7-64 char hex string, not {expected_sha!r}")
    if expected_digest is not None:
        cleaned_dig = expected_digest.strip()
        if not cleaned_dig or cleaned_dig.lower() == "unknown":
            raise ValueError(
                f"--expected-digest must be a concrete digest, not {expected_digest!r}"
            )
    parsed_status_checks = _parse_expect_status(expect_statuses) if expect_statuses else ()
    for label, val in (
        ("timeout_seconds", timeout_seconds),
        ("request_timeout_seconds", request_timeout_seconds),
        ("interval_seconds", interval_seconds),
    ):
        validate_positive_float(val, label=label)

    targets: list[tuple[str, str, bool]] = []
    if url:
        targets.append(("base", url, True))
    for comp_name, comp_url in comp_map.items():
        targets.append((comp_name, comp_url, False))

    deadline = monotonic() + timeout_seconds
    attempts = 0
    rate_limit_streak = 0
    last_targets: dict[str, dict[str, Any]] = {}
    last_status_checks: list[dict[str, Any]] = []

    while True:
        attempts += 1
        remaining = deadline - monotonic()
        eff_timeout = min(request_timeout_seconds, max(0.1, remaining))
        wait_seconds = interval_seconds
        saw_429 = False
        retry_after_max: float | None = None
        current_targets: dict[str, dict[str, Any]] = {}
        current_status_checks: list[dict[str, Any]] = []
        failures: list[str] = []

        for name, target_url, is_base in targets:
            try:
                res, retry_after = _evaluate_surface_health(
                    target_url,
                    is_base=is_base,
                    has_base=bool(url),
                    expected_version=expected_version,
                    expected_sha=expected_sha,
                    expected_digest=expected_digest,
                    timeout_seconds=eff_timeout,
                    http_get=http_get,
                )
            except Exception as exc:  # noqa: BLE001
                res = {
                    "ok": False,
                    "url": redact_url(target_url),
                    "status_code": None,
                    "observed_version": "",
                    "detail": redact_value(exc, extra_secrets=(target_url,)),
                }
                retry_after = None
            current_targets[name] = res
            if res["status_code"] == 429:
                saw_429 = True
                if retry_after is not None:
                    retry_after_max = (
                        retry_after
                        if retry_after_max is None
                        else max(retry_after_max, retry_after)
                    )
            if not res["ok"]:
                failures.append(f"{name}: {res['detail']}")

        if parsed_status_checks and url:
            root_url = _surface_root_url(url)
            for method, path, allowed_codes in parsed_status_checks:
                check_url = f"{root_url}{path}"
                try:
                    sc_status, _sc_body, sc_headers = _default_http_request(
                        check_url, eff_timeout, method=method
                    )
                    if sc_status in allowed_codes:
                        current_status_checks.append(
                            {
                                "ok": True,
                                "method": method,
                                "path": path,
                                "url": redact_url(check_url),
                                "status_code": sc_status,
                                "expected": list(allowed_codes),
                                "detail": "ok",
                            }
                        )
                    else:
                        exp_str = ",".join(str(c) for c in allowed_codes)
                        sc_detail = f"{method} {path} returned HTTP {sc_status}, expected {exp_str}"
                        current_status_checks.append(
                            {
                                "ok": False,
                                "method": method,
                                "path": path,
                                "url": redact_url(check_url),
                                "status_code": sc_status,
                                "expected": list(allowed_codes),
                                "detail": sc_detail,
                            }
                        )
                        failures.append(f"expect_status: {sc_detail}")
                        if sc_status == 429 and (ra := parse_retry_after(sc_headers)) is not None:
                            saw_429 = True
                            retry_after_max = (
                                ra if retry_after_max is None else max(retry_after_max, ra)
                            )
                except Exception as exc:  # noqa: BLE001
                    sc_detail = redact_value(exc, extra_secrets=(check_url,))
                    current_status_checks.append(
                        {
                            "ok": False,
                            "method": method,
                            "path": path,
                            "url": redact_url(check_url),
                            "status_code": None,
                            "expected": list(allowed_codes),
                            "detail": sc_detail,
                        }
                    )
                    failures.append(f"expect_status: {sc_detail}")

        last_targets = current_targets
        last_status_checks = current_status_checks
        if not failures:
            out: dict[str, Any] = {
                "ok": True,
                "attempts": attempts,
                "targets": last_targets,
                "detail": "ok",
            }
            if url:
                out["url"] = redact_url(url)
            if last_status_checks:
                out["status_checks"] = last_status_checks
            return out

        if saw_429:
            rate_limit_streak += 1
            wait_seconds = compute_backoff_delay(
                rate_limit_streak - 1,
                backoff_base=interval_seconds,
                max_backoff=30.0,
                retry_after=retry_after_max,
                jitter=retry_after_max is None,
            )
        else:
            rate_limit_streak = 0

        remaining = deadline - monotonic()
        if remaining <= 0:
            out = {
                "ok": False,
                "attempts": attempts,
                "targets": last_targets,
                "detail": redact_value("; ".join(failures)),
            }
            if url:
                out["url"] = redact_url(url)
            if last_status_checks:
                out["status_checks"] = last_status_checks
            return out

        if not quiet:
            progress_stream = sys.stderr if as_json else sys.stdout
            print(
                f"surface: attempt {attempts} waiting ({redact_value('; '.join(failures))})",
                file=progress_stream,
                flush=True,
            )
        sleep(min(wait_seconds, remaining))


def _add_identity_probe_args(
    parser: argparse.ArgumentParser,
    *,
    timeout_default: float,
    interval_default: float,
) -> None:
    parser.add_argument("--expected-sha", default=None, help="Expected git commit SHA (hex)")
    parser.add_argument("--expected-version", default=None, help="Expected exact service version")
    parser.add_argument("--expected-digest", default=None, help="Expected image digest")
    parser.add_argument("--timeout-seconds", type=float, default=timeout_default)
    parser.add_argument("--interval-seconds", type=float, default=interval_default)


def _main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``python -m infra2_sdk.delivery`` subcommands."""
    arg_list = list(sys.argv[1:] if argv is None else argv)
    if arg_list and arg_list[0] == "check-schema":
        return _schema_gate.run_check_schema_cli(
            arg_list[1:],
            manifest_loader=lambda path: RuntimeHooksManifest.from_file(path).schema_check,
        )
    if arg_list and arg_list[0] == "start-schema":
        return _schema_gate.run_start_schema_cli(
            arg_list[1:],
            manifest_loader=lambda path: RuntimeHooksManifest.from_file(path).schema_check,
        )

    parser = argparse.ArgumentParser(prog="python -m infra2_sdk.delivery")
    sub = parser.add_subparsers(dest="command", required=True)

    chk = sub.add_parser("check-hooks", help="Validate runtime-hooks.manifest.json.")
    chk.add_argument("manifest", help="Path to runtime-hooks.manifest.json")
    chk.add_argument(
        "--strict-train",
        action="store_true",
        help="Require a check in each release-train cell (including smoke id).",
    )

    doc_p = sub.add_parser(
        "doctor",
        help="Validate env.manifest.json and runtime-hooks.manifest.json against platform rules.",
    )
    doc_p.add_argument("--cwd", type=Path, default=Path(), help="App root directory")
    doc_p.add_argument(
        "--env-manifest",
        type=Path,
        default=Path("env.manifest.json"),
        help="env.manifest.json path (relative to --cwd)",
    )
    doc_p.add_argument(
        "--hooks-manifest",
        type=Path,
        default=Path("runtime-hooks.manifest.json"),
        help="runtime-hooks.manifest.json path (relative to --cwd)",
    )
    doc_p.add_argument("--json", action="store_true", help="Emit JSON output")

    poll_p = sub.add_parser("poll", help="Poll a live HTTP health endpoint until convergence.")
    poll_p.add_argument("--url", required=True)
    _add_identity_probe_args(poll_p, timeout_default=60.0, interval_default=2.0)

    surf_p = sub.add_parser(
        "surface",
        help="Probe live App and component health surfaces, version/SHA/digest, and status routes.",
    )
    surf_p.add_argument(
        "--url",
        default=None,
        help="Base URL of the deployed service (defaults to $APP_URL when omitted)",
    )
    surf_p.add_argument(
        "--component",
        action="append",
        dest="components",
        default=[],
        metavar="NAME=URL",
        help="Named component health URL to probe alongside --url (repeatable)",
    )
    _add_identity_probe_args(surf_p, timeout_default=80.0, interval_default=5.0)
    surf_p.add_argument(
        "--expect-status",
        action="append",
        dest="expect_statuses",
        default=[],
        metavar="METHOD:/path=CODE[,CODE2]",
        help="Verify HTTP status code of an additional route under --url (repeatable)",
    )
    surf_p.add_argument("--json", action="store_true", help="Emit JSON-only stdout")

    sub.add_parser("check-schema", help="Run PostgreSQL schema/enum/Alembic pre-deploy gate.")
    sub.add_parser(
        "start-schema",
        help="Run Alembic upgrade head, or verify compatibility and skip on an unknown revision.",
    )

    run_p = sub.add_parser("run", help="Run the checks of one stage cell (local.pre, ci.pre, ...).")
    run_p.add_argument("cell", help="a cell of stages.yaml that the App owns")
    run_p.add_argument(
        "--manifest",
        type=Path,
        default=Path("runtime-hooks.manifest.json"),
        help="relative to --cwd",
    )
    run_p.add_argument("--cwd", type=Path, default=Path())
    run_p.add_argument("--app-url", help="the running App, for a cell that checks a service")
    run_p.add_argument(
        "--version-ref", default="local", help="APP_VERSION_REF of the checks (a tag or a commit)"
    )
    run_p.add_argument("--json", type=Path, help="write the result as JSON")

    args = parser.parse_args(arg_list)
    try:
        if args.command == "doctor":
            return _run_doctor(
                args.cwd,
                args.env_manifest,
                args.hooks_manifest,
                as_json=args.json,
            )
        if args.command == "run":
            return _run_cell_cli(
                args.cell,
                manifest_path=args.manifest,
                cwd=args.cwd,
                app_url=args.app_url,
                version_ref=args.version_ref,
                json_path=args.json,
                environ=os.environ,
            )
        if args.command == "check-hooks":
            manifest = RuntimeHooksManifest.from_file(args.manifest)
            if args.strict_train and (slot_errors := _train_slot_problems(manifest)):
                raise ValueError("; ".join(slot_errors))
            resolved = {c.id: c.resolve_cells() for c in manifest.checks}
            print(
                json.dumps(
                    {
                        "service": manifest.service,
                        "checks": resolved,
                        "inherited": _inherited_ids(manifest),
                    },
                    sort_keys=True,
                )
            )
            return 0
        if args.command == "surface":
            url_from_env = args.url is None
            url = (
                args.url.strip() or None
                if args.url is not None
                else os.environ.get("APP_URL", "").strip() or None
            )
            if args.expected_version is not None:
                expected_version = args.expected_version.strip() or None
            elif url_from_env:
                env_ver = os.environ.get("APP_VERSION_REF", "").strip()
                expected_version = env_ver if env_ver and env_ver != "local" else None
            else:
                expected_version = None

            if args.expected_sha is not None:
                expected_sha = args.expected_sha.strip() or None
            elif url_from_env:
                expected_sha = os.environ.get("APP_COMMIT_SHA", "").strip() or None
            else:
                expected_sha = None

            components = _parse_surface_components(args.components)
            surface_res = _probe_surface(
                url=url,
                components=components,
                expected_version=expected_version,
                expected_sha=expected_sha,
                expected_digest=args.expected_digest,
                expect_statuses=args.expect_statuses,
                timeout_seconds=args.timeout_seconds,
                interval_seconds=args.interval_seconds,
                as_json=args.json,
            )
            print(json.dumps(surface_res, sort_keys=True), flush=True)
            return 0 if surface_res["ok"] else 1

        res = _poll_until_healthy(
            args.url,
            expected_version=args.expected_version,
            expected_sha=args.expected_sha,
            expected_digest=args.expected_digest,
            timeout_seconds=args.timeout_seconds,
            interval_seconds=args.interval_seconds,
        )
        print(json.dumps(res.to_dict(), sort_keys=True))
        return 0 if res.ok else 1
    except (ValueError, OSError) as exc:
        print(f"error: {redact_value(exc)}", file=sys.stderr)
        return 1


def __dir__() -> list[str]:
    return sorted(__all__)


__all__ = (
    "CELL_POLICIES",
    "CellPolicy",
    "CheckRow",
    "RuntimeHooksManifest",
    "STAGE_METADATA",
    "Step",
    "StepResult",
    "TRAIN_SLOT_CELLS",
    "run_checks",
    "run_hook_process",
)

if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_main())

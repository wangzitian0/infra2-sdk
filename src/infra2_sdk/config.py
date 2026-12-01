"""Environment tiers, canonical runtime keys, configuration manifests, and startup checks."""

from __future__ import annotations

import argparse as _argparse
import difflib as _difflib
import hashlib as _hashlib
import json as _json
import os as _os
import re as _re
import sys as _sys
from collections.abc import Collection as _Collection
from collections.abc import Mapping as _Mapping
from collections.abc import Sequence as _Sequence
from pathlib import Path as _Path
from typing import TYPE_CHECKING as _TYPE_CHECKING
from typing import Any as _Any
from typing import Final as _Final

from pydantic import (
    BaseModel as _BaseModel,
)
from pydantic import (
    SecretStr as _SecretStr,
)
from pydantic import (
    field_validator as _field_validator,
)
from pydantic import (
    model_validator as _model_validator,
)

from infra2_sdk._core import (
    ContractModel as _ContractModel,
)
from infra2_sdk._core import (
    EnvironmentTier,
    RuntimeEnvKey,
    resolve_tier,
)
from infra2_sdk._core import (
    canonical_sha256 as _canonical_sha256,
)
from infra2_sdk._core import (
    load_dotted_symbol as _load_dotted_symbol,
)
from infra2_sdk._core import (
    redact_value as _redact_value,
)
from infra2_sdk._core import (
    refresh_redaction as _refresh_redaction,
)
from infra2_sdk._core import (
    require_contract_version as _require_contract_version,
)
from infra2_sdk._core import (
    shared_env_map as _shared_env_map,
)

if _TYPE_CHECKING:
    SHARED_ENV: _Mapping[str, _Mapping[str, str | bool]]

_MANIFEST_CONTRACT_VERSION: _Final[int] = 3
_ENV_VAR_RE = _re.compile(r"\A[A-Z][A-Z0-9_]*\Z")
_MERGE_KEYS = ("required", "has_default", "sensitive", "empty_ok")


def _check_shared_env(manifest: EnvironmentManifest) -> list[str]:
    """Validate manifest field env names against ``shared_env.yaml`` spelling & sensitivity."""
    canonical_by_lower = {
        canonical.lower(): (canonical, bool(meta["sensitive"]))
        for canonical, meta in _shared_env_map().items()
    }

    issues: list[str] = []
    for fld in manifest.fields:
        if not _ENV_VAR_RE.fullmatch(fld.env):
            issues.append(f"{fld.env}: must be uppercase POSIX identifier")
        matched = canonical_by_lower.get(fld.env.lower())
        if matched is not None:
            canonical, expected_sensitive = matched
            if fld.env != canonical:
                issues.append(f"{fld.env}: use canonical spelling {canonical}")
            if expected_sensitive and not fld.sensitive:
                issues.append(f"{fld.env}: shared variable must be marked sensitive=True")
    return issues


class EnvironmentField(_ContractModel):
    """One environment variable declared by an application settings model."""

    field: str
    env: str
    required: bool = False
    has_default: bool = True
    sensitive: bool = False
    empty_ok: bool = False
    group: str = "Application"
    description: str = ""

    @_model_validator(mode="after")
    def _validate_field(self) -> EnvironmentField:
        if not self.field.strip() or not self.env.strip():
            raise ValueError("field and env must be non-empty")
        if self.required and self.empty_ok:
            raise ValueError(f"{self.field}: a required field cannot be empty_ok")
        return self


def _is_secret_annotation(annotation: _Any) -> bool:
    from typing import get_args

    if annotation is None:
        return False
    if annotation is _SecretStr or (
        isinstance(annotation, type) and issubclass(annotation, _SecretStr)
    ):
        return True
    name = getattr(annotation, "__name__", "")
    if isinstance(name, str) and "secret" in name.lower():
        return True
    return any(_is_secret_annotation(arg) for arg in get_args(annotation))


class EnvironmentManifest(_ContractModel):
    """Versioned application configuration contract."""

    source: str
    fields: tuple[EnvironmentField, ...]
    contract_version: int = _MANIFEST_CONTRACT_VERSION

    @_field_validator("contract_version", mode="before")
    @classmethod
    def _check_version(cls, value: _Any) -> int:
        return _require_contract_version(
            value, _MANIFEST_CONTRACT_VERSION, label="environment manifest version"
        )

    @_model_validator(mode="after")
    def _validate_manifest(self) -> EnvironmentManifest:
        if not self.source.strip():
            raise ValueError("source is required")
        owners: dict[str, str] = {}
        for fld in self.fields:
            if (owner := owners.get(fld.env)) is not None:
                raise ValueError(
                    f"environment variable {fld.env!r} is shared by {owner!r} and {fld.field!r}"
                )
            owners[fld.env] = fld.field
        return self

    def _sensitive_env_names(self) -> frozenset[str]:
        """Return declared sensitive environment variable names for redaction SSOT."""
        return frozenset(f.env for f in self.fields if f.sensitive)

    def validate_offline(self) -> list[str]:
        """Return contract violations in this manifest without external infrastructure."""
        errors: list[str] = _check_shared_env(self)
        for f in self.fields:
            if f.sensitive and f.has_default and not f.required and not f.empty_ok:
                errors.append(f"{f.env}: sensitive variable should be required or empty_ok")
        return errors

    def fingerprint(self, environ: _Mapping[str, str] | None = None) -> str:
        """Compute deterministic SHA-256 fingerprint across configured manifest values."""
        env = _os.environ if environ is None else environ
        lines: list[str] = []
        for f in sorted(self.fields, key=lambda item: item.env):
            raw = env.get(f.env)
            if isinstance(raw, str) and raw.strip():
                val = raw if f.sensitive else raw.strip()
                lines.append(f"{f.env}={_hashlib.sha256(val.encode()).hexdigest()}")
        return _canonical_sha256(lines)

    @classmethod
    def from_file(cls, path: str | _Path) -> EnvironmentManifest:
        raw = _json.loads(_Path(path).read_text(encoding="utf-8"))
        return cls.from_dict(raw)

    @classmethod
    def from_model(
        cls,
        model: type[_Any],
        *,
        source: str | None = None,
        overrides: _Mapping[str, _Mapping[str, object]] | None = None,
    ) -> EnvironmentManifest:
        """Extract an EnvironmentManifest from a Pydantic v2 BaseModel."""
        if not (isinstance(model, type) and issubclass(model, _BaseModel)):
            raise TypeError("model must be a Pydantic BaseModel subclass")
        cfg = model.model_config
        prefix = cfg.get("env_prefix", "")
        prefix = prefix if isinstance(prefix, str) else ""
        fields: list[EnvironmentField] = []
        for name, info in model.model_fields.items():
            raw_alias = info.validation_alias
            val_aliases = (
                [raw_alias]
                if isinstance(raw_alias, str)
                else [str(c) for c in getattr(raw_alias, "choices", ()) if isinstance(c, str)]
            )
            canonical = (val_aliases[0] if val_aliases else f"{prefix}{name}").strip().upper()
            extra = info.json_schema_extra if isinstance(info.json_schema_extra, _Mapping) else {}
            required = bool(info.is_required())
            fields.append(
                EnvironmentField(
                    field=str(name),
                    env=str(canonical),
                    required=required,
                    has_default=not required,
                    sensitive=(
                        bool(extra.get("sensitive")) or _is_secret_annotation(info.annotation)
                    ),
                    empty_ok=bool(extra.get("empty_ok", False)),
                    group=str(extra.get("group", "Application")),
                    description=str(info.description or ""),
                )
            )
        if overrides:
            by_name = {f.field: idx for idx, f in enumerate(fields)}
            if unknown := sorted(set(overrides) - set(by_name)):
                raise ValueError(f"overrides name unknown settings fields: {unknown}")
            for name, override in overrides.items():
                changes = dict(override)
                if bad_keys := sorted(set(changes) - set(EnvironmentField.model_fields)):
                    raise ValueError(
                        f"overrides for {name!r} contain unknown field attributes: {bad_keys}"
                    )
                base_data = fields[by_name[name]].model_dump()
                if "required" in changes and "has_default" not in changes:
                    changes["has_default"] = not bool(changes["required"])
                merged_field = {**base_data, **changes}
                fields[by_name[name]] = EnvironmentField.model_validate(merged_field)
        return cls(
            source=source or f"{model.__module__}.{model.__qualname__}",
            fields=tuple(fields),
        )

    @classmethod
    def merge(
        cls,
        manifests: _Sequence[tuple[str, EnvironmentManifest]],
        *,
        source: str,
        exclude: _Collection[str] = (),
    ) -> EnvironmentManifest:
        """Merge several manifests in declaration order, failing on metadata drift."""
        excluded = set(exclude)
        fields: dict[str, EnvironmentField] = {}
        first_owner: dict[str, str] = {}
        for label, manifest in manifests:
            for entry in manifest.fields:
                if entry.env in excluded:
                    continue
                existing = fields.get(entry.env)
                if existing is None:
                    fields[entry.env] = entry
                    first_owner[entry.env] = label
                    continue
                for key in _MERGE_KEYS:
                    if getattr(existing, key) != getattr(entry, key):
                        raise ValueError(
                            f"{source}: {entry.env}.{key} differs between "
                            f"{first_owner[entry.env]!r} and {label!r}"
                        )
        return cls(source=source, fields=tuple(fields.values()))


EnvironmentManifest.model_rebuild(_types_namespace={"EnvironmentField": EnvironmentField})


def assert_env(
    manifest: EnvironmentManifest | str | _Path,
    environ: _Mapping[str, str] | None = None,
) -> EnvironmentManifest:
    """Fail closed when ``environ`` misses required variables and register sensitive keys."""
    if isinstance(manifest, EnvironmentManifest):
        loaded = manifest
        label = loaded.source
    else:
        path = _Path(manifest)
        if not path.is_file():
            raise FileNotFoundError(f"environment manifest {path} is missing")
        loaded = EnvironmentManifest.from_file(path)
        label = str(path)
    if offline_errors := loaded.validate_offline():
        raise ValueError(f"{label}: invalid manifest: {'; '.join(offline_errors)}")
    env = _os.environ if environ is None else environ
    _refresh_redaction(env, extra_sensitive_keys=loaded._sensitive_env_names())
    missing = [
        fld.env
        for fld in loaded.fields
        if fld.required and not (isinstance(val := env.get(fld.env), str) and val.strip())
    ]
    if missing:
        names = ", ".join(sorted(missing))
        raise ValueError(f"{label}: missing {len(missing)} variable(s): {names}")
    return loaded


def _handle_export_or_check(args: _argparse.Namespace, *, check_only: bool) -> int:
    manifest = EnvironmentManifest.from_model(
        _load_dotted_symbol(args.settings, require_type=True), source=args.source
    )
    if offline_errors := manifest.validate_offline():
        for err in offline_errors:
            print(err, file=_sys.stderr)
        return 1
    text = manifest.to_json()
    path: _Path = args.json
    current = path.read_text(encoding="utf-8") if path.exists() else ""
    if current == text:
        return 0
    if check_only:
        _sys.stderr.writelines(
            _difflib.unified_diff(
                current.splitlines(keepends=True),
                text.splitlines(keepends=True),
                fromfile=str(path),
                tofile=f"{path} (generated)",
            )
        )
        print("1 generated file(s) are stale; run `export` to update", file=_sys.stderr)
        return 1
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return 0


def _main(argv: _Sequence[str] | None = None) -> int:
    """CLI entrypoint: ``python -m infra2_sdk.config {export|check} ...``."""
    parser = _argparse.ArgumentParser(prog="python -m infra2_sdk.config")
    sub = parser.add_subparsers(dest="command", required=True)

    for cmd_name in ("export", "check"):
        sp = sub.add_parser(cmd_name)
        sp.add_argument("settings", help="settings class as module:Class")
        sp.add_argument("--source", default=None, help="manifest source label")
        sp.add_argument("--json", type=_Path, required=True, help="manifest JSON path")

    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        return _handle_export_or_check(args, check_only=(args.command == "check"))
    except (
        RuntimeError,
        ValueError,
        TypeError,
        ImportError,
        AttributeError,
        OSError,
    ) as exc:
        print(f"error: {_redact_value(exc)}", file=_sys.stderr)
        return 1


def __getattr__(name: str) -> _Any:
    if name == "SHARED_ENV":
        return _shared_env_map()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(__all__)


__all__ = (
    "EnvironmentField",
    "EnvironmentManifest",
    "EnvironmentTier",
    "RuntimeEnvKey",
    "SHARED_ENV",
    "assert_env",
    "resolve_tier",
)

if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_main())

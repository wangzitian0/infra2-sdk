"""Environment tiers, canonical runtime keys, configuration manifests, and startup checks."""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import re
import sys
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any, Final

from pydantic import BaseModel, SecretStr, field_validator, model_validator

from infra2_sdk._core import (
    ContractModel,
    EnvironmentTier,
    RuntimeEnvKey,
    canonical_sha256,
    load_dotted_symbol,
    redact_value,
    refresh_redaction,
    require_contract_version,
    resolve_tier,
    shared_env_contract,
    shared_env_map,
)

_MANIFEST_CONTRACT_VERSION: Final[int] = 3
_ENV_VAR_RE = re.compile(r"\A[A-Z][A-Z0-9_]*\Z")
_RETIRED_ENV_NAMES: Final[frozenset[str]] = frozenset({"app_env", "image_tag", "service_name"})
_DEPLOYED_TIERS: Final[frozenset[EnvironmentTier]] = frozenset(
    {
        EnvironmentTier.PREVIEW,
        EnvironmentTier.STAGING,
        EnvironmentTier.PRODUCTION,
    }
)


def _check_shared_env(manifest: EnvironmentManifest) -> list[str]:
    """Validate manifest field env names against ``shared_env.yaml`` spelling & sensitivity."""
    canonical_by_lower = {
        canonical.lower(): (canonical, bool(meta["sensitive"]))
        for canonical, meta in shared_env_map().items()
    }

    issues: list[str] = []
    for fld in manifest.fields:
        if fld.env.lower() in _RETIRED_ENV_NAMES:
            issues.append(f"{fld.env}: retired environment variable name")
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


class _EnvironmentField(ContractModel):
    """One environment variable declared by an application settings model."""

    field: str
    env: str
    required: bool = False
    required_in: tuple[EnvironmentTier, ...] = ()
    has_default: bool = True
    sensitive: bool = False
    empty_ok: bool = False
    group: str = "Application"
    description: str = ""

    @field_validator("required_in", mode="before")
    @classmethod
    def _validate_required_in(cls, value: Any) -> tuple[Any, ...]:
        if value is None:
            return ()
        if isinstance(value, str | bytes | Mapping | EnvironmentTier):
            raise ValueError("required_in must be a sequence of EnvironmentTier")
        if not isinstance(value, Sequence):
            raise ValueError("required_in must be a sequence of EnvironmentTier")
        return tuple(dict.fromkeys(value))

    @model_validator(mode="after")
    def _validate_field(self) -> _EnvironmentField:
        if not self.field.strip() or not self.env.strip():
            raise ValueError("field and env must be non-empty")
        if self.required and self.empty_ok:
            raise ValueError(f"{self.field}: a required field cannot be empty_ok")
        return self


def _is_secret_annotation(annotation: Any) -> bool:
    from typing import get_args

    if annotation is None:
        return False
    if annotation is SecretStr or (
        isinstance(annotation, type) and issubclass(annotation, SecretStr)
    ):
        return True
    name = getattr(annotation, "__name__", "")
    if isinstance(name, str) and "secret" in name.lower():
        return True
    return any(_is_secret_annotation(arg) for arg in get_args(annotation))


class EnvironmentManifest(ContractModel):
    """Versioned application configuration contract."""

    source: str
    fields: tuple[_EnvironmentField, ...]
    contract_version: int = _MANIFEST_CONTRACT_VERSION

    @field_validator("contract_version", mode="before")
    @classmethod
    def _check_version(cls, value: Any) -> int:
        return require_contract_version(
            value, _MANIFEST_CONTRACT_VERSION, label="environment manifest version"
        )

    @model_validator(mode="after")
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

    def validate_offline(self) -> list[str]:
        """Return contract violations in this manifest without external infrastructure."""
        errors: list[str] = _check_shared_env(self)
        for f in self.fields:
            if f.sensitive and f.has_default and not f.required and not f.empty_ok:
                errors.append(f"{f.env}: sensitive variable should be required or empty_ok")
        return errors

    def fingerprint(self, environ: Mapping[str, str] | None = None) -> str:
        """Compute deterministic SHA-256 fingerprint across configured manifest values."""
        env = os.environ if environ is None else environ
        lines: list[str] = []
        for f in sorted(self.fields, key=lambda item: item.env):
            raw = env.get(f.env)
            if isinstance(raw, str) and raw.strip():
                val = raw if f.sensitive else raw.strip()
                lines.append(f"{f.env}={hashlib.sha256(val.encode()).hexdigest()}")
        return canonical_sha256(lines)

    @classmethod
    def _strip_unknown_fields(cls, raw: Mapping[str, Any]) -> dict[str, Any]:
        top = {k: v for k, v in raw.items() if k in cls.model_fields}
        raw_fields = top.get("fields")
        if isinstance(raw_fields, Sequence) and not isinstance(raw_fields, str | bytes):
            allowed = set(_EnvironmentField.model_fields)
            top["fields"] = [
                {fk: fv for fk, fv in item.items() if fk in allowed}
                if isinstance(item, Mapping)
                else item
                for item in raw_fields
            ]
        return top

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any], *, strict: bool = True) -> EnvironmentManifest:
        """Validate an environment manifest mapping.

        An unknown key is an error, so a misspelled key fails where it is read. ``strict=False``
        strips unknown keys: use it only to read a manifest that another repository wrote with
        another SDK version.
        """
        if not isinstance(raw, Mapping):
            raise ValueError(f"{cls.__name__} requires a mapping")
        data = raw if strict else cls._strip_unknown_fields(raw)
        return cls.model_validate(data)

    @classmethod
    def from_file(cls, path: str | Path, *, strict: bool = True) -> EnvironmentManifest:
        """Load and validate an environment manifest file (see ``from_dict``)."""
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.from_dict(raw, strict=strict)

    @classmethod
    def from_model(
        cls,
        model: type[Any],
        *,
        source: str | None = None,
        overrides: Mapping[str, Mapping[str, object]] | None = None,
        include_shared_env: Sequence[str] = (),
    ) -> EnvironmentManifest:
        """Extract an EnvironmentManifest from a Pydantic v2 BaseModel."""
        if not (isinstance(model, type) and issubclass(model, BaseModel)):
            raise TypeError("model must be a Pydantic BaseModel subclass")
        cfg = model.model_config
        prefix = cfg.get("env_prefix", "")
        prefix = prefix if isinstance(prefix, str) else ""
        fields: list[_EnvironmentField] = []
        for name, info in model.model_fields.items():
            raw_alias = info.validation_alias
            val_aliases = (
                [raw_alias]
                if isinstance(raw_alias, str)
                else [str(c) for c in getattr(raw_alias, "choices", ()) if isinstance(c, str)]
            )
            if len(val_aliases) > 1:
                # A manifest names one variable for each field. A second name is not read.
                raise ValueError(
                    f"settings field {name!r} has {len(val_aliases)} environment names "
                    f"{val_aliases}: give it one"
                )
            canonical = (val_aliases[0] if val_aliases else f"{prefix}{name}").strip().upper()
            extra = info.json_schema_extra if isinstance(info.json_schema_extra, Mapping) else {}
            model_required = bool(info.is_required())
            required = bool(extra["required"]) if "required" in extra else model_required
            has_default = (
                bool(extra["has_default"]) if "has_default" in extra else not model_required
            )
            raw_required_in = extra.get("required_in", ())
            if raw_required_in is None:
                raw_required_in = ()
            if isinstance(
                raw_required_in, str | bytes | Mapping | EnvironmentTier
            ) or not isinstance(raw_required_in, Sequence):
                raise ValueError(f"{name}: required_in must be a sequence of EnvironmentTier")
            fields.append(
                _EnvironmentField(
                    field=str(name),
                    env=str(canonical),
                    required=required,
                    required_in=tuple(raw_required_in),
                    has_default=has_default,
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
                if bad_keys := sorted(set(changes) - set(_EnvironmentField.model_fields)):
                    raise ValueError(
                        f"overrides for {name!r} contain unknown field attributes: {bad_keys}"
                    )
                base_data = fields[by_name[name]].model_dump()
                if "required" in changes and "has_default" not in changes:
                    changes["has_default"] = not bool(changes["required"])
                merged_field = {**base_data, **changes}
                fields[by_name[name]] = _EnvironmentField.model_validate(merged_field)
        if include_shared_env:
            if isinstance(include_shared_env, (str, bytes)):
                raise TypeError("include_shared_env must be a sequence of group names")
            groups_data = shared_env_contract()["groups"]
            requested = list(dict.fromkeys(include_shared_env))
            if unknown_groups := sorted(g for g in requested if g not in groups_data):
                raise ValueError(f"unknown shared_env group(s): {', '.join(unknown_groups)}")
            declared_envs = {f.env for f in fields}
            declared_fields = {f.field for f in fields}
            for group_name in requested:
                for entry in groups_data[group_name]:
                    if entry.get("sensitive", False):
                        continue
                    env_name = str(entry["name"])
                    if env_name in declared_envs:
                        continue
                    declared_envs.add(env_name)
                    candidate_field = env_name.lower()
                    if candidate_field in declared_fields:
                        candidate_field = f"shared_{candidate_field}"
                    declared_fields.add(candidate_field)
                    fields.append(
                        _EnvironmentField(
                            field=candidate_field,
                            env=env_name,
                            required=False,
                            has_default=True,
                            sensitive=False,
                            empty_ok=True,
                            group=group_name,
                        )
                    )
        return cls(
            source=source or f"{model.__module__}.{model.__qualname__}",
            fields=tuple(fields),
        )


_CONFIG_NS = {"_EnvironmentField": _EnvironmentField, "EnvironmentTier": EnvironmentTier}
_EnvironmentField.model_rebuild(_types_namespace=_CONFIG_NS)
EnvironmentManifest.model_rebuild(_types_namespace=_CONFIG_NS)


def _redaction_keys(manifest: EnvironmentManifest) -> tuple[frozenset[str], frozenset[str]]:
    """The variables that a manifest hands to the redaction: the sensitive ones, and all."""
    return (
        frozenset(f.env for f in manifest.fields if f.sensitive),
        frozenset(f.env for f in manifest.fields),
    )


def assert_env(
    manifest: EnvironmentManifest | str | Path,
    environ: Mapping[str, str] | None = None,
    *,
    tier: EnvironmentTier | str | None = None,
    exclude_envs: Collection[str] = (),
) -> EnvironmentManifest:
    """Fail closed when ``environ`` misses required variables and register the variables
    for redaction."""
    if isinstance(exclude_envs, (str, bytes)):
        raise TypeError("exclude_envs must be a collection of environment variable names")
    if isinstance(manifest, EnvironmentManifest):
        loaded = manifest
        label = loaded.source
    else:
        path = Path(manifest)
        if not path.is_file():
            raise FileNotFoundError(f"environment manifest {path} is missing")
        loaded = EnvironmentManifest.from_file(path)
        label = str(path)
    if offline_errors := loaded.validate_offline():
        raise ValueError(f"{label}: invalid manifest: {'; '.join(offline_errors)}")
    excluded = {str(name).strip() for name in exclude_envs if str(name).strip()}
    known_envs = {fld.env for fld in loaded.fields}
    if unknown_excluded := sorted(excluded - known_envs):
        raise ValueError(f"{label}: unknown excluded variable(s): {', '.join(unknown_excluded)}")
    env = os.environ if environ is None else environ
    sensitive_keys, declared_keys = _redaction_keys(loaded)
    refresh_redaction(env, extra_sensitive_keys=sensitive_keys, extra_declared_keys=declared_keys)
    effective_tier: EnvironmentTier | None
    if tier is not None:
        effective_tier = resolve_tier(tier)
    else:
        raw_tier = env.get(RuntimeEnvKey.ENVIRONMENT.value)
        if isinstance(raw_tier, str) and raw_tier.strip():
            github_actions = str(
                env.get(RuntimeEnvKey.GITHUB_ACTIONS.value) or ""
            ).strip().lower() in {
                "1",
                "true",
                "yes",
            }
            effective_tier = resolve_tier(raw_tier, github_actions=github_actions)
        else:
            effective_tier = None
    allow_code_default = effective_tier in {
        EnvironmentTier.LOCAL_DEV,
        EnvironmentTier.LOCAL_TEST,
    }
    missing: list[str] = []
    checked_fields = [fld for fld in loaded.fields if fld.env not in excluded]
    if effective_tier is None and any(fld.required_in for fld in checked_fields):
        missing.append(RuntimeEnvKey.ENVIRONMENT.value)
    for fld in checked_fields:
        tier_required = effective_tier is not None and effective_tier in fld.required_in
        if not (fld.required or tier_required):
            continue
        if fld.env not in env:
            if allow_code_default and fld.has_default and not tier_required:
                continue
            missing.append(fld.env)
            continue
        val = env.get(fld.env)
        if not (isinstance(val, str) and val.strip()):
            missing.append(fld.env)
    if missing:
        names = ", ".join(sorted(missing))
        raise ValueError(f"{label}: missing {len(missing)} variable(s): {names}")
    return loaded


def _handle_export_or_check(args: argparse.Namespace, *, check_only: bool) -> int:
    manifest = EnvironmentManifest.from_model(
        load_dotted_symbol(args.settings, require_type=True),
        source=args.source,
        include_shared_env=tuple(args.include_shared_env),
    )
    if offline_errors := manifest.validate_offline():
        for err in offline_errors:
            print(err, file=sys.stderr)
        return 1
    text = manifest.to_json()
    path: Path = args.json
    if check_only and path.is_file():
        EnvironmentManifest.from_file(path)
    current = path.read_text(encoding="utf-8") if path.exists() else ""
    if current == text:
        return 0
    if check_only:
        sys.stderr.writelines(
            difflib.unified_diff(
                current.splitlines(keepends=True),
                text.splitlines(keepends=True),
                fromfile=str(path),
                tofile=f"{path} (generated)",
            )
        )
        print("1 generated file(s) are stale; run `export` to update", file=sys.stderr)
        return 1
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return 0


def _handle_assert(args: argparse.Namespace) -> int:
    tier_arg: EnvironmentTier | str | None = args.tier
    if args.deployed:
        if tier_arg is not None:
            resolved = resolve_tier(tier_arg)
        else:
            raw_tier = (os.environ.get(RuntimeEnvKey.ENVIRONMENT.value) or "").strip()
            if raw_tier:
                github_actions = str(
                    os.environ.get(RuntimeEnvKey.GITHUB_ACTIONS.value) or ""
                ).strip().lower() in {"1", "true", "yes"}
                try:
                    resolved = resolve_tier(raw_tier, github_actions=github_actions)
                except ValueError:
                    resolved = EnvironmentTier.PRODUCTION
            else:
                resolved = EnvironmentTier.PRODUCTION
        tier_arg = resolved if resolved in _DEPLOYED_TIERS else EnvironmentTier.PRODUCTION
    assert_env(args.manifest, tier=tier_arg, exclude_envs=args.exclude_envs)
    return 0


def _handle_check_manifest(args: argparse.Namespace) -> int:
    target = EnvironmentManifest.from_file(args.manifest)
    if offline_errors := target.validate_offline():
        for err in offline_errors:
            print(err, file=sys.stderr)
        return 1
    by_env = {fld.env: fld for fld in target.fields}
    for other_path in args.against:
        other = EnvironmentManifest.from_file(other_path)
        if other_errors := other.validate_offline():
            for err in other_errors:
                print(f"{other_path}: {err}", file=sys.stderr)
            return 1
        for other_fld in other.fields:
            if (cur_fld := by_env.get(other_fld.env)) is None:
                continue
            cur_attrs = (cur_fld.sensitive, cur_fld.empty_ok, cur_fld.required)
            oth_attrs = (other_fld.sensitive, other_fld.empty_ok, other_fld.required)
            if cur_attrs != oth_attrs:
                print(
                    f"{other_fld.env}: mismatch between {args.manifest} {cur_attrs} and "
                    f"{other_path} {oth_attrs}",
                    file=sys.stderr,
                )
                return 1
    return 0


def _main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint: ``python -m infra2_sdk.config {export|check|assert|check-manifest} ...``."""
    parser = argparse.ArgumentParser(prog="python -m infra2_sdk.config")
    sub = parser.add_subparsers(dest="command", required=True)

    for cmd_name in ("export", "check"):
        sp = sub.add_parser(cmd_name)
        sp.add_argument("settings", help="settings class as module:Class")
        sp.add_argument("--source", default=None, help="manifest source label")
        sp.add_argument("--json", type=Path, required=True, help="manifest JSON path")
        sp.add_argument(
            "--include-shared-env",
            action="extend",
            nargs="+",
            default=[],
            metavar="GROUP",
            help="include non-sensitive shared_env.yaml group(s)",
        )

    assert_sp = sub.add_parser("assert")
    assert_sp.add_argument("manifest", type=Path, help="manifest JSON path")
    assert_sp.add_argument("--tier", default=None, help="explicit environment tier override")
    assert_sp.add_argument(
        "--deployed",
        action="store_true",
        help="clamp unset, unrecognized, or non-deployed ENVIRONMENT tiers to production",
    )
    assert_sp.add_argument(
        "--exclude-env",
        action="append",
        dest="exclude_envs",
        default=[],
        metavar="VAR",
        help="skip checking a manifest env var needed only by sibling container roles (repeatable)",
    )

    cm_sp = sub.add_parser("check-manifest")
    cm_sp.add_argument("manifest", type=Path, help="manifest JSON path (strict v3 validation)")
    cm_sp.add_argument(
        "--against",
        action="append",
        type=Path,
        default=[],
        metavar="OTHER_JSON",
        help="compare shared env var attributes against another strict manifest (repeatable)",
    )

    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        if args.command == "assert":
            return _handle_assert(args)
        if args.command == "check-manifest":
            return _handle_check_manifest(args)
        return _handle_export_or_check(args, check_only=(args.command == "check"))
    except (
        RuntimeError,
        ValueError,
        TypeError,
        ImportError,
        AttributeError,
        OSError,
    ) as exc:
        print(f"error: {redact_value(exc)}", file=sys.stderr)
        return 1


def __dir__() -> list[str]:
    return sorted(__all__)


__all__ = (
    "EnvironmentManifest",
    "EnvironmentTier",
    "RuntimeEnvKey",
    "assert_env",
    "resolve_tier",
)

if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_main())

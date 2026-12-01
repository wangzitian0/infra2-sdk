"""Black-box tests for `infra2_sdk.config` tiers, manifests, redaction registration, and CLI."""

from __future__ import annotations

import json
import runpy
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, Field, SecretStr

from infra2_sdk.config import (
    SHARED_ENV,
    EnvironmentField,
    EnvironmentManifest,
    EnvironmentTier,
    RuntimeEnvKey,
    assert_env,
    resolve_tier,
)
from infra2_sdk.telemetry import redact


def _run_config_cli(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> int:
    monkeypatch.setattr(sys, "argv", ["infra2_sdk.config", *argv])
    try:
        runpy.run_module("infra2_sdk.config", run_name="__main__")
        return 0
    except SystemExit as exc:
        return int(exc.code) if exc.code is not None else 0


def test_resolve_tier_all_canonical_aliases_and_preview_slots() -> None:
    assert resolve_tier("local") is EnvironmentTier.LOCAL_DEV
    assert resolve_tier("dev") is EnvironmentTier.LOCAL_DEV
    assert resolve_tier("test") is EnvironmentTier.LOCAL_TEST
    assert resolve_tier("test", github_actions=True) is EnvironmentTier.GITHUB_CI
    assert resolve_tier("github_ci") is EnvironmentTier.GITHUB_CI
    assert resolve_tier("canary") is EnvironmentTier.PREVIEW
    assert resolve_tier("preview/canary_preview") is EnvironmentTier.PREVIEW
    assert resolve_tier("pr-42") is EnvironmentTier.PREVIEW
    assert resolve_tier("pr_42") is EnvironmentTier.PREVIEW
    assert resolve_tier("branch-feat-x") is EnvironmentTier.PREVIEW
    assert resolve_tier("tag-v1-2-3") is EnvironmentTier.PREVIEW
    assert resolve_tier("staging") is EnvironmentTier.STAGING
    assert resolve_tier("prod") is EnvironmentTier.PRODUCTION
    assert resolve_tier(EnvironmentTier.PRODUCTION) is EnvironmentTier.PRODUCTION

    with pytest.raises(TypeError):
        resolve_tier(123)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="unknown environment"):
        resolve_tier("qa-unknown")
    with pytest.raises(ValueError, match="unknown environment"):
        resolve_tier("preview/")
    with pytest.raises(ValueError, match="unknown environment"):
        resolve_tier("preview/production")


def test_manifest_from_model_merge_fingerprint_and_offline_validation(tmp_path: Path) -> None:
    class _AppSettings(BaseModel):
        model_config = {"env_prefix": "APP_"}

        port: int = Field(default=8000, description="Listen port")
        api_key: SecretStr = Field(description="Upstream token")
        aliased: str = Field(default="a", alias="lowercase_alias")
        optional_flag: str = Field(default="", json_schema_extra={"empty_ok": True})

    with pytest.raises(TypeError, match="BaseModel"):
        EnvironmentManifest.from_model(dict)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="unknown settings fields"):
        EnvironmentManifest.from_model(
            _AppSettings, overrides={"no_such_field": {"required": True}}
        )

    with pytest.raises(ValueError, match="unknown field attributes"):
        EnvironmentManifest.from_model(_AppSettings, overrides={"port": {"requried": True}})

    m1 = EnvironmentManifest.from_model(
        _AppSettings,
        source="app-settings",
        overrides={
            "api_key": {"env": "LLM_API_KEY"},
        },
    )
    assert m1.contract_version == 3
    by_env = {f.env: f for f in m1.fields}
    assert by_env["APP_PORT"].has_default is True
    assert "LOWERCASE_ALIAS" in by_env
    assert by_env["LLM_API_KEY"].sensitive is True
    assert m1.validate_offline() == []

    m2 = EnvironmentManifest(
        source="shared-env",
        fields=(
            EnvironmentField(field="service", env="OTEL_SERVICE_NAME", required=True),
            EnvironmentField(field="redis", env="REDIS_URL", sensitive=True, empty_ok=True),
        ),
    )
    merged = EnvironmentManifest.merge(
        [("m1", m1), ("m2", m2)], source="combined", exclude=("LOWERCASE_ALIAS",)
    )
    assert "LOWERCASE_ALIAS" not in {f.env for f in merged.fields}

    conflict = EnvironmentManifest(
        source="conflict",
        fields=(EnvironmentField(field="service", env="OTEL_SERVICE_NAME", required=False),),
    )
    with pytest.raises(ValueError, match="'m2' and 'other'"):
        EnvironmentManifest.merge([("m2", m2), ("other", conflict)], source="combined")

    env_a = {"APP_PORT": " 8000 ", "LLM_API_KEY": "secret-1"}
    env_b = {"APP_PORT": "8000", "LLM_API_KEY": "secret-1"}
    assert merged.fingerprint(env_a) == merged.fingerprint(env_b)
    assert merged.fingerprint(env_a) != merged.fingerprint(
        {"APP_PORT": "8000", "LLM_API_KEY": " secret-1 "}
    )

    out_file = tmp_path / "env.manifest.json"
    out_file.write_text(merged.to_json(), encoding="utf-8")
    loaded = EnvironmentManifest.from_file(out_file)
    assert loaded == merged

    bad_payload: dict[str, Any] = merged.to_dict()
    bad_payload["contract_version"] = True
    with pytest.raises(ValueError, match="integer"):
        EnvironmentManifest.from_dict(bad_payload)
    bad_payload["contract_version"] = 2
    with pytest.raises(ValueError, match="unsupported"):
        EnvironmentManifest.from_dict(bad_payload)


def test_offline_validation_shared_env_and_field_invariants() -> None:
    assert SHARED_ENV["DATABASE_URL"] == {"group": "storage", "sensitive": True}
    assert SHARED_ENV["OTEL_SERVICE_NAME"] == {"group": "telemetry", "sensitive": False}
    with pytest.raises(TypeError):
        SHARED_ENV["DATABASE_URL"] = {}  # type: ignore[index]

    bad = EnvironmentManifest(
        source="bad-shared",
        fields=(
            EnvironmentField(field="db", env="database_url", sensitive=False),
            EnvironmentField(field="bad_key", env="bad-name", required=True),
            EnvironmentField(
                field="leaky",
                env="CUSTOM_SECRET",
                sensitive=True,
                required=False,
                has_default=True,
                empty_ok=False,
            ),
        ),
    )
    issues = bad.validate_offline()
    assert any("canonical spelling DATABASE_URL" in msg for msg in issues)
    assert any("database_url" in msg and "sensitive=True" in msg for msg in issues)
    assert any("uppercase POSIX identifier" in msg for msg in issues)
    assert any("CUSTOM_SECRET" in msg and "required or empty_ok" in msg for msg in issues)

    with pytest.raises(ValueError, match="empty_ok"):
        EnvironmentField(field="x", env="X_VAR", required=True, empty_ok=True)
    with pytest.raises(ValueError, match="non-empty"):
        EnvironmentField(field="   ", env="X_VAR")
    with pytest.raises(ValueError, match="source"):
        EnvironmentManifest(source="   ", fields=())


def test_assert_env_enforces_required_and_registers_redaction(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("PROCESS_SECRET_TOKEN", "proc-secret-keep-999")
    manifest = EnvironmentManifest(
        source="svc",
        fields=(
            EnvironmentField(
                field="service", env=RuntimeEnvKey.OTEL_SERVICE_NAME.value, required=True
            ),
            EnvironmentField(
                field="custom_secret", env="MY_SERVICE_SECRET", sensitive=True, empty_ok=True
            ),
        ),
    )

    with pytest.raises(FileNotFoundError):
        assert_env(tmp_path / "does-not-exist.json", {})

    with pytest.raises(ValueError, match="OTEL_SERVICE_NAME"):
        assert_env(manifest, {})

    with pytest.raises(ValueError, match="OTEL_SERVICE_NAME"):
        assert_env(manifest, {"OTEL_SERVICE_NAME": "   "})

    res = assert_env(
        manifest,
        {"OTEL_SERVICE_NAME": "svc", "MY_SERVICE_SECRET": "ultra-secret-value-991"},
    )
    assert res is manifest
    # Custom environ registers declared secrets cleanly; environ=None reads os.environ.
    assert "ultra-secret-value-991" not in redact("leaked: ultra-secret-value-991")
    monkeypatch.setenv("OTEL_SERVICE_NAME", "svc")
    assert_env(manifest)
    assert "proc-secret-keep-999" not in redact("leaked: proc-secret-keep-999")
    invalid_manifest = EnvironmentManifest(
        source="bad-online",
        fields=(EnvironmentField(field="db", env="DATABASE_URL", sensitive=False, required=True),),
    )
    with pytest.raises(ValueError, match="sensitive=True"):
        assert_env(invalid_manifest, {"DATABASE_URL": "postgresql://u:p@h:5432/db"})


def test_config_cli_export_and_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    manifest_file = tmp_path / "manifest.json"
    monkeypatch.syspath_prepend(str(repo_root / "canary" / "todo"))
    monkeypatch.setenv("CANARY_SERVICE_NAME", "cli-test")

    assert (
        _run_config_cli(
            monkeypatch,
            [
                "export",
                "canary_settings:CanarySettings",
                "--source",
                "canary/todo",
                "--json",
                str(manifest_file),
            ],
        )
        == 0
    )
    assert json.loads(manifest_file.read_text(encoding="utf-8"))["contract_version"] == 3
    assert (
        _run_config_cli(
            monkeypatch,
            [
                "check",
                "canary_settings:CanarySettings",
                "--source",
                "canary/todo",
                "--json",
                str(manifest_file),
            ],
        )
        == 0
    )

    # Invalid module returns clean exit 1 (no traceback).
    assert (
        _run_config_cli(
            monkeypatch, ["export", "no_such_module:Settings", "--json", str(manifest_file)]
        )
        == 1
    )

    stale_payload = json.loads(manifest_file.read_text(encoding="utf-8"))
    stale_payload["source"] = "stale"
    manifest_file.write_text(json.dumps(stale_payload), encoding="utf-8")
    assert (
        _run_config_cli(
            monkeypatch,
            [
                "check",
                "canary_settings:CanarySettings",
                "--source",
                "canary/todo",
                "--json",
                str(manifest_file),
            ],
        )
        == 1
    )

    proc = subprocess.run(
        [sys.executable, "-m", "infra2_sdk.config", "validate"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2  # Deleted validate subcommand is rejected by argparse.

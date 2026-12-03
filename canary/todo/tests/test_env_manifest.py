"""The environment manifest that the Canary ships, as an App does (#324)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from infra2_sdk.config import EnvironmentField, EnvironmentManifest

TODO_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TODO_DIR))
from canary_settings import CanarySettings  # noqa: E402


def test_the_shipped_manifest_is_the_manifest_of_the_settings() -> None:
    """The `env` hook and this test keep `env.manifest.json` equal to `CanarySettings`."""
    text = (TODO_DIR / "env.manifest.json").read_text("utf-8")
    built = EnvironmentManifest.from_model(CanarySettings, source="canary/todo")
    assert text == built.to_json(), "run `python -m infra2_sdk.config export` in canary/todo"
    assert EnvironmentManifest.from_dict(json.loads(text)).validate_offline() == []


def test_each_secret_of_the_canary_is_sensitive_and_optional_where_it_reports() -> None:
    fields: dict[str, EnvironmentField] = {
        f.env: f
        for f in EnvironmentManifest.from_model(CanarySettings, source="canary/todo").fields
    }
    assert all(isinstance(f, EnvironmentField) for f in fields.values())
    for secret in ("DATABASE_URL", "REDIS_URL", "S3_ACCESS_KEY", "S3_SECRET_KEY"):
        assert fields[secret].sensitive, secret
    # The app starts without DATABASE_URL to report it unconfigured, but the manifest needs it.
    assert fields["DATABASE_URL"].required
    assert fields["S3_SECRET_KEY"].empty_ok and not fields["S3_SECRET_KEY"].required

"""The environment manifest of the Canary (#324).

A CI step (`python -m infra2_sdk.config check`) keeps `env.manifest.json` equal to
`CanarySettings`. This test checks the content.
"""

from __future__ import annotations

import sys
from pathlib import Path

from infra2_sdk.config import EnvironmentManifest, RuntimeEnvKey

TODO_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TODO_DIR))
from canary_settings import CanarySettings  # noqa: E402


def test_the_five_credentials_of_the_canary_are_sensitive() -> None:
    manifest = EnvironmentManifest.from_model(CanarySettings, source="canary/todo")
    fields = {f.env: f for f in manifest.fields}
    for secret in ("DATABASE_URL", "REDIS_URL", "S3_ACCESS_KEY", "S3_SECRET_KEY", "LLM_API_KEY"):
        assert fields[secret].sensitive, secret
    # DATABASE_URL is required: `validate_startup_environment()` stops the app without it, and
    # infra2 composes it from POSTGRES_PASSWORD, which needs a required target.
    assert fields["DATABASE_URL"].required
    assert fields["S3_SECRET_KEY"].empty_ok and not fields["S3_SECRET_KEY"].required


def test_the_canary_reads_each_shared_variable_by_its_sdk_name() -> None:
    shared = {
        "port",
        "environment",
        "configuration_sha256",
        "llm_api_key",
        "infra_service_id",
        "git_commit_sha",
        "service_version",
        "otel_service_name",
        "otel_exporter_otlp_endpoint",
        "otel_resource_attributes",
        "llm_provider",
        "llm_base_url",
        "llm_small_model",
    }
    for field in shared:
        assert CanarySettings.env_name(field) in set(RuntimeEnvKey), field
    for browser_only in (
        "openpanel_client_id",
        "openpanel_environment",
        "openpanel_script_url",
        "next_public_otel_exporter_otlp_endpoint",
        "next_public_deployment_environment",
        "next_public_git_sha",
    ):
        assert browser_only not in CanarySettings.model_fields, browser_only
    cfg = CanarySettings.from_environ(
        {
            "PORT": "9001",
            "ENVIRONMENT": " staging ",
            "CONFIGURATION_SHA256": "ab",
            "LLM_API_KEY": "k",
            "INFRA_SERVICE_ID": "todo/app",
        }
    )
    assert (cfg.port, cfg.environment, cfg.configuration_sha256, cfg.llm_api_key) == (
        9001,
        "staging",
        "ab",
        "k",
    )
    assert CanarySettings.from_environ({"INFRA_SERVICE_ID": "todo/app"}).port == 8000


def test_every_template_and_compose_variable_is_declared_with_source() -> None:
    import json

    import yaml

    repo = TODO_DIR.parents[1]
    manifest = json.loads((TODO_DIR / "env.manifest.json").read_text(encoding="utf-8"))
    declared = {f["env"] for f in manifest["fields"]}

    template = yaml.safe_load((repo / "src/infra2_sdk/data/testkit_app.yaml").read_text("utf-8"))
    compose = yaml.safe_load((TODO_DIR / "compose.yaml").read_text("utf-8"))
    needed = set(template["x-settings"])
    for svc in (compose.get("services") or {}).values():
        for key in svc.get("environment") or {}:
            if not key.startswith("TESTKIT_") and key != "PREFECT_RUNNER_POLL_FREQUENCY":
                needed.add(key)

    missing = sorted(needed - declared)
    assert missing == [], f"undeclared variables in canary/todo/env.manifest.json: {missing}"

    missing_source = [
        f["env"]
        for f in manifest["fields"]
        if (f["sensitive"] or f["required_in"] or not f["has_default"]) and not f.get("source")
    ]
    assert missing_source == [], f"fields missing source: {missing_source}"


def test_standin_env_names_are_in_canary_manifest() -> None:
    import json

    from infra2_sdk.testkit import standin_env

    manifest = json.loads((TODO_DIR / "env.manifest.json").read_text(encoding="utf-8"))
    declared = {f["env"] for f in manifest["fields"]}
    extra = sorted(set(standin_env()) - declared)
    assert extra == [], f"standin_env() sets undeclared variable(s): {extra}"

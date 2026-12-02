"""Each public name and each command has a contract test, and the public surface is stable.

A contract test calls the name or runs the command and checks what it gives. The table below
names that test. A new public name or command without a row makes the first test fail; a row
whose test is gone, or does not use the name, makes it fail too (#324, criterion 2).
"""

from __future__ import annotations

import ast
import importlib
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULES = ("config", "telemetry", "http", "service", "storage", "llm", "delivery")

# "module.Name" or "module command" -> (test file in tests/, test function).
CONTRACT_TESTS: dict[str, tuple[str, str]] = {
    "config.EnvironmentField": (
        "test_config",
        "test_offline_validation_shared_env_and_field_invariants",
    ),
    "config.EnvironmentManifest": (
        "test_config",
        "test_manifest_from_model_fingerprint_and_offline_validation",
    ),
    "config.EnvironmentTier": (
        "test_config",
        "test_resolve_tier_all_canonical_aliases_and_preview_slots",
    ),
    "config.RuntimeEnvKey": (
        "test_architecture_guards",
        "test_runtime_env_key_matches_shared_env_yaml",
    ),
    "config.assert_env": (
        "test_config",
        "test_assert_env_enforces_required_and_registers_redaction",
    ),
    "config.resolve_tier": (
        "test_config",
        "test_resolve_tier_all_canonical_aliases_and_preview_slots",
    ),
    "config export": ("test_config", "test_config_cli_export_and_check"),
    "config check": ("test_config", "test_config_cli_export_and_check"),
    "telemetry.Telemetry": (
        "test_telemetry",
        "test_standard_variables_configure_the_export_of_a_plain_service",
    ),
    "telemetry.bind_log_context": (
        "test_telemetry",
        "test_json_logs_hold_the_identity_and_the_bound_context",
    ),
    "telemetry.current_request_id": (
        "test_telemetry",
        "test_json_logs_hold_the_identity_and_the_bound_context",
    ),
    "telemetry.redact": ("test_telemetry", "test_redact_uses_the_variables_and_the_headers"),
    "http.RateLimitWindow": ("test_http", "test_rate_limit_window"),
    "http.create_async_http_client": (
        "test_http",
        "test_http_client_factories_correlation_and_retry_transports",
    ),
    "http.create_http_client": (
        "test_http",
        "test_http_client_factories_correlation_and_retry_transports",
    ),
    "service.ProbeResult": ("test_service", "test_probe_result_contract_validation"),
    "service.init_service": (
        "test_service",
        "test_init_service_checks_timeouts_redaction_and_health_extra",
    ),
    "service.serve": ("test_service", "test_serve_port_derivation"),
    "service.sse_response": (
        "test_service",
        "test_sse_response_ok_429_503_midstream_and_custom_error",
    ),
    "storage.Postgres": ("test_storage", "test_postgres_from_env_dsn_connect_and_probe"),
    "storage.Redis": ("test_storage", "test_redis_from_env_clients_and_probe"),
    "storage.S3": ("test_storage", "test_s3_from_env_close_reopen_operations_and_redaction"),
    "llm.DecodingSpec": ("test_llm", "test_llm_settings_from_env_and_decoding_spec_validation"),
    "llm.LlmSettings": ("test_llm", "test_llm_settings_from_env_and_decoding_spec_validation"),
    "llm.create_llm_agent": ("test_llm", "test_wire_format_providers_and_connections"),
    "llm.stream_text": ("test_llm", "test_stream_text_gives_each_delta_usage_and_safe_errors"),
    "delivery.CELL_POLICIES": ("test_delivery", "test_cell_policies_are_the_stage_table"),
    "delivery.CellPolicy": ("test_delivery", "test_cell_policies_are_the_stage_table"),
    "delivery.CheckRow": (
        "test_delivery",
        "test_stages_cell_policies_and_hooks_manifest_validation",
    ),
    "delivery.RuntimeHooksManifest": (
        "test_delivery",
        "test_stages_cell_policies_and_hooks_manifest_validation",
    ),
    "delivery.STAGE_METADATA": (
        "test_delivery",
        "test_stages_cell_policies_and_hooks_manifest_validation",
    ),
    "delivery check-hooks": ("test_delivery", "test_check_hooks_cli"),
    "delivery poll": (
        "test_delivery",
        "test_poll_cli_rejects_html_empty_unhealthy_and_scrubs_secrets",
    ),
    "delivery check-schema": (
        "test_delivery",
        "test_schema_gate_cli_scoping_alembic_and_redaction",
    ),
}


def _public_names() -> set[str]:
    return {
        f"{module}.{name}"
        for module in MODULES
        for name in importlib.import_module(f"infra2_sdk.{module}").__all__
    }


def _commands() -> set[str]:
    """The subcommands that `python -m infra2_sdk.<module> --help` lists."""
    found: set[str] = set()
    for module in MODULES:
        shown = subprocess.run(
            [sys.executable, "-m", f"infra2_sdk.{module}", "--help"],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        usage = re.search(r"\{([a-z,-]+)\}", shown.stdout)
        if usage:
            found.update(f"{module} {command}" for command in usage.group(1).split(","))
    return found


def _test_source(test: tuple[str, str]) -> str:
    text = (ROOT / "tests" / f"{test[0]}.py").read_text(encoding="utf-8")
    for node in ast.parse(text).body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name == test[1]:
            return ast.get_source_segment(text, node) or ""
    return ""


def test_each_public_name_and_command_has_a_contract_test() -> None:
    commands = _commands()
    assert {"config export", "config check", "delivery check-hooks"} <= commands
    expected = _public_names() | commands
    assert set(CONTRACT_TESTS) == expected, (
        f"no row: {sorted(expected - set(CONTRACT_TESTS))}; "
        f"no such name or command: {sorted(set(CONTRACT_TESTS) - expected)}"
    )
    for key, test in CONTRACT_TESTS.items():
        source = _test_source(test)
        assert source, f"{key}: {test} does not exist"
        used = key.split(".", 1)[1] if "." in key else key.split(" ", 1)[1]
        assert used in source, f"{key}: {test} does not use {used!r}"


def _released_surface() -> dict[str, object]:
    return json.loads((ROOT / "tests" / "public_surface.json").read_text(encoding="utf-8"))


def test_a_change_of_the_public_surface_is_in_the_changelog() -> None:
    """`public_surface.json` holds the names of the newest release. A name added or removed
    since then is named in the Unreleased part of the CHANGELOG; the release PR updates the
    file together with the version."""
    released = _released_surface()
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"][
        "version"
    ]
    names = set(released["names"])  # type: ignore[arg-type]
    current = _public_names()
    if released["version"] != version:
        assert names == current, "the release PR writes the new surface into public_surface.json"
        return
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    unreleased = (
        changelog.split("## Unreleased", 1)[1].split("\n## ", 1)[0]
        if ("## Unreleased" in changelog)
        else ""
    )
    missing = sorted(n for n in names ^ current if f"`{n}`" not in unreleased)
    assert not missing, f"name these in the Unreleased part of CHANGELOG.md: {missing}"

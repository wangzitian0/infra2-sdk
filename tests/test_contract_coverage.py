"""Each public name and each command has a contract test, and the public surface is stable.

A contract test calls the name or runs the command and checks what it gives. The table below
names that test. A new public name or command without a row makes the first test fail; a row
whose test is gone, or does not use the name, makes it fail too (#324, criterion 2).
"""

from __future__ import annotations

import ast
import importlib
import json
import pkgutil
import re
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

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
    "config assert": ("test_config", "test_config_cli_assert_and_include_shared_env"),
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
    "telemetry.track_event": (
        "test_telemetry",
        "test_track_event_sends_sanitized_payload_and_respects_config_gate",
    ),
    "telemetry.openpanel_script_snippet": (
        "test_telemetry",
        "test_openpanel_script_snippet_uses_set_global_properties_and_sanitizes",
    ),
    "telemetry.browser_otel_script_snippet": (
        "test_telemetry",
        "test_browser_otel_script_snippet_validates_and_builds_otlp_payload",
    ),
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
    "delivery.BOARD_METRICS": ("test_delivery", "test_board_metrics_are_the_board_table"),
    "delivery.BoardMetric": ("test_delivery", "test_board_metrics_are_the_board_table"),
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
    "delivery run": ("test_delivery", "test_run_cli_runs_the_checks_of_a_cell"),
    "delivery check-hooks": ("test_delivery", "test_check_hooks_cli"),
    "delivery poll": (
        "test_delivery",
        "test_poll_cli_rejects_html_empty_unhealthy_and_scrubs_secrets",
    ),
    "delivery surface": (
        "test_delivery",
        "test_surface_cli_probes_components_sha_mcp_and_heartbeats",
    ),
    "delivery check-schema": (
        "test_delivery",
        "test_schema_gate_cli_scoping_alembic_and_redaction",
    ),
    "delivery doctor": ("test_delivery", "test_doctor_cli"),
}


def _modules() -> list[str]:
    """The public modules of the package: the one list is the package itself."""
    import infra2_sdk

    found = sorted(
        m.name for m in pkgutil.iter_modules(infra2_sdk.__path__) if not m.name.startswith("_")
    )
    assert len(found) >= 7, found
    return found


def _public_names() -> set[str]:
    return {
        f"{module}.{name}"
        for module in _modules()
        for name in importlib.import_module(f"infra2_sdk.{module}").__all__
    }


def _commands() -> set[str]:
    """The subcommands that `python -m infra2_sdk.<module> --help` lists."""
    found: set[str] = set()
    for module in _modules():
        shown = subprocess.run(
            [sys.executable, "-m", f"infra2_sdk.{module}", "--help"],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert shown.returncode == 0, f"infra2_sdk.{module} --help: {shown.stderr[-300:]}"
        usage = re.search(r"\{([a-z0-9_,-]+)\}", shown.stdout)
        if usage:
            found.update(f"{module} {command}" for command in usage.group(1).split(","))
    return found


def _body_words(test: tuple[str, str]) -> set[str] | None:
    """The names, attributes and string words in the body of a test; ``None`` if it is gone.

    The ``def`` line and the docstring are not counted: a name of a test or a word of prose
    proves nothing.
    """
    text = (ROOT / "tests" / f"{test[0]}.py").read_text(encoding="utf-8")
    for node in ast.parse(text).body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name == test[1]:
            words: set[str] = set()
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(getattr(body[0], "value", None), ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                body = body[1:]  # the docstring is prose, not a use
            for part in body:
                for sub in ast.walk(part):
                    if isinstance(sub, ast.Name):
                        words.add(sub.id)
                    elif isinstance(sub, ast.Attribute):
                        words.add(sub.attr)
                    elif isinstance(sub, ast.alias):
                        words.add(sub.asname or sub.name)
                    elif isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                        words.update(re.findall(r"[A-Za-z_][A-Za-z0-9_-]*", sub.value))
            return words
    return None


def test_each_public_name_and_command_has_a_contract_test() -> None:
    commands = _commands()
    assert {"config export", "config check", "delivery check-hooks"} <= commands
    expected = _public_names() | commands
    assert set(CONTRACT_TESTS) == expected, (
        f"no row: {sorted(expected - set(CONTRACT_TESTS))}; "
        f"no such name or command: {sorted(set(CONTRACT_TESTS) - expected)}"
    )
    for key, test in CONTRACT_TESTS.items():
        words = _body_words(test)
        assert words is not None, f"{key}: {test} does not exist"
        used = key.split(".", 1)[1] if "." in key else key.split(" ", 1)[1]
        assert used in words, f"{key}: the body of {test} does not use {used!r}"


def _released_surface() -> dict[str, object]:
    return json.loads((ROOT / "tests" / "public_surface.json").read_text(encoding="utf-8"))


def test_a_change_of_the_public_surface_is_in_the_changelog() -> None:
    """`public_surface.json` holds the version and the names of the newest release: its version
    is the version of `pyproject.toml`. A name added or removed since then is named in the
    Unreleased part of the CHANGELOG. The release PR writes the new version and names into the
    file, and renames Unreleased, so the names then must equal the surface."""
    released = _released_surface()
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"][
        "version"
    ]
    names = set(released["names"])  # type: ignore[arg-type]
    current = _public_names()
    assert released["version"] == version, (
        "the release PR writes its version and its names into tests/public_surface.json"
    )
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    unreleased = (
        changelog.split("## Unreleased", 1)[1].split("\n## ", 1)[0]
        if ("## Unreleased" in changelog)
        else ""
    )
    missing = sorted(n for n in names ^ current if f"`{n}`" not in unreleased)
    assert not missing, f"name these in the Unreleased part of CHANGELOG.md: {missing}"
